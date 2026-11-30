"""Explicit selection of report signatories, with a local historical snapshot."""
from __future__ import annotations

import base64
import json
from contextlib import closing

from . import db, signing_store
from .utils import iso_date, parse_date, record_id

PRIVACY_MODES = {
    "full": "Полные реквизиты",
    "house_mark": "Скрыть подписи представителей МКД, сохранить ФИО",
    "house_identity": "Скрыть ФИО, сведения и подписи представителей МКД",
    "all_identity": "Скрыть персональные реквизиты и изображения всех подписантов",
}
HIDDEN = "Данные скрыты в целях безопасности персональных данных"
SIGNATURE_LINE = "________________"
INVALID_PRIVACY = "Неизвестный режим скрытия реквизитов."
INVALID_SNAPSHOT = "Некорректный снимок подписантов. Повторно выберите подписантов."


def _person_data(row):
    data = json.loads(row["data_json"])
    if not isinstance(data, dict) or not isinstance(data.get("full_name"), str) or not data["full_name"].strip():
        raise ValueError("Некорректная карточка подписанта. Проверьте реквизиты.")
    return data


def _valid_on_date(data, day):
    start, end = data.get("valid_from"), data.get("valid_to")
    first = parse_date(start) if start else None
    last = parse_date(end) if end else None
    return (not start or first is not None and first <= day) and (
        not end or last is not None and last >= day)


def available_people(conn, report, signing_date):
    day = parse_date(signing_date)
    if day is None:
        raise ValueError("Укажите дату подписания в формате ДД.ММ.ГГГГ.")
    result = []
    for row in conn.execute("""SELECT * FROM signatories WHERE company_id=? OR house_id=?
                                ORDER BY company_id IS NULL,id""",
                            (report["company_id"], report["house_id"])):
        data = _person_data(row)
        if not _valid_on_date(data, day):
            continue
        result.append({"id": row["id"], "side": "company" if row["company_id"] else "house",
                       "name": str(data.get("full_name") or ""), "role": str(data.get("role") or ""),
                       "position": str(data.get("position") or ""), "details": data})
    return result


def read_snapshot(report_id, conn=None):
    if conn is None:
        with closing(db.connect()) as connection:
            return read_snapshot(report_id, connection)
    row = conn.execute("SELECT snapshot_json FROM report_signing WHERE report_id=?", (report_id,)).fetchone()
    return db.decode_signing_snapshot(row[0]) if row else {}


def report_context(report):
    return {key: report[key] for key in ("company_id", "house_id", "year", "period_start", "period_end")}


def _encoded_image(record):
    if not record.get("content"):
        return None
    return {"content": base64.b64encode(record["content"]).decode("ascii"),
            "settings": record["settings"]}


def _hidden_identity(side, privacy):
    return privacy == "all_identity" or (side == "house" and privacy == "house_identity")


def _hidden_mark(side, privacy):
    return _hidden_identity(side, privacy) or (side == "house" and privacy == "house_mark")


def _capture_images(conn, snapshot, company_id):
    if not snapshot["insert_images"]:
        return
    privacy = snapshot["privacy"]
    for person in snapshot["people"]:
        if not _hidden_mark(person["side"], privacy):
            person["image"] = _encoded_image(signing_store.read_signature(person["id"], conn))
    if privacy != "all_identity" and any(p["side"] == "company" for p in snapshot["people"]):
        options = signing_store.read_options(company_id, conn)
        snapshot["stamp"] = _encoded_image({"content": options["stamp"], "settings": options["stamp_settings"]})


def _public_person(person, privacy, insert_images):
    side = person["side"]
    identity_hidden = _hidden_identity(side, privacy)
    mark_hidden = _hidden_mark(side, privacy)
    return {
        "label": "Представитель УО" if side == "company" else "Представитель собственников МКД",
        "name": HIDDEN if identity_hidden else person["name"],
        "position": "" if identity_hidden else person["position"] or person["role"],
        "mark": HIDDEN if mark_hidden else SIGNATURE_LINE,
        "image": person.get("image") if insert_images and not mark_hidden else None,
    }


def _valid_public_person(person):
    return (isinstance(person, dict)
            and person.get("side") in ("company", "house")
            and all(isinstance(person.get(key), str) for key in ("name", "position", "role")))


def _validate_public_snapshot(snapshot):
    if not isinstance(snapshot, dict):
        raise ValueError(INVALID_SNAPSHOT)
    privacy = snapshot.get("privacy", "full")
    if not isinstance(privacy, str) or privacy not in PRIVACY_MODES:
        raise ValueError(INVALID_PRIVACY)
    if not isinstance(snapshot.get("insert_images", False), bool):
        raise ValueError(INVALID_SNAPSHOT)
    people = snapshot.get("people")
    if not isinstance(people, list) or not people or not all(map(_valid_public_person, people)):
        raise ValueError(INVALID_SNAPSHOT)
    day = snapshot.get("date")
    if not isinstance(day, str) or not parse_date(day):
        raise ValueError(INVALID_SNAPSHOT)


def public_block(snapshot):
    """Allowlist output fields; hidden personal data and images never enter renderers."""
    if snapshot is None or snapshot == {}:
        return {}
    _validate_public_snapshot(snapshot)
    privacy = snapshot.get("privacy", "full")
    insert_images = snapshot.get("insert_images", False)
    has_company = any(person["side"] == "company" for person in snapshot["people"])
    return {"date": snapshot["date"],
            "people": [_public_person(person, privacy, insert_images) for person in snapshot["people"]],
            "stamp": snapshot.get("stamp") if insert_images and has_company and privacy != "all_identity" else None}

def verify_snapshot(bundle):
    snapshot = bundle.get("signing")
    if snapshot is None or snapshot == {}:
        return
    _validate_public_snapshot(snapshot)
    if snapshot.get("context") != report_context(bundle["report"]):
        raise ValueError("Изменился период или объект отчета. Повторно выберите подписантов либо уберите блок.")


def _require_previous(conn, report_id, expected_snapshot):
    if expected_snapshot is not None and read_snapshot(report_id, conn) != expected_snapshot:
        raise ValueError("Реквизиты подписантов изменились в другом окне. Откройте их повторно.")


def save_selection(report_id, signing_date, selected_ids, *, expected_context=None,
                   expected_snapshot=None, privacy="full", insert_images=False):
    if not isinstance(privacy, str) or privacy not in PRIVACY_MODES:
        raise ValueError(INVALID_PRIVACY)
    if not isinstance(insert_images, bool):
        raise ValueError(INVALID_SNAPSHOT)
    day = iso_date(signing_date)
    if not day:
        raise ValueError("Укажите корректную дату подписания.")
    ids = list(dict.fromkeys(record_id(ident) for ident in selected_ids))
    if not ids:
        raise ValueError("Выберите хотя бы одного подписанта.")
    with closing(db.connect()) as conn, conn:
        conn.execute(db.BEGIN_IMMEDIATE_SQL)
        report = conn.execute("SELECT * FROM reports WHERE id=?", (report_id,)).fetchone()
        if report is None:
            raise ValueError("Отчет не найден.")
        _require_previous(conn, report_id, expected_snapshot)
        context = report_context(report)
        if expected_context is not None and context != expected_context:
            raise ValueError("Отчет изменился. Откройте выбор подписантов повторно.")
        available = {person["id"]: person for person in available_people(conn, report, day)}
        if any(ident not in available for ident in ids):
            raise ValueError("Подписант не относится к отчету или не уполномочен на указанную дату.")
        snapshot = {"date": day, "context": context, "people": [available[ident] for ident in ids],
                    "privacy": privacy, "insert_images": insert_images}
        _capture_images(conn, snapshot, report["company_id"])
        conn.execute("""INSERT INTO report_signing(report_id,snapshot_json) VALUES(?,?)
            ON CONFLICT(report_id) DO UPDATE SET snapshot_json=excluded.snapshot_json
            WHERE snapshot_json<>excluded.snapshot_json""",
            (report_id, json.dumps(snapshot, ensure_ascii=False, sort_keys=True)))
        return snapshot


def clear_selection(report_id, *, expected_snapshot=None):
    with closing(db.connect()) as conn, conn:
        conn.execute(db.BEGIN_IMMEDIATE_SQL)
        _require_previous(conn, report_id, expected_snapshot)
        conn.execute("DELETE FROM report_signing WHERE report_id=?", (report_id,))
