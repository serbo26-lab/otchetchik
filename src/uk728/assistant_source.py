"""Read-only access to the independent GIS JKH Assistant SQLite database.

The Assistant database is opened via SQLite URI mode=ro and query_only.
No Repository instance, Assistant migrations, CREATE, ATTACH, VACUUM or
writes are executed against the source. Linked UUIDs and report-specific
details are stored exclusively in our own reporting_728.db.

The source can use WAL while Assistant runs. Never use immutable=1, which
can silently miss committed WAL transactions.
"""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import base64
import hashlib
import json
from math import isfinite
import os
from pathlib import Path
import sqlite3

from . import db, signing_store
from .paths import db_path, make_backup, same_database_file
from .utils import iso_date, parse_date

_CONFIG_KEY = "assistant_database_path"
_DIGEST_KEY = "assistant_snapshot_digest_v3"
PERSON_FIELDS = (
    "full_name", "name_genitive", "position", "position_genitive", "role",
    "premises", "gender", "basis_kind", "basis_number", "basis_date",
    "basis_text", "valid_from", "valid_to",
)


@dataclass(frozen=True)
class AssistantSnapshot:
    organizations: tuple[dict, ...]
    houses: tuple[dict, ...]
    missing_area: int
    people: tuple[dict, ...] = ()
    signing_options: tuple[dict, ...] = ()


@dataclass(frozen=True)
class SyncSummary:
    organizations: int
    houses: int
    new_organizations: int
    new_houses: int
    missing_area: int
    path: Path
    signatories: int = 0
    unchanged: bool = False
    missing_management_start: int = 0


class AssistantSourceError(ValueError):
    """A missing, incompatible, or inaccessible read-only source."""


def default_source_path() -> Path:
    """Do not import Assistant.paths: its user_data_dir creates/moves folders."""
    if os.name == "nt":
        root = Path(os.environ.get("LOCALAPPDATA") or
                    (Path.home() / "AppData" / "Local"))
    else:
        root = Path(os.environ.get("XDG_DATA_HOME") or
                    (Path.home() / ".local" / "share"))
    regular = root / "GIS JKH Assistant" / "data.db"
    if regular.is_file():
        return regular
    legacy = root / "GIS-JKH-Assistant" / "data.db"
    return legacy if legacy.is_file() else regular


def configured_source_path(conn: sqlite3.Connection | None = None) -> Path:
    query = "SELECT value FROM app_meta WHERE key=?"
    if conn is None:
        record = db.row(query, (_CONFIG_KEY,))
    else:
        record = conn.execute(query, (_CONFIG_KEY,)).fetchone()
    value = str(record["value"]).strip() if record else ""
    return Path(value) if value else default_source_path()


def _required_columns(conn: sqlite3.Connection, table: str, fields: set[str]) -> set[str]:
    table_exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    if not table_exists:
        raise AssistantSourceError(
            f"В выбранной базе нет таблицы «{table}». Это не база ГИС ЖКХ Ассистента."
        )
    columns = {str(row["name"]) for row in conn.execute(f"PRAGMA table_info({table})")}
    missing = fields - columns
    if missing:
        raise AssistantSourceError(
            f"В таблице «{table}» не хватает полей: {', '.join(sorted(missing))}."
        )
    return columns


def _decimal(value: object, *, house_id: str) -> float | None:
    if value is None or not str(value).strip():
        return None
    raw = str(value).strip().replace("\u00a0", "").replace(" ", "").replace(",", ".")
    try:
        number = Decimal(raw)
    except (InvalidOperation, ValueError):
        raise AssistantSourceError(
            f"В базе Ассистента у дома {house_id} некорректная площадь: {value!r}."
        ) from None
    if (not number.is_finite() or number < 0 or not isfinite(float(number))
            or (number and not float(number))):
        raise AssistantSourceError(
            f"В базе Ассистента у дома {house_id} некорректная площадь: {value!r}."
        )
    return float(number)


def _source_date(value: object, *, house_id: str, field: str) -> str:
    """Keep sourced dates in the Reporter's ISO date format.

    Assistant can store exact dates as DD.MM.YYYY or YYYY-MM-DD. Preserve
    blanks, and reject invalid input rather than silently erasing dates.
    """
    raw = str(value if value is not None else "").strip()
    if not raw:
        return ""
    if parse_date(raw) is None:
        raise AssistantSourceError(
            f"В базе Ассистента у дома {house_id} некорректное поле "
            f"«{field}»: требуется ДД.ММ.ГГГГ или ГГГГ-ММ-ДД."
        )
    return iso_date(raw)


def _validate_organization_ids(organizations):
    org_ids: set[str] = set()
    for org in organizations:
        key = str(org["id"] or "").strip()
        if not key or key in org_ids:
            raise AssistantSourceError("В базе Ассистента обнаружен повторный или пустой ID УО.")
        if key != str(org["id"]):
            raise AssistantSourceError("В базе Ассистента обнаружен некорректный ID УО.")
        org_ids.add(key)
    return org_ids


def _house_areas(house, key):
    # GIS JKH Assistant maintains charge_area as the premises area used
    # for billing, excluding common property. The separate residential
    # and non-residential fields are optional breakdowns, not prerequisites.
    # Preserve known source totals without inventing the missing parts.
    a = _decimal(house.get("residential_area"), house_id=key)
    b = _decimal(house.get("non_residential_area"), house_id=key)
    charge = _decimal(house.get("charge_area"), house_id=key)
    if charge is not None:
        area = charge
    elif a is not None and b is not None:
        area = float(Decimal(str(a)) + Decimal(str(b)))
    elif a is not None:
        area = a
    else:
        area = None
    if area is not None and not isfinite(area):
        raise AssistantSourceError(f"В базе Ассистента у дома {key} сумма площадей превышает допустимый диапазон.")
    return a, b, area


def _normalize_houses(house_rows, org_ids):
    house_ids: set[str] = set()
    houses: list[dict] = []
    missing_area = 0
    for house in house_rows:
        key = str(house["id"] or "").strip()
        owner = str(house["organization_id"] or "").strip()
        if (not key or key in house_ids or owner not in org_ids
                or key != str(house["id"]) or owner != str(house["organization_id"])):
            raise AssistantSourceError(
                "У дома в базе Ассистента отсутствует корректный ID или связь с УО."
            )
        house_ids.add(key)
        a, b, area = _house_areas(house, key)
        if area is None:
            missing_area += 1
        houses.append({
            "id": key,
            "organization_id": owner,
            "address": str(house["address"] or "").strip(),
            "total_area": area,
            "residential_area": a,
            "non_residential_area": b,
            "management_start": _source_date(
                house.get("management_start_date"), house_id=key,
                field="Дата начала управления",
            ),
            "management_end": _source_date(
                house.get("management_end_date"), house_id=key,
                field="Дата окончания управления",
            ),
            "management_agreement_number": str(house.get("management_agreement_number") or ""),
            "management_agreement_date": _source_date(
                house.get("management_agreement_date"), house_id=key,
                field="Дата заключения договора",
            ),
        })
    return houses, house_ids, missing_area


def _validate_person_owner(key, owner_org, owner_house, seen, org_ids, house_ids):
    if not key or key in seen or (bool(owner_org) == bool(owner_house)):
        raise AssistantSourceError("Подписант с повторным ID или без корректного владельца.")
    if (owner_org and owner_org not in org_ids) or (owner_house and owner_house not in house_ids):
        raise AssistantSourceError("Подписант ссылается на отсутствующую УО или дом.")


def _normalize_person_data(person, key):
    try:
        value = json.loads(person["data_json"])
    except (TypeError, ValueError) as exc:
        raise AssistantSourceError(f"Ошибочные реквизиты подписанта {key}: {exc}") from exc
    if not isinstance(value, dict) or not isinstance(value.get("full_name"), str) or not value["full_name"].strip():
        raise AssistantSourceError(f"Подписант {key} не содержит ФИО.")
    return {field: str(value.get(field) or "").strip() for field in PERSON_FIELDS}


def _normalize_people(people_rows, org_ids, house_ids):
    people: list[dict] = []
    seen: set[str] = set()
    for person in people_rows:
        key = str(person["id"] or "").strip()
        owner_org = str(person["organization_id"] or "").strip()
        owner_house = str(person["house_id"] or "").strip()
        _validate_person_owner(key, owner_org, owner_house, seen, org_ids, house_ids)
        seen.add(key)
        people.append({
            "id": key, "organization_id": owner_org, "house_id": owner_house,
            "data": _normalize_person_data(person, key),
            "image": _source_image(person, "signature"),
        })
    return people


def _source_image(row, kind):
    # Old databases may contain raw BLOBs without placement settings.
    # Never import an unvalidated or malformed image.
    content = row.get(kind)
    if not content:
        return None
    try:
        settings = json.loads(row.get(kind + "_settings") or "{}")
        data, name, normalized = signing_store.image_record(
            content, row.get(kind + "_name"), settings, kind=kind
        )
    except (ValueError, TypeError):
        # Legacy sources did not guarantee usable PNG/JPEG assets.
        if kind + "_settings" not in row:
            return None
        raise AssistantSourceError("Некорректное изображение или настройки подписания в Ассистенте.") from None
    return {"content": base64.b64encode(data).decode("ascii"),
            "name": name, "settings": json.loads(normalized)}


def _source_flag(value):
    if value is None or value == "":
        return False
    if value in (0, "0"):
        return False
    if value in (1, "1"):
        return True
    raise AssistantSourceError("Некорректный флаг настроек подписания в Ассистенте.")


def _read_signing_options(conn):
    columns = {row[1] for row in conn.execute("PRAGMA table_info(act_organization_options)")}
    if not columns:
        return ()
    _required_columns(conn, "act_organization_options", {"organization_id"})
    rows = []
    seen = set()
    for row in conn.execute("SELECT * FROM act_organization_options ORDER BY organization_id"):
        value = dict(row)
        owner = str(value["organization_id"] or "")
        if not owner or owner in seen:
            raise AssistantSourceError("Повторный или пустой ID УО в настройках подписания.")
        seen.add(owner)
        rows.append({"organization_id": owner,
                     "stamp": _source_image(value, "stamp"),
                     "insert_images": _source_flag(value.get("insert_images")),
                     "customer_signature_placeholder": _source_flag(value.get("customer_signature_placeholder"))})
    return tuple(rows)


def read_source(source: Path | str) -> AssistantSnapshot:
    """All source queries complete before any local data is modified."""
    path = Path(source).expanduser().absolute()
    if not path.is_file():
        raise AssistantSourceError(f"База Ассистента не найдена: {path}")
    if same_database_file(path, db_path()):
        raise AssistantSourceError(
            "Выбрана собственная база Отчётчика. Нужен файл data.db Ассистента."
        )
    try:
        # .as_uri() escapes spaces and special characters, including # and ?.
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro",
                                     uri=True, timeout=8.0)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only = ON")
            conn.execute("PRAGMA busy_timeout = 8000")
            # A single read transaction gives organizations/houses one
            # consistent WAL snapshot while Assistant is editing records.
            conn.execute("BEGIN")
            _required_columns(conn, "management_organizations",
                              {"id", "name", "ogrn"})
            _required_columns(conn, "houses",
                              {"id", "organization_id", "address"})
            organizations = tuple(
                dict(row) for row in conn.execute(
                    "SELECT * FROM management_organizations ORDER BY name COLLATE NOCASE,id"
                )
            )
            house_rows = tuple(
                dict(row) for row in conn.execute(
                    "SELECT * FROM houses ORDER BY address COLLATE NOCASE,id"
                )
            )
            has_people = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='act_people'"
            ).fetchone()
            if has_people:
                _required_columns(conn, "act_people", {
                    "id", "organization_id", "house_id", "data_json"
                })
                people_rows = tuple(dict(row) for row in conn.execute(
                    "SELECT * FROM act_people ORDER BY rowid"
                ))
            else:
                people_rows = ()
            signing_options = _read_signing_options(conn)
    except sqlite3.DatabaseError as exc:
        raise AssistantSourceError(
            f"Не удалось прочитать SQLite Ассистента: {exc}"
        ) from exc

    org_ids = _validate_organization_ids(organizations)
    houses, house_ids, missing_area = _normalize_houses(house_rows, org_ids)
    people = _normalize_people(people_rows, org_ids, house_ids)
    if any(item['organization_id'] not in org_ids for item in signing_options):
        raise AssistantSourceError("Настройки подписания относятся к отсутствующей УО.")
    return AssistantSnapshot(organizations, tuple(houses), missing_area, tuple(people), signing_options)


def _snapshot_digest(snapshot: AssistantSnapshot) -> str:
    """Hash imported fields, not unrelated Assistant data or SQLite file bytes.

    SQLite WAL and ordinary Assistant writes can change file timestamps without
    changing any field used by the Reporter. A versioned digest allows future
    importer changes to invalidate the no-op fast path.
    """
    payload = {
        "schema": 3,
        "organizations": [
            (str(org["id"]), str(org["name"]), str(org["ogrn"] or ""))
            for org in snapshot.organizations
        ],
        "houses": snapshot.houses,
        "people": snapshot.people,
        "signing_options": snapshot.signing_options,
    }
    data = json.dumps(payload, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def _sync_organizations(conn, organizations):
    new_companies = 0
    mapping = {}
    for org in organizations:
        src_id = str(org["id"])
        current = conn.execute(
            "SELECT id,name,ogrn_inn FROM companies WHERE assistant_source_id=?", (src_id,)
        ).fetchone()
        identity = str(org["name"]), str(org["ogrn"] or "")
        if current is None:
            cursor = conn.execute(
                "INSERT INTO companies(assistant_source_id,name,ogrn_inn) VALUES(?,?,?)",
                (src_id, str(org["name"]), str(org["ogrn"] or "")),
            )
            cid = int(cursor.lastrowid)
            new_companies += 1
        else:
            cid = int(current["id"])
            if (current["name"], current["ogrn_inn"]) != identity:
                conn.execute(
                    "UPDATE companies SET name=?,ogrn_inn=?,updated_at=CURRENT_TIMESTAMP "
                    "WHERE id=?",
                    (*identity, cid),
                )
        mapping[src_id] = cid
    return mapping, new_companies


def _effective_house_total(house, existing):
    if house["total_area"] is not None:
        return house["total_area"]
    key = house["id"]
    residential = house["residential_area"]
    if residential is None:
        residential = existing["residential_area"]
    non_residential = house["non_residential_area"]
    if non_residential is None:
        non_residential = existing["non_residential_area"]
    a = _decimal(residential, house_id=key)
    b = _decimal(non_residential, house_id=key)
    if a is None or b is None:
        return existing["total_area"]
    total = a + b
    if not isfinite(total):
        raise AssistantSourceError(f"У дома {key} сумма площадей превышает допустимый диапазон.")
    return total


def _house_needs_update(house, existing, owner, total):
    fields = {
        "company_id": owner,
        "address": house["address"],
        "management_start": house["management_start"],
        "management_end": house["management_end"],
        "management_agreement_number": house["management_agreement_number"],
        "management_agreement_date": house["management_agreement_date"],
    }
    for field, missing_flag in (
        ("residential_area", "assistant_residential_missing"),
        ("non_residential_area", "assistant_non_residential_missing"),
        ("total_area", "assistant_area_missing"),
    ):
        incoming = house[field]
        fields[missing_flag] = int(incoming is None)
        fields[field] = existing[field] if incoming is None else incoming
    fields["total_area"] = total
    return any(existing[key] != value for key, value in fields.items())


def _update_linked_house(conn, house, existing, owner):
    total = _effective_house_total(house, existing)
    if not _house_needs_update(house, existing, owner, total):
        return
    hid = int(existing["id"])
    if existing["company_id"] != owner:
        used = conn.execute(
            "SELECT 1 FROM reports WHERE house_id=? LIMIT 1", (hid,)
        ).fetchone()
        if used:
            raise AssistantSourceError(
                f"Дом «{house['address']}» в Ассистенте перенесён к другой УО. "
                "В Отчётчике уже есть отчёты по прежней УО; автоматическая "
                "перепривязка запрещена. Данные не изменены."
            )
    conn.execute(
        "UPDATE houses SET company_id=?,address=?,"
        "residential_area=COALESCE(?,residential_area),"
        "non_residential_area=COALESCE(?,non_residential_area),"
        "assistant_residential_missing=?,assistant_non_residential_missing=?,"
        "total_area=COALESCE(?,total_area),assistant_area_missing=?,"
        "management_start=?,management_end=?,"
        "management_agreement_number=?,management_agreement_date=?,"
        "updated_at=CURRENT_TIMESTAMP WHERE id=?",
        (
            owner, house["address"], house["residential_area"],
            house["non_residential_area"],
            int(house["residential_area"] is None),
            int(house["non_residential_area"] is None),
            total, int(house["total_area"] is None),
            house["management_start"], house["management_end"],
            house["management_agreement_number"],
            house["management_agreement_date"], hid,
        ),
    )


def _sync_houses(conn, houses, mapping):
    new_houses = 0
    for house in houses:
        src_id = str(house["id"])
        owner = mapping[str(house["organization_id"])]
        existing = conn.execute(
            "SELECT * FROM houses WHERE assistant_source_id=?",
            (src_id,),
        ).fetchone()
        if existing is None:
            fields = (
                owner, src_id, house["address"], house["total_area"] or 0,
                house["management_start"], house["management_end"],
                int(house["total_area"] is None),
                house["residential_area"], house["non_residential_area"],
                int(house["residential_area"] is None),
                int(house["non_residential_area"] is None),
                house["management_agreement_number"],
                house["management_agreement_date"],
            )
            conn.execute(
                "INSERT INTO houses(company_id,assistant_source_id,address,total_area,"
                "management_start,management_end,assistant_area_missing,"
                "residential_area,non_residential_area,"
                "assistant_residential_missing,assistant_non_residential_missing,"
                "management_agreement_number,management_agreement_date) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)", fields,
            )
            new_houses += 1
        else:
            _update_linked_house(conn, house, existing, owner)
    return new_houses


def _sync_people(conn, people, mapping):
    # People are stored by the source UUID, never by matching their names.
    for person in people:
        src_id = person["id"]
        cid = mapping.get(person["organization_id"])
        owner = conn.execute(
            "SELECT id FROM houses WHERE assistant_source_id=?",
            (person["house_id"],),
        ).fetchone() if person["house_id"] else None
        hid = int(owner["id"]) if owner else None
        if (cid is None) == (hid is None):
            raise AssistantSourceError("Не удалось сопоставить подписанта с владельцем.")
        _sync_person_record(conn, src_id, cid, hid, person["data"])
        ident = conn.execute("SELECT id FROM signatories WHERE assistant_source_id=?", (src_id,)).fetchone()[0]
        image = person["image"]
        record = (base64.b64decode(image["content"]), image["name"],
                  json.dumps(image["settings"], sort_keys=True)) if image else None
        signing_store.write_signature(conn, ident, record)


def _sync_signing_options(conn, options, mapping):
    present = {item["organization_id"] for item in options}
    for source_id in mapping.keys() - present:
        conn.execute("DELETE FROM organization_signing WHERE company_id=?", (mapping[source_id],))
    for item in options:
        stamp = item["stamp"] or {}
        signing_store.write_options(conn, mapping[item["organization_id"]], {
            "stamp": base64.b64decode(stamp["content"]) if stamp else None,
            "stamp_name": stamp.get("name", ""), "stamp_settings": stamp.get("settings", {}),
            "insert_images": item["insert_images"],
            "customer_signature_placeholder": item["customer_signature_placeholder"],
        })


def _sync_person_record(conn, src_id, cid, hid, person_data):
    old = conn.execute(
        "SELECT id,company_id,house_id,data_json FROM signatories "
        "WHERE assistant_source_id=?", (src_id,),
    ).fetchone()
    if old and (old["company_id"] != cid or old["house_id"] != hid):
        raise AssistantSourceError(
            "В Ассистенте изменена принадлежность подписанта. "
            "Автоматический перенос истории запрещён."
        )
    data = json.dumps(person_data, ensure_ascii=False)
    if old is None:
        conn.execute(
            "INSERT INTO signatories(company_id,house_id,"
            "assistant_source_id,data_json) VALUES(?,?,?,?)",
            (cid, hid, src_id, data),
        )
    elif old["data_json"] != data:
        conn.execute(
            "UPDATE signatories SET data_json=?,"
            "updated_at=CURRENT_TIMESTAMP WHERE id=?",
            (data, old["id"]),
        )


def _save_sync_metadata(conn, path, digest, save_path):
    if save_path:
        conn.execute(
            "INSERT INTO app_meta(key,value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (_CONFIG_KEY, str(path)),
        )
    conn.execute(
        "INSERT INTO app_meta(key,value) VALUES(?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (_DIGEST_KEY, digest),
    )


def _sync_context(conn):
    metadata = dict(conn.execute(
        "SELECT key,value FROM app_meta WHERE key IN (?,?)", (_CONFIG_KEY, _DIGEST_KEY)
    ))
    return metadata, configured_source_path(conn).resolve()


def _require_sync_context(conn, expected):
    if _sync_context(conn) != expected:
        raise AssistantSourceError(
            "Источник или состояние синхронизации изменились. Повторите обновление."
        )


def synchronize(source: Path | str | None = None, *, save_path: bool = False) -> SyncSummary:
    """Read source; atomically upsert only into reporting_728.db.

    Keep source-linked rows even if they disappear from the Assistant later:
    historical reports must never be orphaned by a refresh.
    """
    with closing(db.connect()) as conn:
        conn.execute("BEGIN")
        expected = _sync_context(conn)
    metadata, configured = expected
    path = Path(source) if source is not None else configured
    snapshot = read_source(path)
    path = path.expanduser().absolute()
    digest = _snapshot_digest(snapshot)
    same_source = not save_path or configured == path.resolve()
    missing_start = sum(not h["management_start"].strip() for h in snapshot.houses)
    if metadata.get(_DIGEST_KEY) == digest and same_source:
        with closing(db.connect()) as conn:
            conn.execute("BEGIN")
            _require_sync_context(conn, expected)
        return SyncSummary(
            len(snapshot.organizations), len(snapshot.houses), 0, 0,
            snapshot.missing_area, path, len(snapshot.people),
            unchanged=True, missing_management_start=missing_start,
        )

    # Only a changed import needs a pre-change safety snapshot. It protects the
    # Reporter DB, never copies the Assistant DB, and reuses an identical
    # already existing snapshot instead of producing duplicates.
    if make_backup("before_assistant_sync", reuse_existing=True) is None:
        raise AssistantSourceError("Не удалось защитить локальную базу перед синхронизацией.")
    with closing(db.connect()) as conn, conn:
        # No write to the reporting DB until the entire Assistant source
        # snapshot has been read and its identifiers validated.
        conn.execute("BEGIN IMMEDIATE")
        _require_sync_context(conn, expected)
        mapping, new_companies = _sync_organizations(conn, snapshot.organizations)
        new_houses = _sync_houses(conn, snapshot.houses, mapping)
        _sync_people(conn, snapshot.people, mapping)
        _sync_signing_options(conn, snapshot.signing_options, mapping)
        _save_sync_metadata(conn, path, digest, save_path)
        conn.commit()
    return SyncSummary(
        len(snapshot.organizations), len(snapshot.houses),
        new_companies, new_houses, snapshot.missing_area, path,
        len(snapshot.people), missing_management_start=missing_start,
    )
