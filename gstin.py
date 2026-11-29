"""GSTIN validation: structure + mod-36 checksum.

The checksum is the widely used community-documented algorithm (it is not
officially published by GSTN). A valid result means "well-formed and
typo-free", NOT "registered on the GST portal".
"""
from __future__ import annotations

import re
from dataclasses import dataclass

_CHARSET = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
_PATTERN = re.compile(r"^(\d{2})([A-Z]{5}\d{4}[A-Z])([1-9A-Z])Z([0-9A-Z])$")
_VALID_STATE_CODES = {f"{i:02d}" for i in range(1, 39)} | {"97", "99"}


@dataclass(frozen=True)
class GstinResult:
    ok: bool
    reason: str
    state_code: str | None = None


def normalize_gstin(value: str) -> str:
    return re.sub(r"\s+", "", value or "").upper()


def checksum_char(first14: str) -> str:
    total = 0
    for i, ch in enumerate(first14):
        product = _CHARSET.index(ch) * (1 if i % 2 == 0 else 2)
        total += product // 36 + product % 36
    return _CHARSET[(36 - total % 36) % 36]


def validate_gstin(value: str | None) -> GstinResult:
    g = normalize_gstin(value or "")
    if not g:
        return GstinResult(False, "empty")
    if len(g) != 15:
        return GstinResult(False, f"length is {len(g)}, expected 15")
    m = _PATTERN.match(g)
    if not m:
        return GstinResult(False, "format does not match the GSTIN structure")
    if m.group(1) not in _VALID_STATE_CODES:
        return GstinResult(False, f"unknown state code {m.group(1)}", m.group(1))
    if checksum_char(g[:14]) != g[14]:
        return GstinResult(False, "checksum character is wrong (likely a typo)", m.group(1))
    return GstinResult(True, "format and checksum valid (not a registry lookup)", m.group(1))


def make_gstin(state_code: str, pan: str, entity: str = "1") -> str:
    """Build a valid GSTIN (used for synthetic samples and tests)."""
    body = f"{state_code}{pan}{entity}Z"
    return body + checksum_char(body)
