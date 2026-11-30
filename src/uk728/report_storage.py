"""Preserve report-row identities and provenance without database migration."""
from __future__ import annotations

from math import isfinite

from .utils import record_id

COLUMNS = {
    "report_content_items": ("work_item_id", "name", "unit", "unit_price", "plan_qty", "plan_cost", "actual_qty", "actual_cost", "position"),
    "report_repair_items": ("work_item_id", "name", "basis", "cost", "volume", "act_details", "position"),
    "report_management_items": ("work_item_id", "name", "unit", "unit_price", "qty", "cost", "position"),
}

def _same_field(a, b):
    if isinstance(a, (int, float)):
        try:
            left, right = float(a or 0), float(b or 0)
            # Both values already use SQLite REAL precision. An absolute
            # tolerance here silently discards valid user edits.
            return isfinite(left) and isfinite(right) and left == right
        except (TypeError, ValueError, OverflowError):
            return False
    return (a if a is not None else "") == (b if b is not None else "")


def same_business_data(old, fields, keys):
    return all((old[key] == fields[key] if key == "work_item_id"
                else _same_field(old[key], fields[key]))
               for key in keys if key != "position")


def _validate_row_names(table, rows):
    # An empty new placeholder may be ignored, but clearing a saved row's
    # name must never turn an autosave into an implicit deletion. Also reject
    # new unnamed rows containing user-entered data instead of dropping it.
    for row_index, payload in enumerate(rows):
        if str(payload.get("name") or "").strip():
            continue
        has_data = (
            bool(payload.get("id") or payload.get("work_item_id"))
            or any(str(payload.get(k) or "").strip()
                   for k in ("basis", "volume", "act_details"))
            or str(payload.get("unit") or "").strip() not in ("", "усл.")
            or any(payload.get(k) not in (None, "", 0, "0", "0.0")
                   for k in ("unit_price", "plan_qty", "plan_cost",
                             "actual_qty", "actual_cost", "qty", "cost"))
        )
        if has_data:
            section = {
                "report_content_items": "Содержание",
                "report_repair_items": "Текущий ремонт",
                "report_management_items": "Управление",
            }[table]
            raise ValueError(
                f"{section}, строка {row_index + 1}: заполните наименование "
                "или явно удалите строку. Отчет не сохранен."
            )


NUMERIC_FIELDS = frozenset(("unit_price", "plan_qty", "plan_cost",
                            "actual_qty", "actual_cost", "qty", "cost"))


def _validate_row_numbers(keys, rows):
    for index, payload in enumerate(rows, 1):
        for key in NUMERIC_FIELDS.intersection(keys):
            try:
                valid = isfinite(float(payload.get(key) or 0))
            except (TypeError, ValueError, OverflowError):
                valid = False
            if not valid:
                raise ValueError(f"Строка {index}: некорректное число или переполнение расчета. Отчет не сохранен.")


def _validate_row_ids(rows, existing):
    """Reject stale or repeated persisted IDs before modifying any section rows."""
    seen = set()
    for payload in rows:
        try:
            row_id = record_id(payload.get("id"), allow_empty=True)
            record_id(payload.get("work_item_id"), allow_empty=True)
        except ValueError as exc:
            raise ValueError("Некорректный идентификатор строки или работы. Отчет не сохранен.") from exc
        if not row_id:
            continue
        if row_id not in existing or row_id in seen:
            raise ValueError("Состав строк отчета изменился или содержит повторяющиеся идентификаторы. Отчет не сохранен.")
        seen.add(row_id)


def _update_existing_row(conn, table, report_id, keys, existing, row_id, values):
    old = existing[row_id]
    changed = not same_business_data(old, values, keys)
    if changed or old["position"] != values["position"]:
        clause = ", ".join(f"{key}=?" for key in keys)
        conn.execute(
            f"UPDATE {table} SET {clause}, is_manual=? WHERE id=? AND report_id=?",
            (*[values[k] for k in keys], 1 if changed else int(old["is_manual"] or 0), row_id, report_id)
        )


def _insert_row(conn, table, report_id, keys, payload, values):
    source = str(payload.get("source") or "ручной ввод/редактирование")
    manual = int(payload.get("is_manual", 1))
    fields = ("report_id", *keys, "source", "is_manual")
    cur = conn.execute(
        f"INSERT INTO {table} ({', '.join(fields)}) VALUES ({', '.join('?' for _ in fields)})",
        (report_id, *[values[k] for k in keys], source, manual)
    )
    return int(cur.lastrowid)


def sync_report_rows(conn, table, report_id, rows):
    """Update existing rows by ID, mark only truly changed rows as manual."""
    if table not in COLUMNS:
        raise ValueError("Unknown report section")
    keys = COLUMNS[table]
    existing = {int(r["id"]): r for r in conn.execute(
        f"SELECT * FROM {table} WHERE report_id=?", (report_id,)).fetchall()}
    rows = list(rows)
    _validate_row_names(table, rows)
    _validate_row_ids(rows, existing)
    _validate_row_numbers(keys, rows)

    kept, inserted = set(), []
    for row_index, payload in enumerate(rows):
        if not str(payload.get("name") or "").strip():
            continue
        values = {key: payload.get(key) for key in keys}
        values["work_item_id"] = record_id(values["work_item_id"], allow_empty=True) or None
        values["position"] = row_index + 1
        row_id = record_id(payload.get("id"), allow_empty=True)
        if row_id:
            _update_existing_row(conn, table, report_id, keys, existing, row_id, values)
            kept.add(row_id)
        else:
            new_id = _insert_row(conn, table, report_id, keys, payload, values)
            inserted.append((row_index, new_id))
    for removed in existing.keys() - kept:
        conn.execute(f"DELETE FROM {table} WHERE id=? AND report_id=?", (removed, report_id))
    return inserted
