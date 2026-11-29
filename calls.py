"""Human-approved verification calls (Phase 3.4).

Rules (see docs/NEXT_PHASES.md invariants):
- A call is NEVER placed automatically: a human previews the script and the number, approves per call.
- The number comes from the vendor master only, never from the document being checked.
- The script is a deterministic template filled from structured finding data, never from document text.
- The transcript is stored as a T0 statement: it can never change the payment gate.

Providers implement `CallProvider`. Only `MockProvider` is implemented and tested. `HttpCallProvider`
is a thin, UNTESTED adapter skeleton for a real telephony API: its endpoint shape, auth, supported
languages and pricing have NOT been verified against any vendor documentation (including CALL-E).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import urllib.request
from typing import Callable, Optional, Protocol

from .models import ExtractedDoc, Finding

CONSENT_NOTICE = ("This call may be recorded and a transcript kept for payment-verification and audit "
                  "purposes. If you do not agree, please say so now and we will end the call.")

PHONE_RE = re.compile(r"^\+?[0-9]{8,15}$")

_TOPIC = {
    "BANK_DETAILS_CHANGED": "the bank account for payments",
    "QTY_OVER_PO": "the quantity ordered and any agreed change to the purchase order",
    "QTY_OVER_GRN": "the quantity actually delivered",
    "RATE_MISMATCH": "the agreed rate",
    "LINE_NOT_ON_PO": "an item that is not on our purchase order",
    "DUPLICATE_INVOICE": "whether this invoice was already submitted",
    "GSTIN_INVALID": "your GST registration number",
    "SUPPLIER_MISMATCH": "which legal entity supplied the goods",
    "TAX_MATH": "the tax amounts on the invoice",
    "TAX_TYPE_MISMATCH": "the type of GST charged on the invoice",
    "UOM_MISMATCH": "the unit of measure used on the invoice",
}


def normalize_phone(p: str) -> str:
    q = re.sub(r"[\s\-().]", "", p or "")
    if not PHONE_RE.match(q):
        raise ValueError("phone must be 8-15 digits, optionally starting with +")
    return q


def mask_phone(p: str) -> str:
    return "X" * max(len(p) - 4, 4) + p[-4:]


def build_script(finding: Finding, inv: ExtractedDoc, vendor_name: str, language: str = "en") -> str:
    """Deterministic script from structured data only (finding code, invoice number/date, last 4 digits)."""
    topic = _TOPIC.get(finding.code, "a detail on the invoice")
    lines = [
        f"Hello, this is the accounts payable team calling for {vendor_name or 'your company'}.",
        CONSENT_NOTICE,
        f"We are checking invoice {inv.number or '(number unreadable)'} dated "
        f"{inv.doc_date.isoformat() if inv.doc_date else 'an unreadable date'}.",
        f"We would like to confirm {topic}.",
    ]
    if finding.code == "BANK_DETAILS_CHANGED" and inv.bank_account_masked:
        lines.append(f"Please confirm whether your bank account for payments now ends in {inv.bank_account_masked[-4:]}"
                     f"{' with IFSC ' + inv.bank_ifsc if inv.bank_ifsc else ''}.")
    lines += ["Please also tell us your name and role.",
              "We will follow up by email; nothing will be paid on the basis of this call alone."]
    return "\n".join(lines)


def script_hash(script: str) -> str:
    return hashlib.sha256(script.encode("utf-8")).hexdigest()


class CallProvider(Protocol):
    name: str

    def place_call(self, phone: str, script: str, language: str) -> str: ...

    def fetch_result(self, call_id: str) -> dict: ...   # {"status": "pending"|"completed"|"failed", "transcript": str|None}


class MockProvider:
    """Offline provider for demos and tests: no network, no credits, no real call."""
    name = "mock"

    def __init__(self, transcript: Optional[str] = None):
        self.transcript = transcript or ("(mock transcript) Caller identified as the supplier's accounts "
                                         "contact and said the details read out in the script are correct.")
        self.placed: list[dict] = []

    def place_call(self, phone: str, script: str, language: str) -> str:
        cid = f"mock-{len(self.placed) + 1}"
        self.placed.append({"id": cid, "phone_last4": phone[-4:], "script_sha256": script_hash(script),
                            "language": language})
        return cid

    def fetch_result(self, call_id: str) -> dict:
        if not any(c["id"] == call_id for c in self.placed):
            return {"status": "failed", "transcript": None}
        return {"status": "completed", "transcript": self.transcript}


class HttpCallProvider:
    """UNTESTED skeleton for a JSON-over-HTTP telephony API, enabled only by env vars.
    PROOFLEDGER_CALL_URL, PROOFLEDGER_CALL_TOKEN. The request/response shape below is a placeholder you
    must adapt to your provider's real documentation."""
    name = "http"

    def __init__(self) -> None:
        self.url = os.environ.get("PROOFLEDGER_CALL_URL", "").rstrip("/")
        self.token = os.environ.get("PROOFLEDGER_CALL_TOKEN", "")
        if not self.url or not self.token:
            raise RuntimeError("HttpCallProvider needs PROOFLEDGER_CALL_URL and PROOFLEDGER_CALL_TOKEN")

    def _req(self, path: str, body: Optional[dict] = None) -> dict:
        req = urllib.request.Request(
            f"{self.url}{path}", data=json.dumps(body).encode() if body is not None else None,
            headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=30) as r:  # noqa: S310 (operator-configured URL)
            return json.loads(r.read().decode())

    def place_call(self, phone: str, script: str, language: str) -> str:
        return str(self._req("/calls", {"to": phone, "script": script, "language": language})["id"])

    def fetch_result(self, call_id: str) -> dict:
        r = self._req(f"/calls/{call_id}")
        return {"status": r.get("status", "pending"), "transcript": r.get("transcript")}


Translator = Callable[[str, str], str]   # (text, source_language) -> English text


def lazy_indictrans2_translator() -> Translator:
    """Optional Tamil/Hindi -> English transcript translation via IndicTrans2.
    NOT IMPLEMENTED/TESTED here: model licence, weights and hardware needs were not verified. Wire your
    own function with the same signature into Service(translator=...). The result is still only T0."""
    raise NotImplementedError("IndicTrans2 is not bundled; pass your own translator to Service(...)")
