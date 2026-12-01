"""Safe, restart-time restoration of the local SQLite reporting database.

No GUI may overwrite a live database: the UI prepares an immutable, checked
snapshot and the next process restores it before db.init_db() opens the file.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import uuid
from contextlib import closing
from datetime import datetime
from pathlib import Path

from .db import SCHEMA_VERSION, read_schema_version
from .paths import (
    data_dir, db_path, make_backup, logical_connection_digest, finalize_standalone_copy,
    same_database_file, cleanup_private_snapshot, copy_sqlite_snapshot,
)


# Baseline columns not provided by any existing migration. Legacy optional
# tables/columns may be added by init_db; a current-version copy must be complete.
_BASE_COLUMNS = {
    "app_meta": "key value",
    "companies": "id name ogrn_inn reception_address report_person report_contact notes created_at updated_at",
    "houses": "id company_id address total_area management_start management_end status notes created_at updated_at",
    "work_items": "id name category unit default_price notes is_active created_at updated_at",
    "templates": "id name category notes created_at updated_at",
    "template_items": "id template_id work_item_id name unit unit_price plan_qty position",
    "reports": "id company_id house_id year period_start period_end show_period_note publish_date status management_cost repair_start_balance repair_accrual repair_work_cost repair_end_balance notes created_at updated_at",
    "report_content_items": "id report_id work_item_id name unit unit_price plan_qty plan_cost actual_qty actual_cost source is_manual position",
    "report_repair_items": "id report_id work_item_id name basis cost volume act_details source is_manual position",
    "report_management_items": "id report_id work_item_id name unit unit_price qty cost notes source is_manual position",
    "report_financials": "id report_id payer_type debt_start accrued paid debt_end notes",
    "report_claims": "id report_id pretensions_count lawsuits_count recovered_amount notes",
}
_OPTIONAL_LEGACY_TABLES = {
    "work_categories": "id parent_id name section unit default_price notes is_active created_at updated_at",
    "signatories": "id company_id house_id assistant_source_id data_json created_at updated_at",
    "signatory_images": "person_id content name settings",
    "organization_signing": "company_id stamp stamp_name stamp_settings insert_images customer_signature_placeholder",
    "report_signing": "report_id snapshot_json",
}
_MIGRATABLE_COLUMNS = {
    "work_items": "group_name subgroup_name",
    "companies": "assistant_source_id",
    "houses": "assistant_source_id assistant_area_missing residential_area non_residential_area assistant_residential_missing assistant_non_residential_missing management_agreement_number management_agreement_date agreement_valid_from agreement_valid_to",
}


def _verify_columns(conn: sqlite3.Connection, tables: set[str], version: int | None) -> None:
    required = dict(_BASE_COLUMNS)
    current = version == SCHEMA_VERSION
    for table, columns in _OPTIONAL_LEGACY_TABLES.items():
        if current or table in tables:
            required[table] = columns
    if current:
        for table, columns in _MIGRATABLE_COLUMNS.items():
            required[table] += " " + columns
    missing = set(required) - tables
    if missing:
        raise ValueError(
            "Файл не является полной базой «Отчетности УК» "
            f"(нет таблиц: {', '.join(sorted(missing))})."
        )
    for table, columns in required.items():
        actual = {row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')}
        absent = set(columns.split()) - actual
        if absent:
            raise ValueError(
                f"Несовместимая структура резервной копии: {table}, "
                f"нет столбцов: {', '.join(sorted(absent))}."
            )
_PRIMARY_KEYS = {
    "app_meta": "key", "signatory_images": "person_id",
    "organization_signing": "company_id", "report_signing": "report_id",
}
_UNIQUE_KEYS = {
    "reports": ("house_id", "year", "period_start", "period_end"),
    "report_financials": ("report_id", "payer_type"),
    "report_claims": ("report_id",),
}
_SET_NULL = "SET NULL"
_CASCADE = "CASCADE"
_REQUIRED_RELATIONS = (
    ("houses", "company_id", "companies", _SET_NULL),
    ("reports", "company_id", "companies", _SET_NULL),
    ("reports", "house_id", "houses", _SET_NULL),
    ("template_items", "template_id", "templates", _CASCADE),
    ("report_content_items", "report_id", "reports", _CASCADE),
    ("report_repair_items", "report_id", "reports", _CASCADE),
    ("report_management_items", "report_id", "reports", _CASCADE),
    ("report_financials", "report_id", "reports", _CASCADE),
    ("report_claims", "report_id", "reports", _CASCADE),
    ("signatories", "company_id", "companies", _CASCADE),
    ("signatories", "house_id", "houses", _CASCADE),
    ("signatory_images", "person_id", "signatories", _CASCADE),
    ("organization_signing", "company_id", "companies", _CASCADE),
    ("report_signing", "report_id", "reports", _CASCADE),
)


def _unique_keys(conn, table):
    keys = set()
    for index in conn.execute(f'PRAGMA index_list("{table}")'):
        if index[2] and not index[4]:
            escaped = index[1].replace('"', '""')
            keys.add(tuple(row[2] for row in conn.execute(f'PRAGMA index_info("{escaped}")')))
    return keys


def _verify_current_constraints(conn):
    # Column presence alone does not guarantee safe writes or cascaded deletes.
    for table in (*_BASE_COLUMNS, *_OPTIONAL_LEGACY_TABLES):
        expected = _PRIMARY_KEYS.get(table, "id")
        primary = [row[1] for row in conn.execute(f'PRAGMA table_info("{table}")') if row[5]]
        if primary != [expected]:
            raise ValueError(f"Несовместимый первичный ключ резервной копии: {table}.")
    for table, columns in _UNIQUE_KEYS.items():
        if columns not in _unique_keys(conn, table):
            raise ValueError(f"Отсутствует ограничение уникальности резервной копии: {table}.")
    for table, column, target, action in _REQUIRED_RELATIONS:
        links = {(row[3], row[2], row[4], row[6])
                 for row in conn.execute(f'PRAGMA foreign_key_list("{table}")')}
        if (column, target, "id", action) not in links:
            raise ValueError(f"Отсутствует обязательная связь резервной копии: {table}.{column}.")


_PENDING_NAME = re.compile(r"^\.restore_pending_[0-9a-f]{32}\.db$")


def _read_only(path: Path) -> sqlite3.Connection:
    # pathlib's as_uri handles Windows drive letters and non-ASCII filenames.
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=30)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def verify_backup(path: Path, *, include_digest: bool = False) -> dict:
    """Reject corruption, unrelated DBs and future unsupported schema versions."""
    source = Path(path)
    if not source.is_file():
        raise ValueError("Файл резервной копии не найден.")
    try:
        with closing(_read_only(source)) as conn:
            conn.execute("BEGIN")
            if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise ValueError("SQLite сообщает о нарушенной целостности файла.")
            tables = {
                row[0] for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            # Retain the established message for unrelated SQLite files.
            if "app_meta" not in tables:
                raise ValueError("Файл не является полной базой «Отчетности УК».")
            version = read_schema_version(conn)
            _verify_columns(conn, tables, version)
            if version == SCHEMA_VERSION:
                _verify_current_constraints(conn)
            if conn.execute("PRAGMA foreign_key_check").fetchone() is not None:
                raise ValueError("В резервной копии нарушены связи между записями.")
            companies = conn.execute("SELECT COUNT(*) FROM companies").fetchone()[0]
            houses = conn.execute("SELECT COUNT(*) FROM houses").fetchone()[0]
            reports = conn.execute("SELECT COUNT(*) FROM reports").fetchone()[0]
            digest = logical_connection_digest(conn).hex() if include_digest else None
    except sqlite3.DatabaseError as exc:
        raise ValueError(f"Файл SQLite повреждён или не читается: {exc}") from exc
    details = {
        "schema_version": version, "companies": companies,
        "houses": houses, "reports": reports, "size": source.stat().st_size,
    }
    if digest is not None:
        details["logical_digest"] = digest
    return details


def _marker_path() -> Path:
    return data_dir() / ".restore_request.json"


def _pending_file(record: dict) -> Path:
    name = record.get("snapshot", "")
    if not isinstance(name, str) or not _PENDING_NAME.fullmatch(name):
        raise ValueError("Неверный путь подготовленной копии.")
    root = (data_dir() / "backups").resolve()
    path = root / name
    if path.resolve().parent != root or path.is_symlink() or same_database_file(path, db_path()):
        raise ValueError("Подготовленная копия находится вне разрешённой папки.")
    return path


def pending_restore() -> dict | None:
    marker = _marker_path()
    if not marker.exists():
        return None
    try:
        record = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError("Не удалось прочитать заявку на восстановление.") from exc
    if not isinstance(record, dict):
        raise ValueError("Неверный формат заявки на восстановление.")
    _pending_file(record)
    checksum = record.get("sha256")
    if not isinstance(checksum, str) or not re.fullmatch(r"[0-9a-f]{64}", checksum):
        raise ValueError("Неверная контрольная сумма заявки на восстановление.")
    summary = record.get("summary", {})
    if not isinstance(summary, dict):
        raise ValueError("Неверный формат сведений заявки на восстановление.")
    digest = summary.get("logical_digest")
    if digest is not None and (not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)):
        raise ValueError("Неверная контрольная сумма данных заявки на восстановление.")
    return record


def stage_restore(selected: Path, *, expected_digest: str | None = None) -> dict:
    """Snapshot the selected backup and make a durable restore request."""
    if pending_restore() is not None:
        raise RuntimeError("Восстановление уже подготовлено. Сначала отмените его.")
    source = Path(selected)
    if same_database_file(source, db_path()):
        raise ValueError("Нельзя выбирать открытую рабочую базу. Выберите резервную копию.")
    details = verify_backup(source, include_digest=True)
    if expected_digest is not None and details["logical_digest"] != expected_digest:
        raise ValueError("Резервная копия изменилась после подтверждения. Выберите ее повторно.")
    name = ".restore_pending_" + uuid.uuid4().hex + ".db"
    target = data_dir() / "backups" / name
    temporary = target.with_suffix(".tmp")
    try:
        with (closing(_read_only(source)) as original,
              closing(sqlite3.connect(str(temporary), timeout=30)) as destination):
            copy_sqlite_snapshot(original, destination)
            finalize_standalone_copy(destination)
        os.replace(temporary, target)
        copied = verify_backup(target, include_digest=True)
        if copied["logical_digest"] != details["logical_digest"]:
            raise ValueError("Резервная копия изменилась во время подготовки. Повторите операцию.")
        request = {
            "snapshot": name,
            "sha256": _sha256(target),
            "selected_name": source.name,
            "created_at": datetime.now().isoformat(timespec="seconds"),
            "summary": copied,
        }
        marker = _marker_path()
        temporary_marker = marker.with_suffix(".tmp")
        temporary_marker.write_text(
            json.dumps(request, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        os.replace(temporary_marker, marker)
        return request
    except Exception:
        cleanup_private_snapshot(temporary)
        cleanup_private_snapshot(target)
        _marker_path().with_suffix(".tmp").unlink(missing_ok=True)
        raise


def cancel_restore() -> bool:
    record = pending_restore()
    if record is None:
        return False
    snapshot = _pending_file(record)
    _marker_path().unlink()
    cleanup_private_snapshot(snapshot)
    return True


def quarantine_invalid_restore_request() -> Path:
    """Preserve an unreadable request without following its untrusted paths."""
    marker = _marker_path()
    try:
        pending_restore()
    except ValueError:
        target = marker.with_name(".restore_request_invalid_" + uuid.uuid4().hex + ".json")
        os.replace(marker, target)
        return target
    raise ValueError("Заявка изменилась. Обновите список и повторите действие.")


def _verify_pending_snapshot(snapshot, record):
    if not snapshot.is_file() or _sha256(snapshot) != record.get("sha256"):
        raise ValueError("Подготовленная копия была изменена или пропала. Текущая база не затронута.")
    expected = record.get("summary", {}).get("logical_digest")
    details = verify_backup(snapshot, include_digest=True)
    if expected is not None and details["logical_digest"] != expected:
        raise ValueError("Подготовленная копия была изменена. Текущая база не затронута.")
    return details["logical_digest"]


def _copy_database(source, destination):
    with (closing(_read_only(source)) as original,
          closing(sqlite3.connect(str(destination), timeout=30)) as target):
        copy_sqlite_snapshot(original, target)


def _verify_restored_data(path, expected):
    if verify_backup(path, include_digest=True)["logical_digest"] != expected:
        raise ValueError("Восстановленные данные не совпадают с проверенной копией.")


def _restore_new_database(snapshot, live, expected):
    temporary = live.with_name(".restore_new_" + uuid.uuid4().hex + ".db")
    try:
        _copy_database(snapshot, temporary)
        with closing(sqlite3.connect(str(temporary), timeout=30)) as conn:
            finalize_standalone_copy(conn)
        _verify_restored_data(temporary, expected)
        os.replace(temporary, live)
    finally:
        cleanup_private_snapshot(temporary)


def apply_pending_restore() -> Path | None:
    """Call once before init_db; never replace a database opened by the GUI."""
    record = pending_restore()
    if record is None:
        return None
    snapshot = _pending_file(record)
    _verify_pending_snapshot(snapshot, record)
    # A consistent BEFORE-restore copy is mandatory even if there is an old WAL
    # containing committed data. It must be preserved by retention clean-up.
    live = db_path()
    guard = None
    if live.exists():
        guard = make_backup("before_restore")
        if guard is None:
            raise RuntimeError("Не удалось защитить текущую базу перед восстановлением.")
        verify_backup(guard)
    expected = _verify_pending_snapshot(snapshot, record)
    if guard is None:
        _restore_new_database(snapshot, live, expected)
    else:
        # SQLite's online backup API manages existing WAL files correctly.
        # Verify actual contents, not only schema and structural integrity.
        guard_digest = verify_backup(guard, include_digest=True)["logical_digest"]
        try:
            _copy_database(snapshot, live)
            _verify_restored_data(live, expected)
        except Exception:
            # On a second failure abort startup and preserve the guard.
            _copy_database(guard, live)
            _verify_restored_data(live, guard_digest)
            raise
    # Removing the marker last makes an interrupted restore retryable.
    _marker_path().unlink()
    cleanup_private_snapshot(snapshot)
    return guard
