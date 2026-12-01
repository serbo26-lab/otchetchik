"""Validated preview + atomic bulk report updates (stage D).

The preview is an immutable plan, never a writable source of amounts.
The entire plan is rebuilt inside BEGIN IMMEDIATE before any changes are made.
"""
from __future__ import annotations

from decimal import Decimal, DecimalException, InvalidOperation
from fractions import Fraction
from math import isfinite
from typing import Any

from . import db
from .utils import management_period, record_id

CENT = Decimal("0.01")

MASS_SOURCE = "массовое применение"
MODES = {"area", "monthly", "fixed", "split", "quantity"}
TABLES = {
    "Содержание": "report_content_items",
    "Текущий ремонт": "report_repair_items",
    "Управление": "report_management_items",
}

ACTION_TEXT = {
    "insert": "Будет добавлена",
    "update": "Будет обновлена",
    "create": "Создать отчет и добавить",
    "skip_exists": "Уже есть — пропуск",
    "skip_manual": "Ручные правки защищены — пропуск",
    "skip_report": "Нет отчета — пропуск",
    "skip_many_reports": "Несколько отчетов за год — пропуск",
    "skip_other_company": "Отчет другой УО — пропуск",
    "skip_protected_report": "Размещенный или архивный отчет — пропуск",
    "skip_ambiguous": "Неоднозначная строка — пропуск",
    "skip_area": "Площадь не указана — пропуск",
    "skip_period": "Нет допустимого периода управления в отчетном году — пропуск",
}

class OutdatedPreview(ValueError):
    """The database no longer matches the explicitly confirmed preview."""


def amount(value: Any, label: str, *, strictly_positive: bool = False) -> Decimal:
    text = str(value if value is not None else "").strip().replace("\xa0", "").replace(" ", "").replace(",", ".")
    if not text:
        raise ValueError(f"Введите значение поля «{label}».")
    try:
        result = Decimal(text)
    except InvalidOperation as exc:
        raise ValueError(f"Поле «{label}» должно содержать число.") from exc
    if not result.is_finite() or result < 0 or (strictly_positive and result == 0):
        raise ValueError(f"Поле «{label}» должно быть положительным числом." if strictly_positive
                         else f"Поле «{label}» не может быть отрицательным.")
    if result > Decimal("1000000000000"):
        raise ValueError(f"Слишком большое значение поля «{label}».")
    if result and not float(result):
        raise ValueError(f"Слишком малое значение поля «{label}».")
    return result


def _validate_mode_values(inputs, result, mode):
    if mode in {"area", "monthly", "quantity"}:
        result["rate"] = str(amount(inputs.get("rate"), "Ставка / цена", strictly_positive=True))
    if mode == "monthly":
        months_text = str(inputs.get("months") or "").strip()
        if not months_text.isdecimal() or not (1 <= int(months_text) <= 12):
            raise ValueError("Количество месяцев должно быть целым числом от 1 до 12.")
        result["months"] = int(months_text)
    if mode == "quantity":
        result["quantity"] = str(amount(inputs.get("quantity"), "Количество", strictly_positive=True))
    if mode in {"fixed", "split"}:
        total = amount(inputs.get("total"), "Сумма", strictly_positive=True)
        if mode == "split" and total != total.quantize(CENT):
            raise ValueError("Распределяемая сумма должна быть указана с точностью до копейки.")
        result["total"] = str(total)


def _flag(inputs, key):
    value = inputs.get(key, False)
    if not isinstance(value, bool):
        raise ValueError("Некорректный флаг массового заполнения.")
    return value


def _target_ids(inputs):
    targets = inputs.get("house_ids", [])
    if not isinstance(targets, (list, tuple, set, frozenset)):
        raise ValueError("Некорректный список домов.")
    return sorted({record_id(value) for value in targets})


def validate_inputs(inputs: dict[str, Any]) -> dict[str, Any]:
    mode = str(inputs.get("mode") or "")
    if mode not in MODES:
        raise ValueError("Выберите способ расчета.")
    cid = record_id(inputs.get("company_id"), allow_empty=True)
    wid = record_id(inputs.get("work_id"), allow_empty=True)
    year = record_id(inputs.get("year"), allow_empty=True)
    if not cid or not wid:
        raise ValueError("Выберите управляющую организацию и работу.")
    if year < 2000 or year > 2100:
        raise ValueError("Некорректный отчетный год.")
    targets = _target_ids(inputs)
    if not targets:
        raise ValueError("Отметьте хотя бы один дом для заполнения.")
    result = {
        "company_id": cid, "work_id": wid, "year": year, "house_ids": targets,
        "mode": mode, "create_missing": _flag(inputs, "create_missing"),
        "update_existing": _flag(inputs, "update_existing"),
        "override_manual": _flag(inputs, "override_manual") and _flag(inputs, "update_existing"),
        "rate": "", "months": 12, "quantity": "", "total": "",
    }
    _validate_mode_values(inputs, result, mode)
    return result


def _decimal(value: Any) -> Decimal:
    try:
        return Decimal(str(value if value is not None else 0))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError("Некорректный числовой показатель в базе.") from exc


def _fingerprint(row):
    if row is None:
        return None
    # Also detects changes in actual quantities, source and manual flags.
    return [(key, row[key]) for key in row.keys()]


def _existing_rows(conn, table: str, rid: int, wid: int, name: str):
    matches = conn.execute(
        f"""SELECT * FROM {table}
            WHERE report_id=? AND
                 (work_item_id=? OR (work_item_id IS NULL AND TRIM(name)=TRIM(?)))
            ORDER BY id""", (rid, wid, name)
    ).fetchall()
    return matches


def _split_cents(total: Decimal, areas: list[Decimal]) -> list[Decimal]:
    """Allocate exact integer kopecks by largest remainder, with stable ties."""
    weights = [Fraction(area) for area in areas]
    denominator = sum(weights)
    if not weights or denominator <= 0 or any(weight <= 0 for weight in weights):
        raise ValueError("Для распределения необходимы положительные площади.")
    cents = int(total / CENT)
    exact = [cents * weight / denominator for weight in weights]
    allocated = [share.numerator // share.denominator for share in exact]
    remaining = cents - sum(allocated)
    order = sorted(range(len(weights)), key=lambda i: (-(exact[i] - allocated[i]), i))
    for index in order[:remaining]:
        allocated[index] += 1
    return [Decimal(value) * CENT for value in allocated]


def _report_skip_action(inputs, reports, report_id):
    if len(reports) > 1:
        return "skip_many_reports"
    if report_id is not None:
        if reports[0]["company_id"] != inputs["company_id"]:
            return "skip_other_company"
        if str(reports[0]["status"] or "") in ("Размещен", "Размещён", "Архив"):
            return "skip_protected_report"
    return None


def _choose_action(inputs, reports, report_id, matches, existing):
    report_skip = _report_skip_action(inputs, reports, report_id)
    if report_skip:
        return report_skip
    if len(matches) > 1:
        return "skip_ambiguous"
    if existing and int(existing["is_manual"] or 0) and not inputs["override_manual"]:
        return "skip_manual"
    if existing and not inputs["update_existing"]:
        return "skip_exists"
    if existing:
        return "update"
    if report_id is None:
        return "create" if inputs["create_missing"] else "skip_report"
    return "insert"


def _check_area_action(mode, area, action):
    if mode in {"area", "monthly", "split"} and area <= 0:
        return "skip_area" if action in {"insert", "update", "create"} else action
    return action


def _preview_rows(conn, inputs, work, table, houses):
    rows = []
    for h in houses:
        hid = int(h["id"])
        area = _decimal(h["total_area"])
        if not area.is_finite() or not isfinite(float(area)):
            raise ValueError("Некорректная площадь выбранного дома.")
        reports = conn.execute(
            "SELECT * FROM reports WHERE house_id=? AND year=? ORDER BY id",
            (hid, inputs["year"]),
        ).fetchall()
        report_id = int(reports[0]["id"]) if len(reports) == 1 else None
        matches = _existing_rows(conn, table, report_id, inputs["work_id"], work["name"]) if report_id else []
        existing = matches[0] if len(matches) == 1 else None
        action = _choose_action(inputs, reports, report_id, matches, existing)
        action = _check_area_action(inputs["mode"], area, action)
        period = None
        if action == "create":
            period = management_period(inputs["year"], h["management_start"], h["management_end"])
            if period is None:
                action = "skip_period"
        rows.append({
            "house_id": hid, "address": str(h["address"] or ""), "area": str(area),
            "house_state": _fingerprint(h),
            "report_id": report_id, "existing_id": int(existing["id"]) if existing else None,
            "existing_state": _fingerprint(existing),
            "match_ids": [int(r["id"]) for r in matches],
            "report_ids": [int(r["id"]) for r in reports],
            "report_state": [_fingerprint(r) for r in reports],
            "action": action,
            "new_period": period,
            "opening_state": db.report_opening_state(conn, hid, inputs["year"], period[0]) if period is not None else None,
            "unit": "", "price": 0.0, "quantity": 0.0, "cost": 0.0,
        })
    return rows


def _calculate_row(area, mode, rate, total, qty, months, split_cost):
    if mode == "monthly":
        line_qty = area
        price = rate * months
        cost = price * line_qty
        unit = "м²"
    elif mode == "area":
        line_qty = area
        price = rate
        cost = price * line_qty
        unit = "м²"
    elif mode == "fixed":
        line_qty = Decimal(1)
        price = total
        cost = total
        unit = "усл."
    elif mode == "split":
        line_qty = area
        cost = split_cost
        price = cost / line_qty
        unit = "м²"
    else:
        line_qty = qty
        price = rate
        cost = price * line_qty
        unit = "усл."
    if not all(isfinite(float(value)) and (not value or float(value) != 0)
               for value in (cost, price, line_qty)):
        raise ValueError("Результат расчета превышает допустимый числовой диапазон.")
    return {"cost": float(cost), "price": float(price), "quantity": float(line_qty), "unit": unit}


def _calculate_rows(inputs, rows):
    actionable = [r for r in rows if r["action"] in ("insert", "update", "create")]
    mode = inputs["mode"]
    rate = _decimal(inputs["rate"] or 0)
    total = _decimal(inputs["total"] or 0)
    qty = _decimal(inputs["quantity"] or 0)
    months = int(inputs["months"])
    split_costs = (
        _split_cents(total, [_decimal(r["area"]) for r in actionable])
        if mode == "split" and actionable else []
    )
    for idx, row in enumerate(actionable):
        area = _decimal(row["area"])
        split_cost = split_costs[idx] if mode == "split" else None
        try:
            row.update(_calculate_row(area, mode, rate, total, qty, months, split_cost))
        except DecimalException as exc:
            raise ValueError("Результат расчета превышает допустимый числовой диапазон.") from exc
    return actionable


def build_plan(conn, raw_inputs: dict[str, Any]) -> dict[str, Any]:
    inputs = validate_inputs(raw_inputs)
    company = conn.execute("SELECT id FROM companies WHERE id=?", (inputs["company_id"],)).fetchone()
    work = conn.execute("SELECT * FROM work_items WHERE id=? AND is_active=1", (inputs["work_id"],)).fetchone()
    if not company or not work:
        raise ValueError("Управляющая организация или работа больше не существует.")
    section = str(work["category"] or "").strip()
    if section not in TABLES:
        raise ValueError("У выбранной работы должен быть указан раздел формы: Содержание, Текущий ремонт или Управление.")
    table = TABLES[section]
    selected_ids = inputs["house_ids"]
    placeholders = ",".join("?" for _ in selected_ids)
    houses = conn.execute(
        f"""SELECT * FROM houses
            WHERE company_id=? AND status!='Архив' AND id IN ({placeholders})
            ORDER BY address, id""",
        (inputs["company_id"], *selected_ids),
    ).fetchall()
    if {int(h["id"]) for h in houses} != set(selected_ids):
        raise ValueError("Список домов изменился. Обновите выбор домов.")
    rows = _preview_rows(conn, inputs, work, table, houses)
    actionable = _calculate_rows(inputs, rows)
    total_cost = float(sum((_decimal(r["cost"]) for r in actionable), Decimal(0)))
    if not isfinite(total_cost):
        raise ValueError("Общая стоимость превышает допустимый числовой диапазон.")
    summary = {
        "insert": sum(r["action"] in ("insert", "create") for r in rows),
        "update": sum(r["action"] == "update" for r in rows),
        "skip": sum(r["action"].startswith("skip") for r in rows),
        "create_reports": sum(r["action"] == "create" for r in rows),
        "cost": total_cost,
    }
    return {
        "inputs": inputs,
        "work_state": _fingerprint(work),
        "work_name": str(work["name"]),
        "section": section, "table": table,
        "rows": rows, "summary": summary,
    }


def _write_content(conn, row, rid, wid, work_name):
    action = row["action"]
    cost, price, qty, unit = (row["cost"], row["price"], row["quantity"], row["unit"])
    existing_id = row["existing_id"]
    if action == "update":
        conn.execute("""UPDATE report_content_items SET unit=?, unit_price=?, plan_qty=?,
            plan_cost=?, actual_qty=?, actual_cost=?, source='массовое применение',
            is_manual=0 WHERE id=? AND report_id=?""",
            (unit, price, qty, cost, qty, cost, existing_id, rid))
    else:
        pos = conn.execute("SELECT COALESCE(MAX(position),0)+1 FROM report_content_items WHERE report_id=?", (rid,)).fetchone()[0]
        conn.execute("""INSERT INTO report_content_items
            (report_id,work_item_id,name,unit,unit_price,plan_qty,plan_cost,actual_qty,
             actual_cost,source,is_manual,position)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
            (rid, wid, work_name, unit, price, qty, cost, qty, cost, MASS_SOURCE, 0, pos))


def _write_repair(conn, row, rid, wid, work_name):
    action = row["action"]
    cost, qty, unit = (row["cost"], row["quantity"], row["unit"])
    existing_id = row["existing_id"]
    volume = f"{qty:g} {unit}" if qty else unit
    if action == "update":
        conn.execute("""UPDATE report_repair_items SET cost=?,volume=?,source='массовое применение',
            is_manual=0 WHERE id=? AND report_id=?""", (cost, volume, existing_id, rid))
    else:
        pos = conn.execute("SELECT COALESCE(MAX(position),0)+1 FROM report_repair_items WHERE report_id=?", (rid,)).fetchone()[0]
        conn.execute("""INSERT INTO report_repair_items
            (report_id,work_item_id,name,basis,cost,volume,act_details,source,is_manual,position)
            VALUES(?,?,?,?,?,?,?,?,?,?)""",
            (rid, wid, work_name, "", cost, volume, "", MASS_SOURCE, 0, pos))


def _write_management(conn, row, rid, wid, work_name):
    action = row["action"]
    cost, price, qty, unit = (row["cost"], row["price"], row["quantity"], row["unit"])
    existing_id = row["existing_id"]
    if action == "update":
        conn.execute("""UPDATE report_management_items SET unit=?,unit_price=?,qty=?,cost=?,
            source='массовое применение',is_manual=0 WHERE id=? AND report_id=?""",
            (unit, price, qty, cost, existing_id, rid))
    else:
        pos = conn.execute("SELECT COALESCE(MAX(position),0)+1 FROM report_management_items WHERE report_id=?", (rid,)).fetchone()[0]
        conn.execute("""INSERT INTO report_management_items
            (report_id,work_item_id,name,unit,unit_price,qty,cost,source,is_manual,position)
            VALUES(?,?,?,?,?,?,?,?,?,?)""",
            (rid, wid, work_name, unit, price, qty, cost, MASS_SOURCE, 0, pos))


def _write_section_row(conn, table, row, rid, wid, work_name):
    if table == "report_content_items":
        _write_content(conn, row, rid, wid, work_name)
    elif table == "report_repair_items":
        _write_repair(conn, row, rid, wid, work_name)
    else:
        _write_management(conn, row, rid, wid, work_name)


def apply_plan(conn, preview: dict[str, Any]) -> dict[str, Any]:
    """Write only what the user saw. Refuse stale data, and roll back atomically."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        try:
            current = build_plan(conn, preview["inputs"])
        except ValueError as exc:
            raise OutdatedPreview("Данные изменились с момента предпросмотра. Обновите его.") from exc
        if current != preview:
            raise OutdatedPreview("Данные изменились с момента предпросмотра. Обновите его.")
        if not current["summary"]["insert"] and not current["summary"]["update"]:
            raise ValueError("Нет изменений для применения.")
        work_name = preview["work_name"]
        table = preview["table"]
        wid = preview["inputs"]["work_id"]
        cid = preview["inputs"]["company_id"]
        year = preview["inputs"]["year"]
        for row in preview["rows"]:
            action = row["action"]
            if action not in ("insert", "update", "create"):
                continue
            rid = row["report_id"]
            if action == "create":
                start, end, show_period = row["new_period"]
                rid = db.create_report_in_conn(conn, cid, row["house_id"], year, start, end, show_period)
            _write_section_row(conn, table, row, rid, wid, work_name)
            # Editing a checked report invalidates the previous check.
            conn.execute(
                "UPDATE reports SET status=CASE WHEN status='Проверен' "
                "THEN 'Черновик' ELSE status END, updated_at=CURRENT_TIMESTAMP "
                "WHERE id=?", (rid,)
            )
        conn.commit()
        return preview["summary"]
    except Exception:
        conn.rollback()
        raise
