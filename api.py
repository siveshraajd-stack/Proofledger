"""FastAPI app. Local-first: bind to 127.0.0.1 (the default of `proofledger serve`)."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Optional

from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, UploadFile
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from pydantic import BaseModel, Field

from . import __version__
from .extract import MAX_BYTES, IngestError
from .service import Conflict, Forbidden, NotFound, Service

STATIC = Path(__file__).parent / "static"


class StatementIn(BaseModel):
    text: str = Field(min_length=3, max_length=2000)
    source: str = Field(default="phone_call", max_length=40)
    speaker: Optional[str] = Field(default=None, max_length=80)
    finding_id: Optional[str] = Field(default=None, max_length=20)


class DecisionIn(BaseModel):
    decision: str
    reviewer: str = Field(min_length=1, max_length=80)
    reason: str = Field(min_length=5, max_length=1000)


class VendorIn(BaseModel):
    legal_name: Optional[str] = Field(default=None, max_length=200)


class VendorStatusIn(BaseModel):
    status: str
    reason: str = Field(min_length=10, max_length=1000)
    actor: str = Field(default="", max_length=80)


class PhoneIn(BaseModel):
    phone: str = Field(min_length=8, max_length=20)
    label: Optional[str] = Field(default=None, max_length=60)
    verified_by: str = Field(default="", max_length=80)
    how: str = Field(min_length=10, max_length=1000)


class CallProposeIn(BaseModel):
    finding_id: str = Field(max_length=20)
    language: str = Field(default="en", max_length=8)
    proposer: str = Field(default="", max_length=80)


class CallApproveIn(BaseModel):
    approver: str = Field(default="", max_length=80)
    confirm_last4: str = Field(min_length=4, max_length=4)


class CallRefreshIn(BaseModel):
    source_language: str = Field(default="en", max_length=8)


class UserIn(BaseModel):
    username: str
    role: str


class AnchorIn(BaseModel):
    entries: int
    head_hash: Optional[str] = None


class BankConfirmIn(BaseModel):
    case_id: str
    reviewer: str = Field(min_length=1, max_length=80)
    reason: str = Field(min_length=10, max_length=1000)


def _read_uploads(files: list[UploadFile], kinds: Optional[str]) -> list[tuple]:
    if not files:
        raise HTTPException(400, "No files uploaded.")
    hints = [k.strip() or None for k in kinds.split(",")] if kinds else []
    if hints and len(hints) != len(files):
        raise HTTPException(400, "`kinds` must have one comma-separated entry per file (blank = auto-detect).")
    out = []
    for i, f in enumerate(files):
        data = f.file.read(MAX_BYTES + 1)
        out.append((f.filename or "upload", data, hints[i] if hints else None))
    return out


RANK = {"clerk": 1, "approver": 2, "admin": 3}


def create_app(service: Optional[Service] = None, auth: Optional[bool] = None) -> FastAPI:
    svc = service or Service(os.environ.get("PROOFLEDGER_DATA_DIR", "./data"))
    auth_on = auth if auth is not None else os.environ.get("PROOFLEDGER_AUTH") == "1"
    app = FastAPI(title="ProofLedger", version=__version__)

    def need(role: str):
        """Dependency: with auth on, a Bearer token of at least `role`; with it off, a local admin."""
        def dep(authorization: Optional[str] = Header(default=None)) -> dict:
            if not auth_on:
                return {"username": None, "role": "admin"}
            token = (authorization or "")[7:] if (authorization or "").lower().startswith("bearer ") else ""
            user = svc.authenticate(token)
            if not user:
                raise HTTPException(401, "missing or invalid API token")
            if RANK[user["role"]] < RANK[role]:
                raise HTTPException(403, f"requires role '{role}' or higher")
            return user
        return dep

    def who(user: dict, supplied: str = "") -> str:
        """The authenticated identity wins; without auth the caller-supplied name is used."""
        return user["username"] or (supplied or "").strip() or "anonymous"

    @app.exception_handler(NotFound)
    async def _nf(_, exc):
        return JSONResponse({"detail": str(exc)}, status_code=404)

    @app.exception_handler(Conflict)
    async def _cf(_, exc):
        return JSONResponse({"detail": str(exc)}, status_code=409)

    @app.exception_handler(Forbidden)
    async def _fb(_, exc):
        return JSONResponse({"detail": str(exc)}, status_code=403)

    @app.exception_handler(IngestError)
    async def _ie(_, exc):
        return JSONResponse({"detail": str(exc)}, status_code=422)

    @app.exception_handler(ValueError)
    async def _ve(_, exc):
        return JSONResponse({"detail": str(exc)}, status_code=422)

    @app.get("/", include_in_schema=False)
    def index():
        return FileResponse(STATIC / "index.html")

    @app.get("/admin", include_in_schema=False)
    def admin_page():
        return FileResponse(STATIC / "admin.html")

    @app.get("/api/health")
    def health():
        return {"status": "ok", "version": __version__, "extractor": svc.mode, "auth": auth_on,
                "config": svc.config.config_id}

    @app.post("/api/cases")
    def create_case(name: str = Form(""), files: list[UploadFile] = File(...), kinds: Optional[str] = Form(None),
                    user: dict = Depends(need("clerk"))):
        return svc.create_case(name, _read_uploads(files, kinds), reviewer=who(user)).public()

    @app.get("/api/cases")
    def list_cases(user: dict = Depends(need("clerk"))):
        return svc.list_cases()

    @app.get("/api/cases/{case_id}")
    def get_case(case_id: str, user: dict = Depends(need("clerk"))):
        return svc.get_case(case_id).public()

    @app.post("/api/cases/{case_id}/documents")
    def add_documents(case_id: str, files: list[UploadFile] = File(...), kinds: Optional[str] = Form(None),
                      user: dict = Depends(need("clerk"))):
        return svc.add_documents(case_id, _read_uploads(files, kinds)).public()

    @app.post("/api/cases/{case_id}/statements")
    def add_statement(case_id: str, body: StatementIn, user: dict = Depends(need("clerk"))):
        return svc.add_statement(case_id, body.text, body.source, body.speaker, body.finding_id).public()

    @app.post("/api/cases/{case_id}/decision")
    def decide(case_id: str, body: DecisionIn, user: dict = Depends(need("approver"))):
        return svc.decide(case_id, body.decision, who(user, body.reviewer), body.reason).public()

    @app.get("/api/cases/{case_id}/documents/{doc_id}/text", response_class=PlainTextResponse)
    def doc_text(case_id: str, doc_id: str, user: dict = Depends(need("clerk"))):
        return svc.doc_text(case_id, doc_id)

    @app.get("/api/cases/{case_id}/audit")
    def case_audit(case_id: str, user: dict = Depends(need("clerk"))):
        svc.get_case(case_id)
        return svc.store.audit_entries(case_id)

    @app.get("/api/cases/{case_id}/evidence-pack")
    def evidence_pack(case_id: str, user: dict = Depends(need("clerk"))):
        pack = svc.evidence_pack(case_id)
        return JSONResponse(pack, headers={
            "Content-Disposition": f'attachment; filename="proofledger-{case_id[:8]}-evidence.json"'})

    @app.get("/api/audit/verify")
    def audit_verify(user: dict = Depends(need("clerk"))):
        return svc.verify_audit()

    @app.get("/api/audit/anchor")
    def audit_anchor(user: dict = Depends(need("approver"))):
        return svc.anchor()

    @app.post("/api/audit/verify-anchor")
    def audit_verify_anchor(body: AnchorIn, user: dict = Depends(need("approver"))):
        return svc.verify_anchor(body.model_dump())

    @app.get("/api/suppliers")
    def suppliers(user: dict = Depends(need("clerk"))):
        return svc.suppliers()

    @app.post("/api/suppliers/{gstin}/confirm-bank")
    def confirm_bank(gstin: str, body: BankConfirmIn, user: dict = Depends(need("approver"))):
        return svc.confirm_bank(gstin, body.case_id, who(user, body.reviewer), body.reason).public()

    # ---- vendor master
    @app.get("/api/vendors")
    def vendors(user: dict = Depends(need("clerk"))):
        return svc.vendors()

    @app.get("/api/vendors/{gstin}")
    def vendor(gstin: str, user: dict = Depends(need("clerk"))):
        return svc.vendor(gstin)

    @app.put("/api/vendors/{gstin}")
    def put_vendor(gstin: str, body: VendorIn, user: dict = Depends(need("admin"))):
        return svc.upsert_vendor(gstin, body.legal_name, who(user))

    @app.post("/api/vendors/{gstin}/status")
    def vendor_status(gstin: str, body: VendorStatusIn, user: dict = Depends(need("admin"))):
        return svc.set_vendor_status(gstin, body.status, who(user, body.actor), body.reason)

    @app.post("/api/vendors/{gstin}/phones")
    def vendor_phone(gstin: str, body: PhoneIn, user: dict = Depends(need("admin"))):
        return svc.add_vendor_phone(gstin, body.phone, body.label, who(user, body.verified_by), body.how)

    @app.delete("/api/vendors/{gstin}/phones/{phone_id}")
    def vendor_phone_del(gstin: str, phone_id: int, user: dict = Depends(need("admin"))):
        return svc.remove_vendor_phone(gstin, phone_id, who(user))

    # ---- GSTR-2B / ITC
    @app.post("/api/gstr2b")
    def gstr2b(file: UploadFile = File(...), period: Optional[str] = Form(None), user: dict = Depends(need("admin"))):
        data = file.file.read(25 * 1024 * 1024 + 1)
        return svc.import_gstr2b(file.filename or "gstr2b.json", data, period, actor=who(user))

    @app.get("/api/itc")
    def itc(user: dict = Depends(need("clerk"))):
        return svc.itc_report()

    # ---- human-approved verification calls
    @app.post("/api/cases/{case_id}/calls")
    def call_propose(case_id: str, body: CallProposeIn, user: dict = Depends(need("clerk"))):
        return svc.propose_call(case_id, body.finding_id, who(user, body.proposer), body.language).public()

    @app.get("/api/cases/{case_id}/calls/{call_id}/preview")
    def call_preview(case_id: str, call_id: str, user: dict = Depends(need("approver"))):
        return svc.call_preview(case_id, call_id)

    @app.post("/api/cases/{case_id}/calls/{call_id}/approve")
    def call_approve(case_id: str, call_id: str, body: CallApproveIn, user: dict = Depends(need("approver"))):
        return svc.approve_call(case_id, call_id, who(user, body.approver), body.confirm_last4).public()

    @app.post("/api/cases/{case_id}/calls/{call_id}/reject")
    def call_reject(case_id: str, call_id: str, user: dict = Depends(need("approver"))):
        return svc.reject_call(case_id, call_id, who(user)).public()

    @app.post("/api/cases/{case_id}/calls/{call_id}/refresh")
    def call_refresh(case_id: str, call_id: str, body: CallRefreshIn, user: dict = Depends(need("clerk"))):
        return svc.refresh_call(case_id, call_id, body.source_language).public()

    # ---- users / config
    @app.post("/api/users")
    def create_user(body: UserIn, user: dict = Depends(need("admin"))):
        return {"username": body.username, "role": body.role, "token": svc.create_user(body.username, body.role),
                "note": "Store this token now; it is not shown again."}

    @app.get("/api/users")
    def users(user: dict = Depends(need("admin"))):
        return svc.store.users()

    @app.get("/api/config")
    def config(user: dict = Depends(need("clerk"))):
        c = svc.config
        return {"config_id": c.config_id, "version": c.version, "tolerances": {
            "money": str(c.tol_money), "tax": str(c.tol_tax), "rate": str(c.tol_rate), "round_off": str(c.max_round_off)},
            "policy": c.policy, "min_hsn_digits": c.min_hsn_digits}

    return app


def app_factory() -> FastAPI:  # for `uvicorn proofledger.api:app_factory --factory`
    return create_app()
