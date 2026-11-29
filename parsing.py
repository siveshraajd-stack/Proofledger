"""Number / date / text helpers shared by extraction, grounding and rules."""
from __future__ import annotations

import re
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

_NUM_TOKEN = re.compile(r"(?<![\w.])\d[\d,]*(?:\.\d+)?")
_DATE_TOKENS = [
    re.compile(r"\b\d{1,2}[/-]\d{1,2}[/-]\d{2,4}\b"),
    re.compile(r"\b\d{4}-\d{2}-\d{2}\b"),
    re.compile(r"\b\d{1,2}\s+[A-Za-z]{3,9},?\s+\d{4}\b"),
]
_DATE_FORMATS = [
    "%d/%m/%Y", "%d-%m-%Y", "%Y-%m-%d", "%d %b %Y", "%d %B %Y",
    "%d/%m/%y", "%d-%m-%y",
]
_CURRENCY = re.compile(r"(?i)(₹|rs\.?|inr)")


def to_decimal(value: object) -> Decimal | None:
    """Parse '₹ 1,00,000.50', '18%', 25, 25.0 -> Decimal. None if not a finite number."""
    if value is None or isinstance(value, bool):
        return None
    s = str(value).strip()
    s = _CURRENCY.sub("", s).replace(",", "").replace("%", "").replace(" ", "")
    if not s:
        return None
    try:
        d = Decimal(s)
    except InvalidOperation:
        return None
    return d if d.is_finite() else None


def parse_date(value: str | None) -> date | None:
    """Day-first parsing (Indian convention)."""
    if not value:
        return None
    s = re.sub(r"\s+", " ", value.replace(",", " ")).strip()
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def numeric_tokens(text: str) -> list[Decimal]:
    out: list[Decimal] = []
    for tok in _NUM_TOKEN.findall(text):
        d = to_decimal(tok)
        if d is not None:
            out.append(d)
    return out


def date_tokens(text: str) -> set[date]:
    found: set[date] = set()
    for pat in _DATE_TOKENS:
        for tok in pat.findall(text):
            d = parse_date(tok)
            if d:
                found.add(d)
    return found


def squash(s: str) -> str:
    """Lowercase and remove all whitespace - for forgiving substring checks."""
    return re.sub(r"\s+", "", s or "").lower()


def norm_text(s: str) -> str:
    """Case- and whitespace-insensitive form (OCR often drops spaces). Still strict about the words."""
    return re.sub(r"\s+", "", (s or "").lower())


def norm_id(s: str | None) -> str:
    """Normalise document numbers: 'INV-8831 ' == 'inv 8831' == 'INV8831'."""
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def money(d: Decimal) -> Decimal:
    return d.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
