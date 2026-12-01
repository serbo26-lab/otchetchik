from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from math import isfinite
from typing import Any, Iterable


def to_float(value: Any, default: float = 0.0) -> float:
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip().replace("\xa0", " ").replace(" ", "").replace(",", ".")
    if text == "":
        return default
    try:
        return float(Decimal(text))
    except (InvalidOperation, ValueError):
        return default


INVALID_RECORD_ID = "Некорректный идентификатор записи."


def record_id(value: Any, *, allow_empty: bool = False) -> int:
    """SQLite identities are exact integers, not rounded numeric amounts."""
    if allow_empty and (value is None or type(value) in (int, str) and value in ("", 0, "0")):
        return 0
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise ValueError(INVALID_RECORD_ID)
    raw = str(value).strip()
    if not raw.isascii() or not raw.isdecimal() or len(raw) > 19:
        raise ValueError(INVALID_RECORD_ID)
    result = int(raw)
    if not 0 < result <= 2**63 - 1:
        raise ValueError(INVALID_RECORD_ID)
    return result


def claim_count(value: Any) -> int:
    """Keep saved counts within the same exact integer range as the editor."""
    message = "Претензионная работа: требуется целое неотрицательное количество."
    try:
        amount = Decimal(str(0 if value is None or value == "" else value))
    except (InvalidOperation, ValueError):
        raise ValueError(message) from None
    if (not amount.is_finite() or not 0 <= amount <= 2**53 - 1
            or amount != amount.to_integral_value()):
        raise ValueError(message)
    return int(amount)


def validate_claim_counts(claims: dict) -> None:
    for field in ("pretensions_count", "lawsuits_count"):
        claim_count(claims.get(field, 0))


def validate_xlsx_text(value: Any) -> None:
    """openpyxl truncates oversized strings silently; refuse instead."""
    if isinstance(value, str) and len(value.encode("utf-16-le")) // 2 > 32767:
        raise ValueError("Текст превышает ограничение Excel (32767 символов). Сократите текст или выберите другой формат.")


def finite_total(values: Iterable[Any]) -> float:
    """Keep the established float accumulation order, but never return infinity."""
    total = 0.0
    for value in values:
        raw = str(value if value is not None else "").strip().replace("\xa0", "").replace(" ", "").replace(",", ".")
        try:
            decimal = Decimal(raw) if raw else Decimal(0)
            number = float(decimal)
        except (InvalidOperation, ValueError, OverflowError):
            raise ValueError("Итоговая сумма содержит некорректное число.") from None
        if decimal and not number:
            raise ValueError("Итоговая сумма содержит слишком малое числовое значение.")
        total += number
    if not isfinite(total):
        raise ValueError("Итоговая сумма превышает допустимый числовой диапазон.")
    return total


def money(value: Any) -> str:
    num = to_float(value)
    sign = "-" if num < 0 else ""
    num = abs(num)
    s = f"{num:,.2f}".replace(",", " ").replace(".", ",")
    if s.endswith(",00"):
        s = s[:-3]
    return f"{sign}{s}"


def balance_text(value: Any) -> str:
    num = to_float(value)
    if num < 0:
        return f"перерасход {money(abs(num))} руб."
    if num > 0:
        return f"остаток {money(num)} руб."
    return "0 руб."


def parse_date(value: str | None) -> date | None:
    if not isinstance(value, str) or not value:
        return None
    value = value.strip()
    for fmt in ("%d.%m.%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            pass
    return None


def format_date(value: str | date | None) -> str:
    if value is None:
        return ""
    if isinstance(value, date):
        return value.strftime("%d.%m.%Y")
    parsed = parse_date(str(value))
    return parsed.strftime("%d.%m.%Y") if parsed else str(value)


def iso_date(value: str | date | None) -> str:
    if value is None:
        return ""
    if isinstance(value, date):
        return value.isoformat()
    parsed = parse_date(str(value))
    return parsed.isoformat() if parsed else ""


def full_year_period(year: int) -> tuple[str, str]:
    return f"{year}-01-01", f"{year}-12-31"


def management_period(year: int, management_start=None, management_end=None):
    """Intersect the known management dates with the requested reporting year.

    Empty bounds are unknown; invalid or nonintersecting bounds require review.
    """
    year_start, year_end = full_year_period(year)
    first, last = iso_date(management_start), iso_date(management_end)
    if (management_start and not first) or (management_end and not last):
        return None
    start, end = max(year_start, first or year_start), min(year_end, last or year_end)
    if start > end:
        return None
    return start, end, (start, end) != (year_start, year_end)


def is_full_year(year: int, start: str | None, end: str | None) -> bool:
    a, b = full_year_period(year)
    return iso_date(start) == a and iso_date(end) == b

