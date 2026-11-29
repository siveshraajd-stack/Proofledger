"""Application service: ingest -> extract -> analyze -> persist -> human decision.

Also hosts the vendor master, GSTR-2B import / ITC dashboard, human-approved verification calls, API
users (roles) and segregation of duties.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import uuid
from collections import defaultdict
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Callable, Optional

from .calls import (
    CallProvider, MockProvider, Translator, build_script, mask_phone, normalize_phone, script_hash,
)
from .config import DEFAULT_CONFIG, Config, load_config
from .engine import Context, analyze
from .extract import (
    ChatFn, IngestError, build_doc, classify, extract_fields, low_confidence_fields, read_file_ex,
    safe_filename, sha256_hex,
)
from .gstin import normalize_gstin, validate_gstin
from .itc import ItcError, parse_gstr2b_csv, parse_gstr2b_json
from .models import (
    CallRecord, Case, Decision, DocKind, ExtractedDoc, GateDecision, RawFields, Statement, utcnow,
)
from .store import Store

FileIn = tuple  # (filename: str, data: bytes, kind_hint: Optional[str])
MAX_DOCS_PER_CASE = 20
ROLES = ("clerk", "approver", "admin")


class NotFound(Exception):
    pass


class Conflict(Exception):
    pass


class Forbidden(Exception):
    pass


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class Service:
    def __init__(self, data_dir: str | Path, extractor_mode: Optional[str] = None,
                 chat_fn: Optional[ChatFn] = None, today_fn: Callable[[], date] = date.today,
                 config: Optional[Config] = None, call_provider: Optional[CallProvider] = None,
                 translator: Optional[Translator] = None, enforce_sod: Optional[bool] = None):
        self.store = Store(data_dir)
        self.mode = extractor_mode or os.environ.get("PROOFLEDGER_EXTRACTOR", "auto")
        self.chat_fn = chat_fn
        self.today_fn = today_fn
        self._bank_key = self.store.bank_key()
        cfg_path = os.environ.get("PROOFLEDGER_CONFIG")
        self.config = config or (load_config(cfg_path) if cfg_path else DEFAULT_CONFIG)
        self.call_provider = call_provider or MockProvider()
        self.translator = translator
        # Segregation of duties: whoever created a case may not approve it. Only meaningful with real
        # identities, so it is enforced when authentication is on (PROOFLEDGER_AUTH=1) or forced here.
        self.enforce_sod = enforce_sod if enforce_sod is not None else os.environ.get("PROOFLEDGER_AUTH") == "1"
        self._extract_cache = self.store.dir / "extract_cache"
        self._extract_cache.mkdir(exist_ok=True)

    # ------------------------------------------------------------ helpers
    def _extract_cached(self, sha: str, text: str, kind: DocKind):
        """Rules are cheap; only LLM results are cached (by file SHA-256, kind and mode)."""
        path = self._extract_cache / f"{sha}-{kind.value}-{self.mode}.json"
        if path.exists():
            try:
                d = json.loads(path.read_text())
                return RawFields.model_validate(d["raw"]), d["extractor"], d["notes"] + ["extraction served from cache"]
            except Exception:
                path.unlink(missing_ok=True)
        raw, extractor, notes = extract_fields(text, kind, self.mode, self.chat_fn)
        if extractor == "llm":
            path.write_text(json.dumps({"raw": raw.model_dump(mode="json"), "extractor": extractor, "notes": notes}))
            if os.environ.get("PROOFLEDGER_LLM_PROVIDER") == "openrouter":
                notes = notes + ["document text was sent to a hosted LLM provider"]
        return raw, extractor, notes

    def _ingest(self, files: list[FileIn], existing: list[ExtractedDoc]) -> list[ExtractedDoc]:
        if not files:
            raise IngestError("No files were provided.")
        if len(existing) + len(files) > MAX_DOCS_PER_CASE:
            raise IngestError(f"A case can hold at most {MAX_DOCS_PER_CASE} documents.")
        seen = {d.sha256 for d in existing}
        out: list[ExtractedDoc] = []
        for item in files:
            filename, data = item[0], item[1]
            hint = item[2] if len(item) > 2 else None
            name = safe_filename(filename)
            text, pages, ocr_words = read_file_ex(name, data)
            sha = sha256_hex(data)
            if sha in seen:
                raise IngestError(f"{name}: this exact file is already in the case.")
            seen.add(sha)
            if hint:
                try:
                    kind, src = DocKind(hint), "user"
                except ValueError:
                    raise IngestError(f"{name}: unknown document kind '{hint}'.")
            else:
                guessed = classify(text)
                src = "auto"
                if guessed is None:
                    raise IngestError(
                        f"{name}: could not tell what kind of document this is. Start the file with a title "
                        "such as PURCHASE ORDER, PURCHASE ORDER AMENDMENT, DELIVERY CHALLAN, TAX INVOICE or "
                        "CREDIT NOTE (or choose the type explicitly).")
                kind = guessed
            raw, extractor, notes = self._extract_cached(sha, text, kind)
            doc = build_doc(raw, text, filename=name, sha256=sha, kind=kind, kind_source=src,
                            extractor=extractor, pages=pages, bank_key=self._bank_key, notes=notes)
            if ocr_words:
                doc.notes.append(f"read by OCR ({len(ocr_words)} text segments)")
                doc.low_confidence = low_confidence_fields(raw, ocr_words, self.config.ocr_min_confidence)
            out.append(doc)
            up = self.store.dir / "uploads" / f"{sha}-{name}"
            if not up.exists():
                up.write_bytes(data)
        return out

    def _analyze(self, case: Case) -> tuple[Optional[dict], list]:
        ctx = Context(case_id=case.id, today=self.today_fn(), prior_invoices=self.store.prior_invoices(),
                      suppliers=self.store.suppliers(), config=self.config, case_created=case.created_at,
                      prior_billing=self.store.prior_billing(), gstr2b=self.store.gstr2b())
        a = analyze(case.documents, ctx)
        case.claims, case.findings, case.gate = a.claims, a.findings, a.gate
        case.config_id, case.itc = self.config.config_id, a.itc
        return a.invoice_key, a.billing

    @staticmethod
    def _docs_payload(docs: list[ExtractedDoc]) -> list[dict]:
        return [{"filename": d.filename, "sha256": d.sha256, "kind": d.kind.value, "extractor": d.extractor}
                for d in docs]

    def _require(self, case_id: str) -> Case:
        case = self.store.get_case(case_id)
        if not case:
            raise NotFound(f"case {case_id} not found")
        return case

    @staticmethod
    def _require_open(case: Case) -> None:
        if case.status != "open":
            raise Conflict(f"case is already {case.status}; decisions are final")

    def _state_payload(self, case: Case) -> dict:
        return {"gate": case.gate.decision.value, "config": self.config.config_id,
                "findings": sorted({f.code for f in case.findings})}

    # -------------------------------------------------------------- cases
    def create_case(self, name: str, files: list[FileIn], reviewer: str = "system") -> Case:
        name = (name or "").strip()[:120] or "Untitled case"
        docs = self._ingest(files, [])
        case = Case(id=uuid.uuid4().hex, name=name, documents=docs, created_by=(reviewer or "system")[:80])
        key, billing = self._analyze(case)
        with self.store.tx() as t:
            t.save_case(case, key, billing)
            t.audit(case.id, "case_created", {"name": name, "documents": self._docs_payload(docs),
                                              "created_by": case.created_by, **self._state_payload(case)})
        return case

    def add_documents(self, case_id: str, files: list[FileIn]) -> Case:
        case = self._require(case_id)
        self._require_open(case)
        docs = self._ingest(files, case.documents)
        case.documents.extend(docs)
        key, billing = self._analyze(case)
        with self.store.tx() as t:
            t.save_case(case, key, billing)
            t.audit(case.id, "documents_added", {"documents": self._docs_payload(docs), **self._state_payload(case)})
        return case

    def reanalyze(self, case_id: str) -> Case:
        case = self._require(case_id)
        self._require_open(case)
        key, billing = self._analyze(case)
        with self.store.tx() as t:
            t.save_case(case, key, billing)
            t.audit(case.id, "reanalyzed", self._state_payload(case))
        return case

    def reanalyze_open(self, reason: str, supplier_gstin: Optional[str] = None) -> int:
        """Re-run the analysis of open cases (after a vendor, bank or GSTR-2B change)."""
        n = 0
        for c in self.store.all_cases():
            if c.status != "open":
                continue
            inv = next((d for d in c.documents if d.kind == DocKind.invoice), None)
            if supplier_gstin and (not inv or inv.supplier_gstin != supplier_gstin):
                continue
            before = c.gate.decision.value if c.gate else None
            key, billing = self._analyze(c)
            with self.store.tx() as t:
                t.save_case(c, key, billing)
                t.audit(c.id, "reanalyzed", {"reason": reason, "gate_before": before, **self._state_payload(c)})
            n += 1
        return n

    def _append_statement(self, case: Case, text: str, source: str, speaker: Optional[str],
                          finding_id: Optional[str]) -> Statement:
        text = (text or "").strip()
        if not 3 <= len(text) <= 2000:
            raise ValueError("statement must be 3-2000 characters")
        if finding_id and finding_id not in {f.id for f in case.findings}:
            raise ValueError("finding_id does not exist in this case")
        st = Statement(id=uuid.uuid4().hex[:12], text=text, source=(source or "other").strip()[:40],
                       speaker=(speaker or "").strip()[:80] or None, finding_id=finding_id)
        case.statements.append(st)
        return st

    def add_statement(self, case_id: str, text: str, source: str = "phone_call",
                      speaker: Optional[str] = None, finding_id: Optional[str] = None) -> Case:
        case = self._require(case_id)
        self._require_open(case)
        st = self._append_statement(case, text, source, speaker, finding_id)
        with self.store.tx() as t:
            t.save_case(case, self._invoice_key(case))
            t.audit(case.id, "statement_added", {
                "statement_id": st.id, "source": st.source, "tier": 0, "counts_toward_payment": False,
                "text_sha256": hashlib.sha256(st.text.encode()).hexdigest()})
        return case

    def decide(self, case_id: str, decision: str, reviewer: str, reason: str) -> Case:
        case = self._require(case_id)
        self._require_open(case)
        decision = (decision or "").lower()
        reviewer, reason = (reviewer or "").strip(), (reason or "").strip()
        if decision not in ("approve", "reject"):
            raise ValueError("decision must be 'approve' or 'reject'")
        if not 1 <= len(reviewer) <= 80:
            raise ValueError("reviewer name is required (max 80 characters)")
        if not 5 <= len(reason) <= 1000:
            raise ValueError("a reason of at least 5 characters is required")
        if self.enforce_sod and case.created_by and reviewer == case.created_by:
            raise Forbidden("segregation of duties: the person who created a case cannot decide it")
        gate = case.gate
        inv = next((d for d in case.documents if d.kind == DocKind.invoice), None)
        override = False
        if decision == "approve":
            if gate.decision == GateDecision.INCOMPLETE or not inv:
                raise ValueError("cannot approve a case without an invoice")
            if any(f.code == "VENDOR_BLOCKED" for f in case.findings):
                raise ValueError("this supplier is blocked in the vendor master; unblock it first (it cannot be overridden)")
            override = gate.decision == GateDecision.HOLD
            if override and len(reason) < 15:
                raise ValueError("overriding a HOLD requires a reason of at least 15 characters")
        case.decision = Decision(decision=decision, reviewer=reviewer, reason=reason, override=override,
                                 gate_at_decision=gate.decision.value)
        case.status = "approved" if decision == "approve" else "rejected"
        with self.store.tx() as t:
            t.save_case(case, self._invoice_key(case))
            t.audit(case.id, "decision", {
                "decision": decision, "reviewer": reviewer, "reason": reason, "override": override,
                "gate": gate.decision.value, "payable_amount": str(gate.payable_amount),
                "config": case.config_id})
            if (decision == "approve" and not override and inv and inv.bank_hash
                    and inv.supplier_gstin and validate_gstin(inv.supplier_gstin).ok
                    and not (self.store.suppliers().get(inv.supplier_gstin) or {}).get("bank_hash")):
                last4 = (inv.bank_account_masked or "")[-4:]
                t.upsert_supplier(inv.supplier_gstin, inv.supplier_name, inv.bank_hash, last4, inv.bank_ifsc, case.id)
                t.add_bank_history(inv.supplier_gstin, inv.bank_hash, last4, inv.bank_ifsc, case.id, reviewer,
                                   "first approved invoice")
                t.audit(case.id, "supplier_bank_recorded", {"gstin": inv.supplier_gstin, "last4": last4})
        return case

    def confirm_bank(self, gstin: str, case_id: str, reviewer: str, reason: str) -> Case:
        """A human confirms (out-of-band) that the bank details on this case's invoice are genuine."""
        case = self._require(case_id)
        gstin = normalize_gstin(gstin)
        inv = next((d for d in case.documents if d.kind == DocKind.invoice), None)
        reviewer, reason = (reviewer or "").strip(), (reason or "").strip()
        if not inv or inv.supplier_gstin != gstin or not inv.bank_hash:
            raise ValueError("this case's invoice does not carry bank details for that GSTIN")
        if not validate_gstin(gstin).ok:
            raise ValueError("GSTIN is not valid")
        if not 1 <= len(reviewer) <= 80 or not 10 <= len(reason) <= 1000:
            raise ValueError("reviewer and a reason (>= 10 characters, say how you verified) are required")
        last4 = (inv.bank_account_masked or "")[-4:]
        with self.store.tx() as t:
            t.upsert_supplier(gstin, inv.supplier_name, inv.bank_hash, last4, inv.bank_ifsc, case.id)
            t.add_bank_history(gstin, inv.bank_hash, last4, inv.bank_ifsc, case.id, reviewer, reason)
            t.audit(case.id, "bank_confirmed", {"gstin": gstin, "reviewer": reviewer, "reason": reason,
                                                "last4": last4})
        out = self.reanalyze(case_id) if case.status == "open" else case
        self.reanalyze_open("bank record changed", gstin)   # other open cases of this supplier
        return self._require(case_id) if case.status == "open" else out

    @staticmethod
    def _invoice_key(case: Case) -> Optional[dict]:
        inv = next((d for d in case.documents if d.kind == DocKind.invoice), None)
        n_inv = sum(1 for d in case.documents if d.kind == DocKind.invoice)
        if not inv or n_inv > 1 or not inv.supplier_gstin or not inv.number:
            return None
        return {"supplier_gstin": inv.supplier_gstin, "number": inv.number,
                "total": str(inv.total) if inv.total is not None else None,
                "doc_date": inv.doc_date.isoformat() if inv.doc_date else None}

    # ------------------------------------------------------- vendor master
    @staticmethod
    def _gstin(gstin: str) -> str:
        g = normalize_gstin(gstin)
        r = validate_gstin(g)
        if not r.ok:
            raise ValueError(f"GSTIN is not valid: {r.reason}")
        return g

    @staticmethod
    def _who(actor: str, reason: str, min_reason: int = 10) -> tuple[str, str]:
        actor, reason = (actor or "").strip(), (reason or "").strip()
        if not 1 <= len(actor) <= 80:
            raise ValueError("actor name is required (max 80 characters)")
        if not min_reason <= len(reason) <= 1000:
            raise ValueError(f"a reason of at least {min_reason} characters is required")
        return actor, reason

    def upsert_vendor(self, gstin: str, legal_name: Optional[str], actor: str) -> dict:
        g = self._gstin(gstin)
        name = (legal_name or "").strip()[:200] or None
        with self.store.tx() as t:
            cur = self.store.suppliers().get(g, {})
            t.set_vendor(g, name, cur.get("status", "active"), cur.get("status_reason"))
            t.audit(None, "vendor_upserted", {"gstin": g, "actor": actor})
        return self.vendor(g)

    def set_vendor_status(self, gstin: str, status: str, actor: str, reason: str) -> dict:
        g = self._gstin(gstin)
        if status not in ("active", "blocked"):
            raise ValueError("status must be 'active' or 'blocked'")
        actor, reason = self._who(actor, reason)
        with self.store.tx() as t:
            cur = self.store.suppliers().get(g, {})
            t.set_vendor(g, cur.get("legal_name") or cur.get("name"), status, reason)
            t.audit(None, "vendor_status", {"gstin": g, "status": status, "actor": actor, "reason": reason})
        self.reanalyze_open(f"vendor {status}", g)
        return self.vendor(g)

    def add_vendor_phone(self, gstin: str, phone: str, label: Optional[str], verified_by: str, how: str) -> dict:
        g = self._gstin(gstin)
        p = normalize_phone(phone)
        who, how = self._who(verified_by, how, min_reason=10)
        with self.store.tx() as t:
            t.add_phone(g, p, (label or "").strip()[:60] or None, who, how)
            t.audit(None, "vendor_phone_added", {"gstin": g, "phone_last4": p[-4:], "verified_by": who})
        return self.vendor(g)

    def remove_vendor_phone(self, gstin: str, phone_id: int, actor: str) -> dict:
        g = self._gstin(gstin)
        with self.store.tx() as t:
            if not t.deactivate_phone(phone_id, g):
                raise NotFound("phone not found for this vendor")
            t.audit(None, "vendor_phone_removed", {"gstin": g, "phone_id": phone_id, "actor": actor})
        return self.vendor(g)

    def vendor(self, gstin: str) -> dict:
        g = normalize_gstin(gstin)
        rec = self.store.suppliers().get(g)
        if not rec:
            raise NotFound("vendor not found")
        return {"gstin": g, "legal_name": rec.get("legal_name") or rec.get("name"), "status": rec.get("status", "active"),
                "status_reason": rec.get("status_reason"), "bank_last4": rec.get("bank_last4"),
                "bank_ifsc": rec.get("bank_ifsc"),
                "phones": [{"id": p["id"], "phone_masked": mask_phone(p["phone"]), "label": p["label"],
                            "verified_by": p["verified_by"], "verified_how": p["verified_how"],
                            "verified_at": p["verified_at"]} for p in self.store.phones(g)],
                "bank_history": self.store.bank_history(g)}

    def vendors(self) -> list[dict]:
        return [self.vendor(g) for g in sorted(self.store.suppliers())]

    def suppliers(self) -> list[dict]:
        return [{k: v for k, v in s.items() if k != "bank_hash"} for s in self.store.suppliers().values()]

    # ------------------------------------------------------------ GSTR-2B
    def import_gstr2b(self, filename: str, data: bytes, period: Optional[str] = None, actor: str = "system") -> dict:
        if not data or len(data) > 25 * 1024 * 1024:
            raise ValueError("GSTR-2B file is empty or larger than 25 MB")
        try:
            if filename.lower().endswith(".csv"):
                parsed = parse_gstr2b_csv(data, period)
            else:
                parsed = parse_gstr2b_json(data, period)
        except ItcError as exc:
            raise ValueError(f"GSTR-2B import failed: {exc}")
        by_period: dict[str, list] = defaultdict(list)
        for r in parsed["records"]:
            by_period[r["period"]].append(r)
        periods = sorted(by_period) or ([parsed["period"]] if parsed["period"] else [])
        if not periods:
            raise ValueError("GSTR-2B import failed: no return period found")
        sha = sha256_hex(data)
        with self.store.tx() as t:
            for p in periods:
                t.replace_gstr2b(p, by_period.get(p, []), filename, sha)
            t.audit(None, "gstr2b_imported", {"filename": safe_filename(filename), "sha256": sha, "periods": periods,
                                              "records": len(parsed["records"]), "actor": actor,
                                              "ignored": parsed["ignored"]})
        n = self.reanalyze_open("GSTR-2B imported")
        return {"periods": periods, "records": len(parsed["records"]), "ignored": parsed["ignored"],
                "open_cases_reanalyzed": n}

    def itc_report(self) -> dict:
        """ITC at risk, by supplier and invoice period, over all non-rejected cases."""
        rows = []
        for c in self.store.all_cases():
            if c.status == "rejected" or not c.itc:
                continue
            inv = next((d for d in c.documents if d.kind == DocKind.invoice), None)
            if not inv:
                continue
            rows.append({"case_id": c.id, "case": c.name, "invoice": inv.number, "supplier_gstin": inv.supplier_gstin,
                         "supplier": inv.supplier_name, "period": c.itc.get("invoice_period"),
                         "status": c.itc["status"], "tax_amount": c.itc["tax_amount"],
                         "details": c.itc.get("details", [])})
        at_risk = [r for r in rows if r["status"] in ("NOT_IN_2B", "MISMATCH")]
        by_supplier: dict[str, Decimal] = defaultdict(Decimal)
        by_period: dict[str, Decimal] = defaultdict(Decimal)
        for r in at_risk:
            by_supplier[r["supplier_gstin"]] += Decimal(r["tax_amount"])
            by_period[r["period"] or "unknown"] += Decimal(r["tax_amount"])
        q = lambda v: str(v.quantize(Decimal("0.01")))  # noqa: E731
        return {"total_at_risk": q(sum((Decimal(r["tax_amount"]) for r in at_risk), Decimal("0"))),
                "by_supplier": {k: q(v) for k, v in sorted(by_supplier.items())},
                "by_period": {k: q(v) for k, v in sorted(by_period.items())},
                "invoices": rows, "imports": self.store.gstr2b_imports()}

    # ---------------------------------------------------- verification calls
    def _call(self, case: Case, call_id: str) -> CallRecord:
        for c in case.calls:
            if c.id == call_id:
                return c
        raise NotFound("call not found")

    def propose_call(self, case_id: str, finding_id: str, proposer: str, language: str = "en") -> Case:
        """Step 1: build the script. Nothing is dialled."""
        case = self._require(case_id)
        self._require_open(case)
        finding = next((f for f in case.findings if f.id == finding_id), None)
        inv = next((d for d in case.documents if d.kind == DocKind.invoice), None)
        if not finding or not inv or not inv.supplier_gstin:
            raise ValueError("finding or invoice supplier not found in this case")
        g = inv.supplier_gstin
        phones = self.store.phones(g)
        if not phones:
            raise ValueError("no verified phone number for this supplier in the vendor master "
                             "(numbers are never taken from the invoice)")
        v = self.store.suppliers().get(g, {})
        script = build_script(finding, inv, v.get("legal_name") or v.get("name") or g, language)
        rec = CallRecord(id=uuid.uuid4().hex[:12], finding_id=finding_id, gstin=g,
                         phone_masked=mask_phone(phones[0]["phone"]), script=script,
                         script_sha256=script_hash(script), language=language, proposed_by=(proposer or "")[:80] or None)
        case.calls.append(rec)
        with self.store.tx() as t:
            t.save_case(case, self._invoice_key(case))
            t.audit(case.id, "call_proposed", {"call_id": rec.id, "finding_id": finding_id,
                                               "script_sha256": rec.script_sha256, "phone_last4": phones[0]["phone"][-4:]})
        return case

    def call_preview(self, case_id: str, call_id: str) -> dict:
        """What the approver sees: the script and the full number from the vendor master."""
        case = self._require(case_id)
        rec = self._call(case, call_id)
        phones = self.store.phones(rec.gstin)
        return {"call_id": rec.id, "script": rec.script, "script_sha256": rec.script_sha256,
                "phone": phones[0]["phone"] if phones else None, "language": rec.language, "status": rec.status}

    def approve_call(self, case_id: str, call_id: str, approver: str, confirm_last4: str) -> Case:
        """Step 2: explicit per-call human approval, then the call is placed."""
        case = self._require(case_id)
        self._require_open(case)
        rec = self._call(case, call_id)
        approver = (approver or "").strip()
        if not 1 <= len(approver) <= 80:
            raise ValueError("approver name is required")
        if rec.status != "proposed":
            raise Conflict(f"call is already {rec.status}")
        if self.enforce_sod and rec.proposed_by and approver == rec.proposed_by:
            raise Forbidden("segregation of duties: the proposer cannot approve the same call")
        phones = self.store.phones(rec.gstin)
        if not phones:
            raise ValueError("no verified phone number for this supplier any more")
        phone = phones[0]["phone"]
        if (confirm_last4 or "").strip() != phone[-4:]:
            raise ValueError("type the last 4 digits of the number shown in the approval dialog to confirm")
        if script_hash(rec.script) != rec.script_sha256:
            raise ValueError("script was modified after it was proposed")
        try:
            rec.provider_call_id = self.call_provider.place_call(phone, rec.script, rec.language)
        except Exception as exc:
            rec.status = "failed"
            with self.store.tx() as t:
                t.save_case(case, self._invoice_key(case))
                t.audit(case.id, "call_failed", {"call_id": rec.id, "approver": approver, "error": type(exc).__name__})
            return case
        rec.status, rec.approved_by, rec.approved_at = "approved", approver, utcnow()
        rec.provider = self.call_provider.name
        with self.store.tx() as t:
            t.save_case(case, self._invoice_key(case))
            t.audit(case.id, "call_approved", {"call_id": rec.id, "approver": approver, "script_sha256": rec.script_sha256,
                                               "provider": rec.provider, "provider_call_id": rec.provider_call_id,
                                               "phone_last4": phone[-4:]})
        return case

    def reject_call(self, case_id: str, call_id: str, actor: str) -> Case:
        case = self._require(case_id)
        self._require_open(case)
        rec = self._call(case, call_id)
        if rec.status != "proposed":
            raise Conflict(f"call is already {rec.status}")
        rec.status = "rejected"
        with self.store.tx() as t:
            t.save_case(case, self._invoice_key(case))
            t.audit(case.id, "call_rejected", {"call_id": rec.id, "actor": actor})
        return case

    def refresh_call(self, case_id: str, call_id: str, source_language: str = "en") -> Case:
        """Step 3: fetch the outcome. The transcript becomes a T0 statement; the gate is untouched."""
        case = self._require(case_id)
        self._require_open(case)
        rec = self._call(case, call_id)
        if rec.status != "approved" or not rec.provider_call_id:
            raise Conflict("only an approved call can be refreshed")
        res = self.call_provider.fetch_result(rec.provider_call_id)
        if res["status"] == "failed":
            rec.status = "failed"
        elif res["status"] == "completed" and res.get("transcript"):
            rec.transcript = res["transcript"][:4000]
            text = rec.transcript
            if source_language != "en" and self.translator:
                rec.translated_transcript = self.translator(text, source_language)[:4000]
                text = rec.translated_transcript
            st = self._append_statement(case, f"[verification call {rec.id}] {text}"[:2000], "verification_call",
                                        None, rec.finding_id)
            rec.statement_id, rec.status = st.id, "completed"
        with self.store.tx() as t:
            t.save_case(case, self._invoice_key(case))
            t.audit(case.id, "call_result", {"call_id": rec.id, "status": rec.status,
                                             "transcript_sha256": hashlib.sha256((rec.transcript or "").encode()).hexdigest(),
                                             "tier": 0, "counts_toward_payment": False})
        return case

    # -------------------------------------------------------- users / roles
    def create_user(self, username: str, role: str) -> str:
        username = (username or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9._-]{2,40}", username):
            raise ValueError("username must be 2-40 characters: letters, digits, . _ -")
        if role not in ROLES:
            raise ValueError(f"role must be one of {ROLES}")
        token = "pl_" + secrets.token_urlsafe(32)
        with self.store.tx() as t:
            t.add_user(username, role, hash_token(token))
            t.audit(None, "user_created", {"username": username, "role": role})
        return token

    def authenticate(self, token: str) -> Optional[dict]:
        return self.store.get_user_by_hash(hash_token(token)) if token else None

    def deactivate_user(self, username: str) -> None:
        with self.store.tx() as t:
            if not t.set_user_active(username, False):
                raise NotFound("user not found")
            t.audit(None, "user_deactivated", {"username": username})

    # -------------------------------------------------------------- reads
    def get_case(self, case_id: str) -> Case:
        return self._require(case_id)

    def list_cases(self) -> list[dict]:
        return self.store.list_cases()

    def doc_text(self, case_id: str, doc_id: str) -> str:
        case = self._require(case_id)
        for d in case.documents:
            if d.id == doc_id:
                return d.text
        raise NotFound("document not found")

    def verify_audit(self) -> dict:
        return self.store.verify_audit()

    def evidence_pack(self, case_id: str) -> dict:
        case = self._require(case_id)
        chain = self.store.verify_audit()
        pub = case.public()
        for c in pub.get("calls", []):     # the pack carries hashes, never scripts' phone data or transcripts
            c["transcript"] = None
            c["translated_transcript"] = None
        return {"generated_at": utcnow(), "case": pub, "audit": self.store.audit_entries(case_id),
                "chain": chain, "config_id": case.config_id,
                "note": "Raw document text and call transcripts are omitted; match files by SHA-256. "
                        "Anchor chain.head_hash externally (proofledger anchor) to detect log truncation."}

    # ------------------------------------------------------------- anchors
    def anchor(self) -> dict:
        """Current chain head, to be stored OUTSIDE the database (see `proofledger anchor`)."""
        chain = self.store.verify_audit()
        return {"ts": utcnow(), "entries": chain["entries"], "head_hash": chain["head_hash"], "ok": chain["ok"]}

    def verify_anchor(self, anchor: dict) -> dict:
        """Detects tail truncation and rewrites: the anchored entry must still exist with the same hash."""
        chain = self.store.verify_audit()
        if not chain["ok"]:
            return {"ok": False, "reason": "chain is broken"}
        if anchor["entries"] == 0:
            return {"ok": True, "reason": "anchor was taken on an empty log"}
        rows = [e for e in self.store.audit_entries() if e["seq"] == anchor["entries"]]
        if not rows:
            return {"ok": False, "reason": f"entry {anchor['entries']} is gone: the log was truncated"}
        if rows[0]["hash"] != anchor["head_hash"]:
            return {"ok": False, "reason": "anchored entry has a different hash: the log was rewritten"}
        return {"ok": True, "reason": f"log is consistent with the anchor ({chain['entries'] - anchor['entries']} newer entries)"}
