"""Grounding check: every extracted value must literally appear in the document.

This is what makes an LLM extractor safe to use: a hallucinated or injected value
that is not printed on the page is flagged and treated as T0 (unverified).
"""
from __future__ import annotations

import re
from decimal import Decimal

from .gstin import normalize_gstin
from .models import RawFields
from .parsing import date_tokens, numeric_tokens, parse_date, squash, to_decimal

_TOL = Decimal("0.005")


def _num_in(value: str | None, tokens: list[Decimal]) -> bool:
    d = to_decimal(value)
    if d is None:
        return False
    return any(abs(d - t) <= _TOL for t in tokens)


def _text_in(value: str | None, squashed_text: str) -> bool:
    return bool(value) and squash(value or "") in squashed_text


def ground(raw: RawFields, text: str) -> list[str]:
    """Return names of fields whose value is NOT found in `text`."""
    bad: list[str] = []
    sq = squash(text)
    upper_nospace = re.sub(r"\s+", "", text).upper()
    acct_text = re.sub(r"[\s-]", "", text)
    tokens = numeric_tokens(text)
    dates = date_tokens(text)

    for f in ("number", "supplier_name", "buyer_name", "po_reference", "bank_ifsc", "place_of_supply",
              "invoice_reference", "reverse_charge", "supply_type"):
        v = getattr(raw, f)
        if v and not _text_in(v, sq):
            bad.append(f)
    for f in ("supplier_gstin", "buyer_gstin"):
        v = getattr(raw, f)
        if v and normalize_gstin(v) not in upper_nospace:
            bad.append(f)
    if raw.bank_account and re.sub(r"[\s-]", "", raw.bank_account) not in acct_text:
        bad.append("bank_account")
    if raw.date:
        d = parse_date(raw.date)
        if d is None or d not in dates:
            bad.append("date")
    for f in ("taxable_value", "cgst", "sgst", "igst", "total", "discount", "round_off"):
        v = getattr(raw, f)
        if v and not _num_in(v.lstrip("-+("), tokens):
            bad.append(f)
    for i, c in enumerate(raw.charges, 1):
        if not _num_in(c, tokens):
            bad.append(f"charges[{i}]")
    for i, it in enumerate(raw.items, 1):
        if not _text_in(it.description, sq):
            bad.append(f"items[{i}].description")
        if it.hsn and not _text_in(it.hsn, sq):
            bad.append(f"items[{i}].hsn")
        for f in ("qty", "rate", "tax_rate", "amount"):
            v = getattr(it, f)
            if v and not _num_in(v, tokens):
                bad.append(f"items[{i}].{f}")
    return bad
