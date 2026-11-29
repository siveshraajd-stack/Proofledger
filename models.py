"""Pydantic data models. Money is always Decimal (serialised as strings)."""
from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
from enum import Enum
from typing import Optional

from pydantic import BaseModel, Field, field_validator


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class DocKind(str, Enum):
    purchase_order = "purchase_order"
    po_amendment = "po_amendment"
    delivery_note = "delivery_note"
    invoice = "invoice"
    credit_note = "credit_note"


class Severity(str, Enum):
    critical = "critical"
    warning = "warning"
    info = "info"


class GateDecision(str, Enum):
    PAY = "PAY"
    PAY_PARTIAL = "PAY_PARTIAL"
    HOLD = "HOLD"
    INCOMPLETE = "INCOMPLETE"


TIER_LABELS = {
    0: "T0 unverified statement",
    1: "T1 grounded in document",
    2: "T2 corroborated by independent document",
    3: "T3 rule-verified",
}


# ---------- raw extraction output (what an extractor / LLM returns) ----------
def _to_str(v: object) -> Optional[str]:
    if v is None:
        return None
    if isinstance(v, bool):
        return str(v)
    s = str(v).strip()
    return s or None


class RawLine(BaseModel):
    description: str
    hsn: Optional[str] = None
    qty: Optional[str] = None
    unit: Optional[str] = None
    rate: Optional[str] = None
    tax_rate: Optional[str] = None
    amount: Optional[str] = None

    @field_validator("*", mode="before")
    @classmethod
    def _coerce(cls, v):
        return _to_str(v)


class RawFields(BaseModel):
    number: Optional[str] = None
    date: Optional[str] = None
    supplier_name: Optional[str] = None
    supplier_gstin: Optional[str] = None
    buyer_name: Optional[str] = None
    buyer_gstin: Optional[str] = None
    place_of_supply: Optional[str] = None
    po_reference: Optional[str] = None
    items: list[RawLine] = Field(default_factory=list)
    taxable_value: Optional[str] = None
    cgst: Optional[str] = None
    sgst: Optional[str] = None
    igst: Optional[str] = None
    total: Optional[str] = None
    bank_account: Optional[str] = None
    bank_ifsc: Optional[str] = None
    discount: Optional[str] = None
    charges: list[str] = Field(default_factory=list)   # freight / packing / other charges, one entry each
    round_off: Optional[str] = None
    reverse_charge: Optional[str] = None
    supply_type: Optional[str] = None
    invoice_reference: Optional[str] = None            # credit notes: the invoice they adjust

    @field_validator(
        "number", "date", "supplier_name", "supplier_gstin", "buyer_name", "buyer_gstin",
        "place_of_supply", "po_reference", "taxable_value", "cgst", "sgst", "igst", "total",
        "bank_account", "bank_ifsc", "discount", "round_off", "reverse_charge", "supply_type",
        "invoice_reference", mode="before",
    )
    @classmethod
    def _coerce(cls, v):
        return _to_str(v)

    @field_validator("charges", mode="before")
    @classmethod
    def _coerce_charges(cls, v):
        if v is None:
            return []
        if not isinstance(v, list):
            v = [v]
        return [x for x in (_to_str(i) for i in v) if x]


# ---------- normalised document ----------
class LineItem(BaseModel):
    description: str
    hsn: Optional[str] = None
    qty: Decimal
    unit: Optional[str] = None
    rate: Decimal
    tax_rate: Optional[Decimal] = None
    amount: Optional[Decimal] = None
    src_index: Optional[int] = None  # 1-based position in the raw extraction


class ExtractedDoc(BaseModel):
    id: str
    filename: str
    sha256: str
    kind: DocKind
    kind_source: str = "auto"  # auto | user
    extractor: str = "rules"  # rules | llm
    pages: int = 1
    number: Optional[str] = None
    doc_date: Optional[date] = None
    supplier_name: Optional[str] = None
    supplier_gstin: Optional[str] = None
    buyer_name: Optional[str] = None
    buyer_gstin: Optional[str] = None
    place_of_supply_code: Optional[str] = None
    po_reference: Optional[str] = None
    items: list[LineItem] = Field(default_factory=list)
    taxable_value: Optional[Decimal] = None
    cgst: Optional[Decimal] = None
    sgst: Optional[Decimal] = None
    igst: Optional[Decimal] = None
    total: Optional[Decimal] = None
    bank_account_masked: Optional[str] = None
    bank_ifsc: Optional[str] = None
    bank_hash: Optional[str] = None
    discount: Optional[Decimal] = None          # positive number = amount deducted
    charges_total: Optional[Decimal] = None     # freight + packing + other charges (taxable value adds)
    round_off: Optional[Decimal] = None         # may be negative
    reverse_charge: Optional[bool] = None
    supply_type: Optional[str] = None           # B2B | SEZ | EXPORT
    invoice_reference: Optional[str] = None
    low_confidence: list[str] = Field(default_factory=list)  # OCR: fields read with low confidence
    ungrounded: list[str] = Field(default_factory=list)
    parse_issues: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)
    text: str = ""
    created_at: str = Field(default_factory=utcnow)


# ---------- analysis output ----------
class Claim(BaseModel):
    id: str
    doc_id: str
    doc_name: str
    doc_kind: str
    field: str
    label: str
    value: str
    tier: int
    tier_label: str
    reason: str
    counts_toward_payment: bool = True


class Finding(BaseModel):
    id: str
    code: str
    title: str
    severity: Severity
    explanation: str
    doc_ids: list[str] = Field(default_factory=list)
    blocks_payment: bool = False
    amount_at_risk: Optional[Decimal] = None
    missing_evidence: list[str] = Field(default_factory=list)
    recommended_action: str = ""


class Gate(BaseModel):
    decision: GateDecision
    credit_notes_applied: Optional[Decimal] = None
    invoice_total: Optional[Decimal] = None
    supported_amount: Optional[Decimal] = None
    payable_amount: Optional[Decimal] = None
    withheld_amount: Optional[Decimal] = None
    blocking_finding_ids: list[str] = Field(default_factory=list)
    summary: str = ""


class Analysis(BaseModel):
    claims: list[Claim]
    findings: list[Finding]
    gate: Gate
    invoice_key: Optional[dict] = None
    billing: list[dict] = Field(default_factory=list)   # {po_norm, item_norm, qty}: quantity billed per PO line
    itc: Optional[dict] = None                           # GSTR-2B reconciliation result for the invoice


# ---------- case ----------
class Statement(BaseModel):
    id: str
    text: str
    source: str
    speaker: Optional[str] = None
    finding_id: Optional[str] = None
    tier: int = 0
    tier_label: str = TIER_LABELS[0]
    counts_toward_payment: bool = False
    created_at: str = Field(default_factory=utcnow)


class CallRecord(BaseModel):
    """A human-approved verification call. Phone numbers are never stored in full here."""
    id: str
    finding_id: Optional[str] = None
    gstin: str
    phone_masked: str
    script: str
    script_sha256: str
    language: str = "en"
    status: str = "proposed"      # proposed | approved | completed | rejected | failed
    provider: Optional[str] = None
    provider_call_id: Optional[str] = None
    proposed_by: Optional[str] = None
    approved_by: Optional[str] = None
    transcript: Optional[str] = None
    translated_transcript: Optional[str] = None
    statement_id: Optional[str] = None
    created_at: str = Field(default_factory=utcnow)
    approved_at: Optional[str] = None


class Decision(BaseModel):
    decision: str  # approve | reject
    reviewer: str
    reason: str
    override: bool = False
    gate_at_decision: str
    decided_at: str = Field(default_factory=utcnow)


def utcnow_us() -> str:
    """Microsecond timestamp: orders cases for cumulative billing."""
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


class Case(BaseModel):
    id: str
    name: str
    status: str = "open"  # open | approved | rejected
    created_at: str = Field(default_factory=utcnow_us)
    updated_at: str = Field(default_factory=utcnow)
    documents: list[ExtractedDoc] = Field(default_factory=list)
    claims: list[Claim] = Field(default_factory=list)
    findings: list[Finding] = Field(default_factory=list)
    gate: Optional[Gate] = None
    statements: list[Statement] = Field(default_factory=list)
    decision: Optional[Decision] = None
    config_id: Optional[str] = None
    created_by: Optional[str] = None
    calls: list[CallRecord] = Field(default_factory=list)
    itc: Optional[dict] = None

    def public(self) -> dict:
        """JSON-safe dict WITHOUT raw document text."""
        d = self.model_dump(mode="json")
        for doc in d["documents"]:
            doc["text"] = ""
        return d
