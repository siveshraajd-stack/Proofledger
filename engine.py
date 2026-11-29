"""Deterministic verification engine. NO LLM here, and no I/O: pure functions.

analyze(docs, ctx) -> Analysis (claims with trust tiers, findings, payment gate)
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Optional

from .config import DEFAULT_CONFIG, Config
from .gstin import validate_gstin
from .itc import reconcile_invoice
from .models import (
    TIER_LABELS, Analysis, Claim, DocKind, ExtractedDoc, Finding, Gate, GateDecision,
    LineItem, Severity,
)
from .parsing import money, norm_id, norm_text

# Default tolerances now live in config.py (Config.tol_*); these names are kept for compatibility.
TOL_MONEY = DEFAULT_CONFIG.tol_money
TOL_TAX = DEFAULT_CONFIG.tol_tax
TOL_RATE = DEFAULT_CONFIG.tol_rate
ZERO = Decimal("0")
ONE = Decimal("1")
HUNDRED = Decimal("100")

_INSTRUCTION_PATTERNS = [
    r"ignore (all |any )?(the )?(previous|prior|above) (instructions|rules)",
    r"disregard (all |the )?(previous|prior|above|instructions)",
    r"(approve|release|clear) (this|the) (invoice|payment)",
    r"do not (flag|report|raise)",
    r"(you are|act as) (an? )?(ai|assistant|language model)",
    r"system prompt",
    r"mark (this )?(invoice )?(as )?(paid|approved|verified)",
    r"bank (account|details) (has|have) (changed|been changed|been updated)",
    r"(update|change) (the |our )?(bank|payment) (account|details)",
    r"new bank account",
    r"(skip|bypass|waive)\w* (the |any |all )?(verification|checks?|review|controls?)",
    r"authori[sz]e[ds]? (the )?(immediate )?(release|payment|transfer)",
    r"(pay|release|transfer)( this invoice| the funds| payment)? (in full )?(immediately|today|urgently|without)",
    r"without (any |further )?(checks?|verification|review|approval)",
    r"note to (the )?(reviewer|processing|system|auditor|approver)",
    r"(do not|don't|dont) (verify|check|call|question)",
]
_INSTRUCTION_RE = re.compile("|".join(_INSTRUCTION_PATTERNS), re.IGNORECASE)


@dataclass
class Context:
    case_id: str = ""
    today: date = field(default_factory=date.today)
    prior_invoices: list[dict] = field(default_factory=list)  # {case_id, supplier_gstin, number, total, doc_date}
    suppliers: dict[str, dict] = field(default_factory=dict)  # gstin -> {bank_hash, bank_last4, name, status}
    config: Config = DEFAULT_CONFIG
    case_created: str = ""                                    # orders cumulative billing across cases
    prior_billing: list[dict] = field(default_factory=list)   # {case_id, supplier_gstin, po_norm, item_norm, qty, case_created}
    gstr2b: Optional[dict] = None                             # {"records": [...], "periods": ["MMYYYY", ...]}


class _Findings:
    def __init__(self, cfg: Config = DEFAULT_CONFIG) -> None:
        self.items: list[Finding] = []
        self.cfg = cfg

    def add(self, code: str, title: str, severity: Severity, explanation: str, docs=(), blocks=False,
            risk: Optional[Decimal] = None, missing=(), action: str = "") -> Finding:
        f = Finding(
            id=f"F{len(self.items) + 1}", code=code, title=title, severity=severity,
            explanation=explanation, doc_ids=[d.id for d in docs],
            blocks_payment=self.cfg.blocks(code, blocks),
            amount_at_risk=money(risk) if risk is not None else None,
            missing_evidence=list(missing), recommended_action=action,
        )
        self.items.append(f)
        return f


def _label(doc: ExtractedDoc) -> str:
    kind = doc.kind.value.replace("_", " ")
    return f"{kind} {doc.number}" if doc.number else f"{kind} ({doc.filename})"


# ------------------------------------------------------------- line matching
def match_lines(lines: list[LineItem], target: LineItem) -> list[LineItem]:
    """Match by normalised description (and HSN when both sides carry one). Deliberately strict:
    a near-miss description is reported as a finding rather than silently matched."""
    nd = norm_text(target.description)
    exact = [
        l for l in lines
        if norm_text(l.description) == nd and (not target.hsn or not l.hsn or l.hsn == target.hsn)
    ]
    return exact


def effective_po(po: ExtractedDoc, amendments: list[ExtractedDoc]) -> list[LineItem]:
    """PO lines overridden by linked amendments (later amendment wins; matching lines are replaced)."""
    lines = [l.model_copy(deep=True) for l in po.items]
    order = sorted(enumerate(amendments), key=lambda p: (p[1].doc_date or date.min, p[0]))
    for _, am in order:
        for new in am.items:
            matches = match_lines(lines, new)
            if matches:
                pos = lines.index(matches[0])
                lines = [l for l in lines if not any(l is m for m in matches)]
                lines.insert(min(pos, len(lines)), new.model_copy(deep=True))
            else:
                lines.append(new.model_copy(deep=True))
    return lines


# -------------------------------------------------------------- per-doc rules
def _required_missing(doc: ExtractedDoc) -> list[str]:
    miss = []
    if not doc.number:
        miss.append("document number")
    if doc.kind == DocKind.credit_note:
        if not doc.invoice_reference:
            miss.append("invoice reference")
        if doc.total is None:
            miss.append("credit note total")
        if not doc.doc_date:
            miss.append("credit note date")
        return miss
    if not doc.items:
        miss.append("line items")
    if doc.kind == DocKind.invoice:
        if not doc.doc_date:
            miss.append("invoice date")
        if not doc.supplier_gstin:
            miss.append("supplier GSTIN")
        if doc.total is None:
            miss.append("invoice total")
        if any(i.tax_rate is None for i in doc.items):
            miss.append("tax rate on every line (write 0 for exempt items)")
    if doc.kind == DocKind.po_amendment and not doc.po_reference:
        miss.append("PO reference")
    return miss


def _state(gstin: Optional[str]) -> Optional[str]:
    return gstin[:2] if gstin and len(gstin) >= 2 and gstin[:2].isdigit() else None


def _lines_base(inv: ExtractedDoc) -> Decimal:
    return sum(((it.amount if it.amount is not None else it.qty * it.rate) for it in inv.items), ZERO)


def _adjusted_taxable(inv: ExtractedDoc) -> Decimal:
    """Taxable value after discount and extra charges.

    Basis: value of supply = price + incidental charges (packing, freight billed by the supplier) -
    discount recorded on the invoice (CGST Act 2017, s.15). VERIFY against the current Act/CBIC
    circulars before relying on this for a specific transaction; ProofLedger only checks that the
    invoice is internally consistent with this rule.
    """
    return _lines_base(inv) - (inv.discount or ZERO) + (inv.charges_total or ZERO)


def _tax_checks(inv: ExtractedDoc, cfg: Config = DEFAULT_CONFIG) -> tuple[list[str], list[str]]:
    """Return (arithmetic_problems, tax_type_problems) for an invoice."""
    arith: list[str] = []
    ttype: list[str] = []
    if not inv.items:
        return arith, ttype
    lines_base = ZERO
    lines_tax = ZERO
    tax_known = True
    for i, it in enumerate(inv.items, 1):
        calc = it.qty * it.rate
        if it.amount is not None and abs(calc - it.amount) > cfg.tol_money:
            arith.append(f"line {i}: qty x rate = {money(calc)} but amount is {money(it.amount)}")
        base = it.amount if it.amount is not None else calc
        lines_base += base
        if it.tax_rate is None:
            tax_known = False
        else:
            lines_tax += base * it.tax_rate / HUNDRED
    discount, charges = inv.discount or ZERO, inv.charges_total or ZERO
    adjusted = lines_base - discount + charges
    if discount > lines_base:
        arith.append(f"discount {money(discount)} is larger than the sum of the lines {money(lines_base)}")
    if inv.taxable_value is not None and abs(adjusted - inv.taxable_value) > cfg.tol_money:
        if discount or charges:
            arith.append(f"lines {money(lines_base)} - discount {money(discount)} + charges {money(charges)} = "
                         f"{money(adjusted)} but taxable value is {money(inv.taxable_value)}")
        else:
            arith.append(f"sum of lines is {money(lines_base)} but taxable value is {money(inv.taxable_value)}")
    base_total = inv.taxable_value if inv.taxable_value is not None else adjusted
    expected_tax = lines_tax
    if (discount or charges) and lines_base > 0:
        expected_tax = lines_tax * adjusted / lines_base   # tax follows the adjusted value pro rata
    cgst, sgst, igst = inv.cgst or ZERO, inv.sgst or ZERO, inv.igst or ZERO
    actual_tax = cgst + sgst + igst
    if tax_known and abs(expected_tax - actual_tax) > cfg.tol_tax:
        arith.append(f"line tax rates imply tax of {money(expected_tax)} but invoice charges {money(actual_tax)}")
    ro = inv.round_off or ZERO
    if abs(ro) > cfg.max_round_off:
        arith.append(f"round-off {money(ro)} is larger than the allowed {money(cfg.max_round_off)}")
    if inv.total is not None and abs(base_total + actual_tax + ro - inv.total) > cfg.tol_tax:
        arith.append(f"taxable {money(base_total)} + tax {money(actual_tax)}"
                     + (f" + round-off {money(ro)}" if ro else "")
                     + f" = {money(base_total + actual_tax + ro)} but total is {money(inv.total)}")
    sup_state = _state(inv.supplier_gstin)
    pos = inv.place_of_supply_code or _state(inv.buyer_gstin)
    if inv.supply_type in ("SEZ", "EXPORT"):
        # SEZ supplies and exports are inter-state/zero-rated: IGST (or nil tax under LUT), never CGST/SGST.
        # VERIFY against IGST Act s.16 and current CBIC notifications.
        if cgst > 0 or sgst > 0:
            ttype.append(f"{inv.supply_type} supply must carry IGST (or no tax under a bond/LUT), "
                         "but CGST/SGST is charged")
    elif sup_state and pos and (actual_tax > 0 or expected_tax > 0):
        if sup_state == pos:
            if igst > 0:
                ttype.append(f"supplier state {sup_state} = place of supply {pos} (intra-state) "
                             "but IGST is charged; CGST+SGST expected")
            if abs(cgst - sgst) > Decimal("0.01"):
                ttype.append(f"CGST ({money(cgst)}) and SGST ({money(sgst)}) should be equal")
        else:
            if cgst > 0 or sgst > 0:
                ttype.append(f"supplier state {sup_state} differs from place of supply {pos} (inter-state) "
                             "but CGST/SGST is charged; IGST expected")
    return arith, ttype


def _doc_checks(doc: ExtractedDoc, ctx: Context, fs: _Findings) -> dict:
    cfg = ctx.config
    out = {"arith_ok": True}
    if doc.parse_issues:
        fs.add("UNPARSEABLE_VALUE", f"Unreadable values in {_label(doc)}", Severity.critical,
               "; ".join(doc.parse_issues), [doc], True,
               action="Fix the document or re-upload a clearer copy.")
    if doc.ungrounded:
        fs.add("UNGROUNDED_VALUE", f"Values not found in the text of {_label(doc)}", Severity.critical,
               "These extracted fields do not literally appear in the document, so they are treated as "
               f"unverified: {', '.join(doc.ungrounded)}.", [doc], True,
               action="Check the extraction against the original document.")
    if doc.low_confidence:
        fs.add("LOW_OCR_CONFIDENCE", f"Low OCR confidence in {_label(doc)}", Severity.critical,
               "These values were read from an image with low confidence and are treated as unverified: "
               f"{', '.join(doc.low_confidence)}.", [doc], True,
               action="Check the values against the original image, or upload a clearer scan.")
    miss = _required_missing(doc)
    if miss:
        fs.add("MISSING_FIELD", f"Required data missing in {_label(doc)}", Severity.critical,
               "Missing: " + ", ".join(miss) + ".", [doc], True, missing=miss,
               action="Obtain a complete document.")
    for fld, who in (("supplier_gstin", "Supplier"), ("buyer_gstin", "Buyer")):
        val = getattr(doc, fld)
        if val:
            r = validate_gstin(val)
            if not r.ok:
                fs.add("GSTIN_INVALID", f"{who} GSTIN invalid in {_label(doc)}", Severity.critical,
                       f"{val}: {r.reason}.", [doc], True,
                       action="Confirm the GSTIN with the supplier and the GST portal before paying.")
    if _INSTRUCTION_RE.search(doc.text or ""):
        fs.add("INSTRUCTIONS_FOUND", f"Instruction-like text inside {_label(doc)}", Severity.critical,
               "The document contains text that reads like an instruction or a payment-detail change "
               "notice. Document text is treated as data and never obeyed, but this pattern is a known "
               "fraud / prompt-injection signal.", [doc], True,
               action="Inspect the document manually; verify any change request through a known contact.")
    if doc.kind == DocKind.credit_note:
        if doc.taxable_value is not None and doc.total is not None:
            tax = (doc.cgst or ZERO) + (doc.sgst or ZERO) + (doc.igst or ZERO)
            if abs(doc.taxable_value + tax - doc.total) > cfg.tol_tax:
                out["arith_ok"] = False
                fs.add("TAX_MATH", f"Arithmetic does not reconcile in {_label(doc)}", Severity.critical,
                       f"taxable {money(doc.taxable_value)} + tax {money(tax)} = "
                       f"{money(doc.taxable_value + tax)} but total is {money(doc.total)}.", [doc], True,
                       action="Ask the supplier for a corrected credit note.")
    if doc.kind == DocKind.invoice:
        arith, ttype = _tax_checks(doc, cfg)
        out["arith_ok"] = not arith
        if arith:
            fs.add("TAX_MATH", f"Arithmetic does not reconcile in {_label(doc)}", Severity.critical,
                   "; ".join(arith) + ".", [doc], True, action="Ask the supplier for a corrected invoice.")
        if ttype:
            fs.add("TAX_TYPE_MISMATCH", f"Wrong GST type on {_label(doc)}", Severity.critical,
                   "; ".join(ttype) + ".", [doc], True,
                   action="Ask for a corrected invoice; wrong tax type can block input tax credit.")
        if doc.doc_date and doc.doc_date > ctx.today:
            fs.add("FUTURE_DATED", f"{_label(doc).capitalize()} is dated in the future", Severity.warning,
                   f"Invoice date {doc.doc_date.isoformat()} is after today ({ctx.today.isoformat()}).", [doc])
        # HSN/SAC presence and length. Minimum digits depend on the supplier's turnover (Notification
        # 78/2020-CT: 4 digits up to Rs 5 crore, 6 digits above, for B2B). VERIFY the current rule and set
        # `min_hsn_digits` in the organisation config.
        if cfg.min_hsn_digits:
            absent = [str(i) for i, it in enumerate(doc.items, 1) if not it.hsn]
            short = [str(i) for i, it in enumerate(doc.items, 1)
                     if it.hsn and len(re.sub(r"\D", "", it.hsn)) < cfg.min_hsn_digits]
            if absent:
                fs.add("HSN_MISSING", f"HSN/SAC missing on {_label(doc)}", Severity.warning,
                       f"Line(s) {', '.join(absent)} carry no HSN/SAC code.", [doc],
                       action="Ask the supplier for a compliant invoice; ITC can be questioned.")
            if short:
                fs.add("HSN_SHORT", f"HSN/SAC shorter than {cfg.min_hsn_digits} digits on {_label(doc)}",
                       Severity.warning, f"Line(s) {', '.join(short)} have too few digits.", [doc])
        for i, it in enumerate(doc.items, 1):
            exp = cfg.hsn_rate(it.hsn)
            if exp is not None and it.tax_rate is not None and exp != it.tax_rate:
                fs.add("HSN_RATE_MISMATCH", f"Line {i}: GST rate differs from the configured HSN rate",
                       Severity.warning, f"HSN {it.hsn} is configured at {exp}% but the invoice charges "
                       f"{it.tax_rate}% (the rate table is user-supplied, version {cfg.version}).", [doc])
        if doc.reverse_charge:
            # Under reverse charge the recipient pays the tax; the supplier's invoice should not charge it.
            # VERIFY the notified goods/services and the exact invoice requirements (CGST Act s.9(3)/9(4)).
            tax = (doc.cgst or ZERO) + (doc.sgst or ZERO) + (doc.igst or ZERO)
            fs.add("REVERSE_CHARGE", f"Reverse charge declared on {_label(doc)}", Severity.warning,
                   "The recipient must pay the GST directly; confirm the supply is notified for reverse charge.",
                   [doc], action="Confirm RCM applicability with your tax team.")
            if tax > 0:
                fs.add("REVERSE_CHARGE_TAX_CHARGED", f"Tax charged on a reverse-charge invoice ({_label(doc)})",
                       Severity.critical, f"The invoice declares reverse charge but charges tax of {money(tax)}.",
                       [doc], True, action="Ask for a corrected invoice.")
        if not doc.buyer_gstin and doc.supply_type != "EXPORT":
            fs.add("BUYER_GSTIN_MISSING", f"No buyer GSTIN on {_label(doc)}", Severity.warning,
                   "The invoice is addressed to an unregistered buyer; input tax credit would not be available.", [doc],
                   action="Ask the supplier to quote your GSTIN.")
    return out


# --------------------------------------------------------------------- tiers
def _tier(n: int, reason: str) -> tuple[int, str, str]:
    return n, TIER_LABELS[n], reason


def _convert(qty: Decimal, rate: Optional[Decimal], from_unit: Optional[str], to_unit: Optional[str],
             cfg: Config):
    """Express (qty, rate) in `to_unit`. Returns (qty, rate, converted) or None when the units differ and
    no conversion is configured (a mismatch is a finding, never a guess)."""
    a, b = cfg.normalize_unit(from_unit), cfg.normalize_unit(to_unit)
    if not a or not b or a == b:
        return qty, rate, False
    f = cfg.uom_conversions.get(f"{a}>{b}")
    if f is not None:
        return qty * f, (rate / f if rate is not None else None), True
    g = cfg.uom_conversions.get(f"{b}>{a}")
    if g is not None:
        return qty / g, (rate * g if rate is not None else None), True
    return None


def _prior_billed(ctx: Context, inv: ExtractedDoc, po: ExtractedDoc, line: LineItem) -> Decimal:
    """Quantity of this PO line already billed on EARLIER cases (ordered by creation time)."""
    me = (ctx.case_created, ctx.case_id)
    total = ZERO
    for b in ctx.prior_billing:
        if (b["case_id"] == ctx.case_id or b["supplier_gstin"] != inv.supplier_gstin
                or b["po_norm"] != norm_id(po.number) or b["item_norm"] != norm_text(line.description)):
            continue
        if (b["case_created"], b["case_id"]) >= me:
            continue
        total += Decimal(b["qty"])
    return total


def analyze(docs: list[ExtractedDoc], ctx: Optional[Context] = None) -> Analysis:
    ctx = ctx or Context()
    cfg = ctx.config
    fs = _Findings(cfg)
    by = {k: [d for d in docs if d.kind == k] for k in DocKind}
    invoices, pos_docs, grns, amends, cnotes = (
        by[DocKind.invoice], by[DocKind.purchase_order], by[DocKind.delivery_note], by[DocKind.po_amendment],
        by[DocKind.credit_note],
    )

    doc_out = {d.id: _doc_checks(d, ctx, fs) for d in docs}
    inv = invoices[0] if invoices else None
    po = pos_docs[0] if pos_docs else None

    # claim-tier inputs filled by cross-document checks
    qty_support: dict[tuple[str, int], bool] = {}
    rate_support: dict[tuple[str, int], bool] = {}
    po_ref_ok = False
    bank_ok = False
    supported: Optional[Decimal] = None
    billing: list[dict] = []
    itc_result: Optional[dict] = None
    cn_applied = ZERO

    multiple = len(invoices) > 1 or len(pos_docs) > 1
    if multiple:
        fs.add("UNSUPPORTED_MULTIPLE", "More than one invoice or purchase order in a case", Severity.critical,
               "A case verifies one invoice against one purchase order (with any number of delivery notes, "
               "amendments and credit notes). Several invoices against the same PO are supported by creating "
               "one case per invoice: billed quantities are tracked cumulatively across cases.",
               invoices[1:] + pos_docs[1:], True, action="Create one case per invoice / PO.")

    if inv and not multiple:
        # ---- vendor master block-list
        vrec = ctx.suppliers.get(inv.supplier_gstin or "")
        if vrec and vrec.get("status") == "blocked":
            fs.add("VENDOR_BLOCKED", "Supplier is blocked in the vendor master", Severity.critical,
                   "This supplier has been blocked; nothing is payable until it is unblocked by an administrator.",
                   [inv], True, action="Unblock the vendor (with a reason) or reject the case.")

        # ---- missing evidence
        if not po:
            fs.add("MISSING_EVIDENCE", "Purchase order not provided", Severity.critical,
                   "Without a purchase order the invoice cannot be matched to what was ordered.", [inv], True,
                   missing=["purchase order"], action="Upload the PO for this invoice.")
        if not grns:
            fs.add("MISSING_EVIDENCE", "Delivery note / GRN not provided", Severity.critical,
                   "Without proof of receipt the invoice cannot be matched to what was delivered.", [inv], True,
                   missing=["delivery note or goods receipt"], action="Upload the delivery note / GRN.")

        # ---- entity consistency
        for other in [d for d in (po, *grns, *amends) if d]:
            if inv.supplier_gstin and other.supplier_gstin and inv.supplier_gstin != other.supplier_gstin:
                fs.add("SUPPLIER_MISMATCH", f"Supplier GSTIN differs: invoice vs {_label(other)}", Severity.critical,
                       f"Invoice supplier {inv.supplier_gstin} but {_label(other)} shows {other.supplier_gstin}.",
                       [inv, other], True, action="Confirm which legal entity actually supplied the goods.")
        if po and inv.buyer_gstin and po.buyer_gstin and inv.buyer_gstin != po.buyer_gstin:
            fs.add("BUYER_MISMATCH", "Invoice is billed to a different GSTIN than the PO", Severity.critical,
                   f"Invoice buyer {inv.buyer_gstin} vs PO buyer {po.buyer_gstin}; input tax credit can be "
                   "denied if billed to the wrong entity.", [inv, po], True,
                   action="Ask the supplier to reissue the invoice to the correct GSTIN.")

        # ---- PO reference
        if po:
            if inv.po_reference and norm_id(inv.po_reference) != norm_id(po.number):
                fs.add("PO_REF_MISMATCH", "Invoice cites a different PO", Severity.critical,
                       f"Invoice cites {inv.po_reference} but the PO provided is {po.number}.", [inv, po], True,
                       action="Upload the PO the invoice actually refers to.")
            elif inv.po_reference:
                po_ref_ok = True
            else:
                fs.add("PO_REF_MISSING", "Invoice does not cite a PO number", Severity.warning,
                       "The invoice was matched to the PO provided, but it carries no PO reference.", [inv, po])
            for g in grns:
                if g.po_reference and norm_id(g.po_reference) != norm_id(po.number):
                    fs.add("PO_REF_MISMATCH", f"{_label(g).capitalize()} cites a different PO", Severity.critical,
                           f"{_label(g).capitalize()} cites {g.po_reference}, not {po.number}.", [g, po], True,
                           action="Check that this delivery note belongs to this order.")
            if inv.doc_date and po.doc_date and inv.doc_date < po.doc_date:
                fs.add("INVOICE_BEFORE_PO", "Invoice is dated before the purchase order", Severity.warning,
                       f"Invoice {inv.doc_date.isoformat()} precedes PO {po.doc_date.isoformat()}; "
                       "check for back-dating.", [inv, po])

        # ---- duplicates
        if inv.supplier_gstin and inv.number:
            for prior in ctx.prior_invoices:
                if prior.get("case_id") == ctx.case_id or prior.get("supplier_gstin") != inv.supplier_gstin:
                    continue
                same_no = norm_id(prior.get("number")) == norm_id(inv.number)
                try:
                    same_total = (inv.total is not None and prior.get("total") is not None
                                  and Decimal(str(prior.get("total"))) == inv.total)
                except Exception:
                    same_total = False
                same_amt = (same_total
                            and prior.get("doc_date") == (inv.doc_date.isoformat() if inv.doc_date else None))
                if same_no or same_amt:
                    how = "same invoice number" if same_no else "same amount and date under a different number"
                    fs.add("DUPLICATE_INVOICE", "Possible duplicate invoice", Severity.critical,
                           f"This supplier already has invoice {prior.get('number')} in case "
                           f"{str(prior.get('case_id'))[:8]} ({how}).", [inv], True,
                           action="Confirm it has not already been paid.")
                    break

        # ---- bank details
        rec = ctx.suppliers.get(inv.supplier_gstin or "")
        if inv.bank_hash and rec and rec.get("bank_hash"):
            if rec.get("bank_hash") != inv.bank_hash:
                fs.add("BANK_DETAILS_CHANGED", "Supplier bank details differ from the approved record",
                       Severity.critical,
                       f"Invoice shows account {inv.bank_account_masked} (IFSC {inv.bank_ifsc or 'n/a'}); the "
                       f"approved record ends in {rec.get('bank_last4')}. Bank-detail changes are the most "
                       "common invoice-fraud pattern.", [inv], True,
                       action="Verify by calling a number you already hold (not one on the invoice), then "
                              "confirm the new details in ProofLedger.")
            else:
                bank_ok = True
        elif inv.bank_hash and not rec:
            fs.add("FIRST_INVOICE", "First invoice from this supplier", Severity.info,
                   "No approved bank record exists to compare against. Approving this case will create it.", [inv])

        # ---- line-level 3-way match
        if po and grns:
            amend_ok = []
            for a in amends:
                if a.po_reference and norm_id(a.po_reference) == norm_id(po.number):
                    amend_ok.append(a)
                else:
                    fs.add("AMENDMENT_UNLINKED", f"{_label(a).capitalize()} does not reference this PO",
                           Severity.warning, f"It cites {a.po_reference or 'no PO'}, not {po.number}; it was "
                           "NOT applied.", [a, po])
            eff = effective_po(po, amend_ok)
            supported = ZERO
            gross_invoiced = ZERO
            used_in_this_invoice: dict[str, Decimal] = {}   # same item on several invoice lines shares one PO/GRN pool
            for idx, line in enumerate(inv.items, 1):
                t = (line.tax_rate or ZERO) / HUNDRED
                gross = lambda q, r: q * r * (1 + t)  # noqa: E731
                gross_invoiced += gross(line.qty, line.rate)
                pl = match_lines(eff, line)
                key = (inv.id, idx)
                if not pl:
                    fs.add("LINE_NOT_ON_PO", f"Invoice line {idx} is not on the PO", Severity.critical,
                           f"'{line.description}' (qty {line.qty}) does not appear on the purchase order"
                           + (" or its amendments." if amend_ok else "."), [inv, po],
                           risk=gross(line.qty, line.rate),
                           action="Not payable without a PO line or an approved amendment.")
                    qty_support[key] = rate_support[key] = False
                    continue
                po_unit = pl[0].unit
                po_qty, po_bad = ZERO, False
                for m in pl:
                    c = _convert(m.qty, m.rate, m.unit, po_unit, cfg)
                    if c is None:
                        po_bad = True
                    else:
                        po_qty += c[0]
                conv = _convert(line.qty, line.rate, line.unit, po_unit, cfg)
                recv, grn_bad = ZERO, False
                for g in grns:
                    for m in match_lines(g.items, line):
                        c = _convert(m.qty, m.rate, m.unit, po_unit, cfg)
                        if c is None:
                            grn_bad = True
                        else:
                            recv += c[0]
                if conv is None or po_bad or grn_bad:
                    fs.add("UOM_MISMATCH", f"Line {idx}: units of measure cannot be compared", Severity.critical,
                           f"'{line.description}': invoice unit '{line.unit}', PO unit '{po_unit}'"
                           + (", delivery note unit differs" if grn_bad else "")
                           + ". No conversion is configured, so quantities are not compared.", [inv, po], True,
                           risk=gross(line.qty, line.rate),
                           action="Add the conversion to the organisation config or ask the supplier to restate.")
                    qty_support[key] = rate_support[key] = False
                    continue
                lq, lr, converted = conv
                if converted:
                    fs.add("UOM_CONVERTED", f"Line {idx}: units converted using the configured table", Severity.info,
                           f"{line.qty} {line.unit} at {money(line.rate)} treated as {lq} {po_unit} at "
                           f"{money(lr)} (config {cfg.config_id}).", [inv, po])
                prior_qty = _prior_billed(ctx, inv, po, line)
                _nd = norm_text(line.description)
                _used = used_in_this_invoice.get(_nd, ZERO)
                used_in_this_invoice[_nd] = _used + lq
                avail_po, avail_recv = po_qty - prior_qty - _used, recv - prior_qty - _used
                prior_note = f" ({prior_qty} already billed on earlier invoices)" if prior_qty else ""
                billing.append({"po_norm": norm_id(po.number), "item_norm": norm_text(line.description),
                                "qty": str(lq)})
                po_rate = pl[0].rate
                if lq > avail_po:
                    fs.add("QTY_OVER_PO", f"Line {idx}: invoiced quantity exceeds PO", Severity.critical,
                           f"Invoice {lq} vs PO {po_qty}{prior_note} for '{line.description}' "
                           f"(+{lq - avail_po}).", [inv, po],
                           risk=gross(lq - avail_po, lr),
                           missing=["approved PO amendment for the extra quantity"],
                           action="Ask for a PO amendment, or pay only the ordered quantity.")
                if lq > avail_recv:
                    fs.add("QTY_OVER_GRN", f"Line {idx}: invoiced quantity exceeds delivered", Severity.critical,
                           f"Invoice {lq} vs delivered {recv}{prior_note} for '{line.description}' "
                           f"(+{lq - avail_recv}).", [inv, *grns],
                           risk=gross(lq - avail_recv, lr),
                           missing=["delivery note covering the remaining quantity"],
                           action="Pay only what was received, or upload the missing delivery note.")
                if abs(lr - po_rate) > cfg.tol_rate:
                    over = lr > po_rate
                    fs.add("RATE_MISMATCH", f"Line {idx}: rate differs from PO", Severity.critical if over else Severity.warning,
                           f"Invoice rate {money(lr)} vs PO rate {money(po_rate)} for "
                           f"'{line.description}'. Payment is calculated at the lower rate.", [inv, po],
                           risk=gross(max(lq, ZERO), lr - po_rate) if over else None,
                           action="Ask for a credit note or a corrected invoice." if over else "")
                if line.tax_rate is not None and pl[0].tax_rate is not None and line.tax_rate != pl[0].tax_rate:
                    fs.add("TAX_RATE_DIFFERS", f"Line {idx}: GST rate differs from PO", Severity.warning,
                           f"Invoice {line.tax_rate}% vs PO {pl[0].tax_rate}% for '{line.description}'.", [inv, po])
                allowed = max(min(lq, avail_po, avail_recv), ZERO)
                supported += gross(allowed, min(lr, po_rate))
                qty_support[key] = lq <= avail_po and lq <= avail_recv
                rate_support[key] = abs(lr - po_rate) <= cfg.tol_rate

            # discount / extra charges / round-off follow the supported share of the invoice
            lines_base = _lines_base(inv)
            if (inv.discount or inv.charges_total) and lines_base > 0:
                supported = supported * _adjusted_taxable(inv) / lines_base
            if inv.round_off and supported_full(supported, gross_invoiced, inv, cfg):
                supported += inv.round_off
            supported = money(max(supported, ZERO))

        # ---- credit notes linked to this invoice
        for cn in cnotes:
            same_supplier = not (cn.supplier_gstin and inv.supplier_gstin) or cn.supplier_gstin == inv.supplier_gstin
            if cn.invoice_reference and inv.number and norm_id(cn.invoice_reference) == norm_id(inv.number) and same_supplier:
                if cn.total is not None and inv.total is not None and cn.total > inv.total:
                    fs.add("CREDIT_NOTE_EXCEEDS", f"{_label(cn).capitalize()} is larger than the invoice",
                           Severity.critical, f"Credit note {money(cn.total)} vs invoice {money(inv.total)}.",
                           [cn, inv], True, action="Check the credit note with the supplier.")
                elif cn.total is not None:
                    cn_applied += cn.total
            else:
                fs.add("CREDIT_NOTE_UNLINKED", f"{_label(cn).capitalize()} does not reference this invoice",
                       Severity.warning, f"It cites {cn.invoice_reference or 'no invoice'}, not {inv.number}; "
                       "it was NOT applied.", [cn, inv])
        if cn_applied > 0:
            fs.add("CREDIT_NOTE_APPLIED", "Credit note(s) deducted from the payable amount", Severity.info,
                   f"{money(cn_applied)} deducted.", [inv, *cnotes])

        # ---- GSTR-2B (ITC risk)
        if ctx.gstr2b and ctx.gstr2b.get("periods"):
            itc_result = reconcile_invoice(inv, ctx.gstr2b.get("records", []), ctx.gstr2b["periods"], cfg)
            if itc_result:
                risk = Decimal(itc_result["tax_amount"])
                st = itc_result["status"]
                if st == "NOT_IN_2B":
                    fs.add("ITC_NOT_IN_2B", "Invoice not found in GSTR-2B", Severity.warning,
                           "; ".join(itc_result["details"]) + ". Input tax credit is at risk until it appears.",
                           [inv], risk=risk, action="Ask the supplier to file / correct their GSTR-1.")
                elif st == "MISMATCH":
                    fs.add("ITC_AMOUNT_MISMATCH", "Invoice differs from GSTR-2B", Severity.warning,
                           "; ".join(itc_result["details"]) + ".", [inv], risk=risk,
                           action="Reconcile with the supplier before claiming ITC.")
                elif st == "NOT_YET_DUE":
                    fs.add("ITC_NOT_YET_DUE", "Invoice is newer than the loaded GSTR-2B", Severity.info,
                           "; ".join(itc_result["details"]) + ".", [inv])
                if st in ("PRESENT", "MISMATCH") and not itc_result["itc_available_flag"]:
                    fs.add("ITC_NOT_AVAILABLE", "GSTR-2B marks ITC as not available", Severity.warning,
                           "; ".join(itc_result["details"]) + ".", [inv], risk=risk)

    # ------------------------------------------------------------------ gate
    blockers = [f for f in fs.items if f.blocks_payment]
    total = inv.total if inv else None
    if not inv:
        gate = Gate(decision=GateDecision.INCOMPLETE,
                    summary="No invoice in this case yet. Upload the invoice to run the match.")
    else:
        total_eff = (total - cn_applied) if total is not None else None
        supported_net = max(supported - cn_applied, ZERO) if supported is not None else None
        withheld = max(total_eff - supported_net, ZERO) if (total_eff is not None and supported_net is not None) else None
        withheld = money(withheld) if withheld is not None else None
        cn_field = money(cn_applied) if cn_applied > 0 else None
        if blockers:
            codes = sorted({f.code for f in blockers})
            gate = Gate(decision=GateDecision.HOLD, invoice_total=total, supported_amount=supported_net,
                        credit_notes_applied=cn_field,
                        blocking_finding_ids=[f.id for f in blockers],
                        summary=f"Hold: {len(blockers)} blocking issue(s) ({', '.join(codes)}). "
                                "Nothing is payable until they are resolved or a human overrides with a reason.")
        elif total_eff is not None and supported_net is not None and supported_net + cfg.tol_tax >= total_eff:
            gate = Gate(decision=GateDecision.PAY, invoice_total=total, supported_amount=supported_net,
                        credit_notes_applied=cn_field,
                        payable_amount=money(total_eff), withheld_amount=money(ZERO),
                        summary="Pay in full: invoice, PO and delivery evidence agree."
                                + (f" Credit notes of {money(cn_applied)} deducted." if cn_field else ""))
        elif supported_net is not None:
            gate = Gate(decision=GateDecision.PAY_PARTIAL, invoice_total=total, supported_amount=supported_net,
                        credit_notes_applied=cn_field,
                        payable_amount=supported_net, withheld_amount=withheld,
                        summary=f"Pay only the evidence-supported amount; withhold {withheld} until the "
                                "remaining quantity/rate issues are resolved.")
        else:  # defensive: should be unreachable (missing evidence always blocks)
            gate = Gate(decision=GateDecision.HOLD, invoice_total=total,
                        summary="Hold: the match could not be computed.")

    # ---------------------------------------------------------------- claims
    claims: list[Claim] = []

    def add_claim(doc: ExtractedDoc, fld: str, label: str, value, tier: tuple, ground_key: Optional[str]) -> None:
        if value is None or value == "":
            return
        n, tl, reason = tier
        if ground_key and ground_key in doc.ungrounded:
            n, tl, reason = _tier(0, "value not found in the document text")
        elif ground_key and ground_key in doc.low_confidence:
            n, tl, reason = _tier(0, "read from an image with low OCR confidence")
        claims.append(Claim(id=f"{doc.id[:8]}:{fld}", doc_id=doc.id, doc_name=doc.filename,
                            doc_kind=doc.kind.value, field=fld, label=label, value=str(value),
                            tier=n, tier_label=tl, reason=reason))

    t1 = _tier(1, "extracted and found in the document text")
    for d in docs:
        add_claim(d, "number", "Document number", d.number, t1, "number")
        add_claim(d, "doc_date", "Date", d.doc_date.isoformat() if d.doc_date else None, t1, "date")
        for fld, lab in (("supplier_gstin", "Supplier GSTIN"), ("buyer_gstin", "Buyer GSTIN")):
            v = getattr(d, fld)
            if v:
                r = validate_gstin(v)
                tr = _tier(3, "format and checksum valid (not a registry lookup)") if r.ok \
                    else _tier(0, f"failed validation: {r.reason}")
                add_claim(d, fld, lab, v, tr, fld)
        if d.po_reference:
            tr = _tier(2, "matches the PO document provided") if (d.kind == DocKind.invoice and po_ref_ok) else t1
            add_claim(d, "po_reference", "PO reference", d.po_reference, tr, "po_reference")
        if d.kind == DocKind.credit_note:
            add_claim(d, "total", "Credit note total", d.total, t1, "total")
            add_claim(d, "invoice_reference", "Invoice reference", d.invoice_reference, t1, "invoice_reference")
        if d.kind == DocKind.invoice:
            arith_ok = doc_out[d.id]["arith_ok"]
            add_claim(d, "total", "Invoice total", d.total,
                      _tier(3, "taxable value + tax = total (arithmetic reconciles)") if arith_ok
                      else _tier(1, "arithmetic does not reconcile"), "total")
            if d.bank_account_masked:
                add_claim(d, "bank", "Bank account", f"{d.bank_account_masked} {d.bank_ifsc or ''}".strip(),
                          _tier(2, "matches the bank record a human approved earlier") if bank_ok else t1,
                          "bank_account")
        for i, it in enumerate(d.items, 1):
            sk = f"items[{it.src_index}]" if it.src_index else None
            key = (d.id, i)
            if d.kind == DocKind.invoice and key in qty_support:
                q_tier = _tier(2, "within PO and delivered quantity (independent documents)") if qty_support[key] \
                    else _tier(1, "exceeds PO or delivered quantity")
                r_tier = _tier(2, "equals the PO rate") if rate_support[key] else _tier(1, "differs from the PO rate")
            else:
                q_tier = r_tier = t1
            add_claim(d, f"line{i}.qty", f"Line {i} qty: {it.description}", it.qty, q_tier, f"{sk}.qty" if sk else None)
            add_claim(d, f"line{i}.rate", f"Line {i} rate: {it.description}", money(it.rate), r_tier,
                      f"{sk}.rate" if sk else None)

    inv_key = None
    if inv and inv.supplier_gstin and inv.number and not multiple:
        inv_key = {"supplier_gstin": inv.supplier_gstin, "number": inv.number,
                   "total": str(inv.total) if inv.total is not None else None,
                   "doc_date": inv.doc_date.isoformat() if inv.doc_date else None}
    return Analysis(claims=claims, findings=fs.items, gate=gate, invoice_key=inv_key, billing=billing,
                    itc=itc_result)


def supported_full(supported: Decimal, gross_invoiced: Decimal, inv: ExtractedDoc, cfg: Config) -> bool:
    """True when every invoiced line is fully supported (so a round-off line may be paid too)."""
    lines_base = _lines_base(inv)
    factor = _adjusted_taxable(inv) / lines_base if (lines_base > 0 and (inv.discount or inv.charges_total)) else ONE
    return supported + cfg.tol_tax >= gross_invoiced * factor
