"""SQLite persistence + hash-chained audit log (stdlib only)."""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Optional

from .models import Case, utcnow

GENESIS = "0" * 64

SCHEMA = """
CREATE TABLE IF NOT EXISTS cases(
  id TEXT PRIMARY KEY, name TEXT NOT NULL, status TEXT NOT NULL,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS invoices(
  case_id TEXT PRIMARY KEY, supplier_gstin TEXT NOT NULL, number TEXT NOT NULL,
  total TEXT, doc_date TEXT);
CREATE TABLE IF NOT EXISTS suppliers(
  gstin TEXT PRIMARY KEY, name TEXT, bank_hash TEXT NOT NULL, bank_last4 TEXT, bank_ifsc TEXT,
  source_case_id TEXT, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS billing(
  case_id TEXT NOT NULL, supplier_gstin TEXT NOT NULL, po_norm TEXT NOT NULL, item_norm TEXT NOT NULL,
  qty TEXT NOT NULL, case_created TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS billing_case ON billing(case_id);
CREATE TABLE IF NOT EXISTS vendor_meta(
  gstin TEXT PRIMARY KEY, legal_name TEXT, status TEXT NOT NULL DEFAULT 'active', status_reason TEXT,
  updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS vendor_phones(
  id INTEGER PRIMARY KEY AUTOINCREMENT, gstin TEXT NOT NULL, phone TEXT NOT NULL, label TEXT,
  verified_by TEXT NOT NULL, verified_how TEXT NOT NULL, verified_at TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1);
CREATE TABLE IF NOT EXISTS bank_history(
  id INTEGER PRIMARY KEY AUTOINCREMENT, gstin TEXT NOT NULL, bank_hash TEXT NOT NULL, last4 TEXT, ifsc TEXT,
  source_case_id TEXT, confirmed_by TEXT, how TEXT, ts TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS gstr2b(
  period TEXT NOT NULL, ctin TEXT NOT NULL, inum_norm TEXT NOT NULL, data TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS gstr2b_key ON gstr2b(ctin, inum_norm);
CREATE TABLE IF NOT EXISTS gstr2b_imports(
  id INTEGER PRIMARY KEY AUTOINCREMENT, period TEXT NOT NULL, filename TEXT, sha256 TEXT, n INTEGER, ts TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS users(
  username TEXT PRIMARY KEY, role TEXT NOT NULL, token_hash TEXT NOT NULL, created_at TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1);
CREATE TABLE IF NOT EXISTS audit(
  seq INTEGER PRIMARY KEY, ts TEXT NOT NULL, case_id TEXT, event TEXT NOT NULL,
  payload TEXT NOT NULL, prev_hash TEXT NOT NULL, hash TEXT NOT NULL);
"""


def _entry_hash(seq: int, ts: str, case_id: str, event: str, payload: str, prev: str) -> str:
    return hashlib.sha256("|".join([str(seq), ts, case_id or "", event, payload, prev]).encode()).hexdigest()


class Tx:
    """Operations inside one SQLite transaction."""

    def __init__(self, conn: sqlite3.Connection):
        self.c = conn

    def save_case(self, case: Case, invoice_key: Optional[dict], billing: Optional[list] = None) -> None:
        """billing=None leaves the stored billing rows alone (they are only recomputed by an analysis);
        a rejected case never counts toward cumulative billing."""
        case.updated_at = utcnow()
        self.c.execute(
            "INSERT INTO cases(id,name,status,created_at,updated_at,data) VALUES(?,?,?,?,?,?) "
            "ON CONFLICT(id) DO UPDATE SET name=excluded.name,status=excluded.status,"
            "updated_at=excluded.updated_at,data=excluded.data",
            (case.id, case.name, case.status, case.created_at, case.updated_at, case.model_dump_json()),
        )
        if case.status == "rejected" or billing is not None:
            self.c.execute("DELETE FROM billing WHERE case_id=?", (case.id,))
        if billing and case.status != "rejected":
            inv = next((d for d in case.documents if d.kind.value == "invoice"), None)
            for b in billing:
                self.c.execute(
                    "INSERT INTO billing(case_id,supplier_gstin,po_norm,item_norm,qty,case_created) VALUES(?,?,?,?,?,?)",
                    (case.id, inv.supplier_gstin if inv else "", b["po_norm"], b["item_norm"], b["qty"],
                     case.created_at))
        self.c.execute("DELETE FROM invoices WHERE case_id=?", (case.id,))
        if invoice_key:
            self.c.execute(
                "INSERT INTO invoices(case_id,supplier_gstin,number,total,doc_date) VALUES(?,?,?,?,?)",
                (case.id, invoice_key["supplier_gstin"], invoice_key["number"], invoice_key["total"],
                 invoice_key["doc_date"]),
            )

    def upsert_supplier(self, gstin: str, name: Optional[str], bank_hash: str, last4: str,
                        ifsc: Optional[str], case_id: str) -> None:
        self.c.execute(
            "INSERT INTO suppliers(gstin,name,bank_hash,bank_last4,bank_ifsc,source_case_id,updated_at) "
            "VALUES(?,?,?,?,?,?,?) ON CONFLICT(gstin) DO UPDATE SET name=excluded.name,"
            "bank_hash=excluded.bank_hash,bank_last4=excluded.bank_last4,bank_ifsc=excluded.bank_ifsc,"
            "source_case_id=excluded.source_case_id,updated_at=excluded.updated_at",
            (gstin, name, bank_hash, last4, ifsc, case_id, utcnow()),
        )

    def add_bank_history(self, gstin: str, bank_hash: str, last4: str, ifsc: Optional[str],
                         case_id: Optional[str], who: Optional[str], how: Optional[str]) -> None:
        self.c.execute(
            "INSERT INTO bank_history(gstin,bank_hash,last4,ifsc,source_case_id,confirmed_by,how,ts) VALUES(?,?,?,?,?,?,?,?)",
            (gstin, bank_hash, last4, ifsc, case_id, who, how, utcnow()))

    def set_vendor(self, gstin: str, legal_name: Optional[str], status: str, reason: Optional[str]) -> None:
        self.c.execute(
            "INSERT INTO vendor_meta(gstin,legal_name,status,status_reason,updated_at) VALUES(?,?,?,?,?) "
            "ON CONFLICT(gstin) DO UPDATE SET legal_name=COALESCE(excluded.legal_name, legal_name),"
            "status=excluded.status,status_reason=excluded.status_reason,updated_at=excluded.updated_at",
            (gstin, legal_name, status, reason, utcnow()))

    def add_phone(self, gstin: str, phone: str, label: Optional[str], who: str, how: str) -> int:
        cur = self.c.execute(
            "INSERT INTO vendor_phones(gstin,phone,label,verified_by,verified_how,verified_at) VALUES(?,?,?,?,?,?)",
            (gstin, phone, label, who, how, utcnow()))
        return int(cur.lastrowid or 0)

    def deactivate_phone(self, phone_id: int, gstin: str) -> int:
        cur = self.c.execute("UPDATE vendor_phones SET active=0 WHERE id=? AND gstin=?", (phone_id, gstin))
        return cur.rowcount

    def replace_gstr2b(self, period: str, records: list[dict], filename: str, sha: str) -> None:
        self.c.execute("DELETE FROM gstr2b WHERE period=?", (period,))
        for r in records:
            self.c.execute("INSERT INTO gstr2b(period,ctin,inum_norm,data) VALUES(?,?,?,?)",
                           (period, r["ctin"], r["inum_norm"], json.dumps(r, sort_keys=True)))
        self.c.execute("INSERT INTO gstr2b_imports(period,filename,sha256,n,ts) VALUES(?,?,?,?,?)",
                       (period, filename, sha, len(records), utcnow()))

    def add_user(self, username: str, role: str, token_hash: str) -> None:
        self.c.execute("INSERT INTO users(username,role,token_hash,created_at) VALUES(?,?,?,?)",
                       (username, role, token_hash, utcnow()))

    def set_user_active(self, username: str, active: bool) -> int:
        return self.c.execute("UPDATE users SET active=? WHERE username=?", (1 if active else 0, username)).rowcount

    def audit(self, case_id: Optional[str], event: str, payload: dict) -> dict:
        row = self.c.execute("SELECT seq, hash FROM audit ORDER BY seq DESC LIMIT 1").fetchone()
        seq, prev = (row["seq"] + 1, row["hash"]) if row else (1, GENESIS)
        ts = utcnow()
        pj = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
        h = _entry_hash(seq, ts, case_id or "", event, pj, prev)
        self.c.execute(
            "INSERT INTO audit(seq,ts,case_id,event,payload,prev_hash,hash) VALUES(?,?,?,?,?,?,?)",
            (seq, ts, case_id, event, pj, prev, h),
        )
        return {"seq": seq, "ts": ts, "case_id": case_id, "event": event, "payload": payload,
                "prev_hash": prev, "hash": h}


class Store:
    def __init__(self, data_dir: str | Path):
        self.dir = Path(data_dir)
        (self.dir / "uploads").mkdir(parents=True, exist_ok=True)
        self.db_path = self.dir / "proofledger.db"
        with self.tx() as t:
            for stmt in SCHEMA.strip().split(";"):
                if stmt.strip():
                    t.c.execute(stmt)

    @contextmanager
    def tx(self) -> Iterator[Tx]:
        conn = sqlite3.connect(self.db_path, timeout=30, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield Tx(conn)
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        finally:
            conn.close()

    def _read(self, sql: str, args: tuple = ()) -> list[sqlite3.Row]:
        conn = sqlite3.connect(self.db_path, timeout=30)
        conn.row_factory = sqlite3.Row
        try:
            return conn.execute(sql, args).fetchall()
        finally:
            conn.close()

    # ---- bank-fingerprint key (never stored in the database)
    def bank_key(self) -> bytes:
        env = os.environ.get("PROOFLEDGER_BANK_KEY")
        if env:
            return env.encode()
        path = self.dir / ".bank_key"
        if not path.exists():
            tmp = path.with_suffix(".tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w") as fh:
                fh.write(os.urandom(32).hex())
            try:
                os.replace(tmp, path)
            except OSError:
                pass
        return path.read_text().strip().encode()

    # ---- reads
    def get_case(self, case_id: str) -> Optional[Case]:
        rows = self._read("SELECT data FROM cases WHERE id=?", (case_id,))
        return Case.model_validate_json(rows[0]["data"]) if rows else None

    def list_cases(self) -> list[dict]:
        out = []
        for r in self._read("SELECT id,name,status,created_at,updated_at,data FROM cases ORDER BY created_at DESC, rowid DESC"):
            data = json.loads(r["data"])
            gate = data.get("gate") or {}
            out.append({"id": r["id"], "name": r["name"], "status": r["status"], "created_at": r["created_at"],
                        "updated_at": r["updated_at"], "documents": len(data.get("documents", [])),
                        "decision": gate.get("decision"), "payable_amount": gate.get("payable_amount")})
        return out

    def prior_invoices(self) -> list[dict]:
        return [{"case_id": r["case_id"], "supplier_gstin": r["supplier_gstin"], "number": r["number"],
                 "total": r["total"], "doc_date": r["doc_date"]}
                for r in self._read("SELECT * FROM invoices")]

    def suppliers(self) -> dict[str, dict]:
        """Vendor master as the engine sees it: current bank record (if any) + status."""
        out = {r["gstin"]: {**dict(r), "status": "active"} for r in self._read("SELECT * FROM suppliers")}
        for r in self._read("SELECT * FROM vendor_meta"):
            e = out.setdefault(r["gstin"], {"gstin": r["gstin"], "bank_hash": None, "bank_last4": None,
                                            "bank_ifsc": None, "name": r["legal_name"]})
            e["status"], e["legal_name"], e["status_reason"] = r["status"], r["legal_name"], r["status_reason"]
        return out

    def prior_billing(self) -> list[dict]:
        return [dict(r) for r in self._read("SELECT * FROM billing")]

    def phones(self, gstin: str, active_only: bool = True) -> list[dict]:
        sql = "SELECT * FROM vendor_phones WHERE gstin=?" + (" AND active=1" if active_only else "") + " ORDER BY id"
        return [dict(r) for r in self._read(sql, (gstin,))]

    def bank_history(self, gstin: str) -> list[dict]:
        return [{k: v for k, v in dict(r).items() if k != "bank_hash"}
                for r in self._read("SELECT * FROM bank_history WHERE gstin=? ORDER BY id", (gstin,))]

    def gstr2b(self) -> Optional[dict]:
        rows = self._read("SELECT data, period FROM gstr2b")
        periods = sorted({r["period"] for r in self._read("SELECT period FROM gstr2b_imports")})
        if not periods:
            return None
        return {"records": [json.loads(r["data"]) for r in rows], "periods": periods}

    def gstr2b_imports(self) -> list[dict]:
        return [dict(r) for r in self._read("SELECT * FROM gstr2b_imports ORDER BY id")]

    def get_user_by_hash(self, token_hash: str) -> Optional[dict]:
        rows = self._read("SELECT username,role FROM users WHERE token_hash=? AND active=1", (token_hash,))
        return dict(rows[0]) if rows else None

    def users(self) -> list[dict]:
        return [dict(r) for r in self._read("SELECT username,role,created_at,active FROM users ORDER BY username")]

    def all_cases(self) -> list[Case]:
        return [Case.model_validate_json(r["data"]) for r in self._read("SELECT data FROM cases ORDER BY created_at")]

    def audit_entries(self, case_id: Optional[str] = None) -> list[dict]:
        sql, args = ("SELECT * FROM audit WHERE case_id=? ORDER BY seq", (case_id,)) if case_id \
            else ("SELECT * FROM audit ORDER BY seq", ())
        return [{**dict(r), "payload": json.loads(r["payload"])} for r in self._read(sql, args)]

    def verify_audit(self) -> dict:
        prev, n = GENESIS, 0
        for r in self._read("SELECT * FROM audit ORDER BY seq"):
            n += 1
            ok = (r["seq"] == n and r["prev_hash"] == prev and
                  r["hash"] == _entry_hash(r["seq"], r["ts"], r["case_id"], r["event"], r["payload"], prev))
            if not ok:
                return {"ok": False, "entries": n, "broken_at": r["seq"], "head_hash": None}
            prev = r["hash"]
        return {"ok": True, "entries": n, "broken_at": None, "head_hash": prev}
