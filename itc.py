"""GSTR-2B import and ITC-risk reconciliation (Phase 3.1). Pure functions, no I/O.

Layout notes. The JSON handled here is the GSTR-2B JSON download from the GST portal:
`data.docdata.b2b[]` -> one entry per supplier (`ctin`, `trdnm`, `supfildt`, `inv[]`), each invoice with
`inum`, `dt` (dd-mm-yyyy), `val`, `pos`, `rev`, `itcavl` (Y/N), `rsn`, and `txval`, `igst`, `cgst`, `sgst`, `cess`.
The key names were checked against a published GSTR-2B API sample (Sandbox.co.in GSTR-2B document
reference) - NOT against a file downloaded from a live portal account. Test with one of your own
files before relying on it. Credit/debit notes (`cdnr`) and imports (`impg`) are counted and ignored.
Excel exports are not supported; use the JSON download or the CSV layout in `parse_gstr2b_csv`.
"""
from __future__ import annotations

import csv
import io
import json
from calendar import monthrange
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Optional

from .config import Config
from .models import ExtractedDoc
from .parsing import money, norm_id

ZERO = Decimal("0")


class ItcError(ValueError):
    pass


def _d(v) -> Decimal:
    if v is None or v == "":
        return ZERO
    try:
        d = Decimal(str(v).replace(",", ""))
    except InvalidOperation:
        raise ItcError(f"'{v}' is not a number")
    if not d.is_finite():
        raise ItcError(f"'{v}' is not a finite number")
    return d


def _date(v) -> Optional[str]:
    if not v:
        return None
    for fmt in ("%d-%m-%Y", "%d/%m/%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(str(v).strip(), fmt).date().isoformat()
        except ValueError:
            continue
    raise ItcError(f"unrecognised date '{v}'")


def _find_key(obj, key: str, depth: int = 0):
    if depth > 6:
        return None
    if isinstance(obj, dict):
        if key in obj:
            return obj[key]
        for v in obj.values():
            r = _find_key(v, key, depth + 1)
            if r is not None:
                return r
    return None


def _record(ctin, name, inv: dict, period: Optional[str]) -> dict:
    items = inv.get("items") or []
    def amt(k):
        if k in inv:
            return _d(inv[k])
        return sum((_d(i.get(k)) for i in items), ZERO)
    gstin = str(ctin or "").strip().upper()
    inum = str(inv.get("inum") or "").strip()
    if not gstin or not inum:
        raise ItcError("an invoice entry has no supplier GSTIN (ctin) or invoice number (inum)")
    return {
        "ctin": gstin, "trdnm": name, "inum": inum, "inum_norm": norm_id(inum), "dt": _date(inv.get("dt")),
        "val": str(_d(inv.get("val"))), "txval": str(amt("txval")), "igst": str(amt("igst")),
        "cgst": str(amt("cgst")), "sgst": str(amt("sgst")), "cess": str(amt("cess")),
        "itcavl": str(inv.get("itcavl") or "Y").upper(), "rsn": inv.get("rsn") or "", "period": period,
    }


def parse_gstr2b_json(data, period: Optional[str] = None) -> dict:
    """Return {"gstin", "period", "records": [...], "ignored": {...}}."""
    try:
        obj = json.loads(data) if isinstance(data, (bytes, str)) else data
    except (ValueError, UnicodeDecodeError):
        raise ItcError("file is not valid JSON")
    doc = _find_key(obj, "docdata")
    if not isinstance(doc, dict):
        raise ItcError("no 'docdata' section found: this does not look like a GSTR-2B JSON download")
    rtnprd = period or _find_key(obj, "rtnprd")
    if not rtnprd or not (len(str(rtnprd)) == 6 and str(rtnprd).isdigit() and 1 <= int(str(rtnprd)[:2]) <= 12):
        raise ItcError("return period (rtnprd, MMYYYY) not found; pass it explicitly")
    records = []
    for sup in doc.get("b2b") or []:
        for inv in sup.get("inv") or []:
            records.append(_record(sup.get("ctin"), sup.get("trdnm"), inv, str(rtnprd)))
    ignored = {k: len(doc.get(k) or []) for k in ("cdnr", "impg", "isd", "b2ba", "cdnra") if doc.get(k)}
    return {"gstin": _find_key(obj, "gstin"), "period": str(rtnprd), "records": records, "ignored": ignored}


CSV_COLUMNS = ["gstin", "invoice_number", "invoice_date", "taxable_value", "igst", "cgst", "sgst", "cess",
               "itc_available", "period"]


def parse_gstr2b_csv(data: bytes | str, period: Optional[str] = None) -> dict:
    text = data.decode("utf-8-sig") if isinstance(data, bytes) else data
    rd = csv.DictReader(io.StringIO(text))
    missing = [c for c in ("gstin", "invoice_number", "invoice_date", "taxable_value") if c not in (rd.fieldnames or [])]
    if missing:
        raise ItcError(f"CSV is missing columns: {', '.join(missing)} (expected: {', '.join(CSV_COLUMNS)})")
    records, periods = [], set()
    for row in rd:
        p = (row.get("period") or period or "").strip()
        if not p:
            raise ItcError("every CSV row needs a period (MMYYYY) or pass one explicitly")
        periods.add(p)
        records.append(_record(row["gstin"], None, {
            "inum": row["invoice_number"], "dt": row["invoice_date"], "txval": row["taxable_value"],
            "igst": row.get("igst"), "cgst": row.get("cgst"), "sgst": row.get("sgst"), "cess": row.get("cess"),
            "itcavl": (row.get("itc_available") or "Y"), "val": 0}, p))
    return {"gstin": None, "period": sorted(periods)[-1] if periods else period, "records": records, "ignored": {}}


def period_end(period: str) -> date:
    m, y = int(period[:2]), int(period[2:])
    return date(y, m, monthrange(y, m)[1])


def invoice_period(d: Optional[date]) -> Optional[str]:
    return f"{d.month:02d}{d.year}" if d else None


def reconcile_invoice(inv: ExtractedDoc, records: list[dict], periods: list[str], cfg: Config) -> Optional[dict]:
    """Compare one invoice with the loaded GSTR-2B records.

    status: PRESENT | MISMATCH | NOT_IN_2B | NOT_YET_DUE.  `itc_available_flag` is False when the 2B says N.
    """
    if not (inv.supplier_gstin and inv.number and periods):
        return None
    cands = [r for r in records if r["ctin"] == inv.supplier_gstin and r["inum_norm"] == norm_id(inv.number)]
    tax = (inv.cgst or ZERO) + (inv.sgst or ZERO) + (inv.igst or ZERO)
    base = {"invoice_period": invoice_period(inv.doc_date), "tax_amount": str(money(tax)),
            "supplier_gstin": inv.supplier_gstin}
    if not cands:
        latest_end = max(period_end(p) for p in periods)
        if inv.doc_date and inv.doc_date > latest_end:
            return {**base, "status": "NOT_YET_DUE", "details": [
                f"invoice is dated after the latest loaded GSTR-2B period ({max(periods, key=lambda p: period_end(p))})"],
                "itc_available_flag": True}
        return {**base, "status": "NOT_IN_2B", "details": [
            "no GSTR-2B entry for this supplier GSTIN and invoice number (the supplier may not have filed yet)"],
            "itc_available_flag": True}
    r = cands[0]
    details = []
    if inv.doc_date and r["dt"] and r["dt"] != inv.doc_date.isoformat():
        details.append(f"date differs: invoice {inv.doc_date.isoformat()} vs 2B {r['dt']}")
    if inv.taxable_value is not None and abs(Decimal(r["txval"]) - inv.taxable_value) > cfg.tol_tax:
        details.append(f"taxable value differs: invoice {money(inv.taxable_value)} vs 2B {money(Decimal(r['txval']))}")
    for name, mine in (("igst", inv.igst), ("cgst", inv.cgst), ("sgst", inv.sgst)):
        if abs(Decimal(r[name]) - (mine or ZERO)) > cfg.tol_tax:
            details.append(f"{name.upper()} differs: invoice {money(mine or ZERO)} vs 2B {money(Decimal(r[name]))}")
    out = {**base, "status": "MISMATCH" if details else "PRESENT", "details": details,
           "itc_available_flag": r["itcavl"] != "N", "matched_period": r["period"]}
    if r["itcavl"] == "N":
        out["details"] = details + [f"GSTR-2B marks ITC as not available ({r['rsn'] or 'no reason given'})"]
    return out
