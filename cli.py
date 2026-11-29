"""Command line: `proofledger serve` and `proofledger analyze <folder>`."""
from __future__ import annotations

import argparse
import sys
import tempfile
from pathlib import Path

from .extract import IngestError


def _money(v) -> str:
    return "-" if v is None else f"Rs {v}"


def cmd_analyze(args) -> int:
    from .service import Service

    folder = Path(args.folder)
    files = sorted(p for p in folder.iterdir() if p.suffix.lower() in (".txt", ".pdf", ".png", ".jpg", ".jpeg"))
    if not files:
        print(f"No .txt/.pdf/.png/.jpg files in {folder}", file=sys.stderr)
        return 2
    with tempfile.TemporaryDirectory() as tmp:
        svc = Service(args.data_dir or tmp)
        try:
            case = svc.create_case(folder.name, [(p.name, p.read_bytes(), None) for p in files])
        except IngestError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        g = case.gate
        print(f"\nCase: {case.name}   Decision: {g.decision.value}")
        print(f"  invoice total {_money(g.invoice_total)} | supported {_money(g.supported_amount)} | "
              f"payable {_money(g.payable_amount)} | withheld {_money(g.withheld_amount)}")
        print(f"  {g.summary}\n")
        for f in case.findings:
            flag = "BLOCKS" if f.blocks_payment else f.severity.value
            print(f"  [{flag:8}] {f.code}: {f.title}\n             {f.explanation}")
        print()
    return 0


def cmd_serve(args) -> int:
    import os

    import uvicorn

    os.environ.setdefault("PROOFLEDGER_DATA_DIR", args.data_dir)
    print(f"ProofLedger on http://{args.host}:{args.port}  (data: {args.data_dir})")
    uvicorn.run("proofledger.api:app_factory", host=args.host, port=args.port, factory=True)
    return 0


def cmd_samples(args) -> int:
    from .samplegen import write_samples

    write_samples(Path(args.out))
    print(f"Sample documents written to {args.out}")
    return 0


def cmd_eval(args) -> int:
    import json

    from . import evalkit, ocr

    with_ocr = not args.no_ocr
    if with_ocr and not ocr.available():
        print("OCR extras not installed: scanned-document cases are skipped (pip install 'proofledger[ocr]').", file=sys.stderr)
        with_ocr = False
    res = evalkit.run_eval(args.n, args.seed, with_ocr, progress=lambda i, n: print(f"\r{i}/{n}", end="", file=sys.stderr))
    print(file=sys.stderr)
    print(evalkit.results_table(res))
    if res["false_pay_detail"]:
        print("\nFALSE PAYS:", json.dumps(res["false_pay_detail"], indent=1))
    if res["misses"]:
        print("\nDecision misses (first 40):")
        for m in res["misses"]:
            print(f"  {m['id']}: expected {m['exp_gate']} {m['exp_payable']}, got {m['gate']} {m['payable']} {m['codes']}")
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text(json.dumps(res, indent=1), encoding="utf-8")
    if args.write_readme:
        ok = evalkit.write_readme(res, Path(args.write_readme))
        print(f"\nREADME {'updated' if ok else 'has no EVAL markers'}: {args.write_readme}")
    return 1 if res["false_pay_cases"] and args.fail_on_false_pay else 0


def cmd_anchor(args) -> int:
    import json

    from .service import Service

    svc = Service(args.data_dir)
    if args.verify:
        res = svc.verify_anchor(json.loads(Path(args.verify).read_text()))
        print(json.dumps(res))
        return 0 if res["ok"] else 1
    a = svc.anchor()
    if args.out:
        Path(args.out).write_text(json.dumps(a, indent=1))
    print(json.dumps(a))
    return 0 if a["ok"] else 1


def cmd_user(args) -> int:
    from .service import Service

    svc = Service(args.data_dir)
    if args.action == "add":
        print(f"token for {args.username} ({args.role}); store it now, it is not shown again:\n{svc.create_user(args.username, args.role)}")
    else:
        for u in svc.store.users():
            print(u)
    return 0


def cmd_config(args) -> int:
    from .config import ConfigError, load_config

    try:
        c = load_config(args.path)
    except (ConfigError, OSError, ValueError) as exc:
        print(f"invalid config: {exc}", file=sys.stderr)
        return 2
    print(f"ok: {c.config_id}")
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="proofledger")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve", help="run the web app + API")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8000)
    s.add_argument("--data-dir", default="./data")
    s.set_defaults(fn=cmd_serve)
    a = sub.add_parser("analyze", help="analyze a folder of documents and print the result")
    a.add_argument("folder")
    a.add_argument("--data-dir", default=None, help="persist to this dir (default: temporary)")
    a.set_defaults(fn=cmd_analyze)
    g = sub.add_parser("samples", help="(re)generate the synthetic sample documents")
    g.add_argument("--out", default="samples")
    g.set_defaults(fn=cmd_samples)
    e = sub.add_parser("eval", help="run the synthetic evaluation harness")
    e.add_argument("-n", type=int, default=130)
    e.add_argument("--seed", type=int, default=7)
    e.add_argument("--no-ocr", action="store_true", help="skip the (slow) scanned-document cases")
    e.add_argument("--out", default="eval/results.json")
    e.add_argument("--write-readme", default=None, help="path of a README containing EVAL:START/END markers")
    e.add_argument("--fail-on-false-pay", action="store_true")
    e.set_defaults(fn=cmd_eval)
    an = sub.add_parser("anchor", help="print/store the audit chain head, or verify against a stored anchor")
    an.add_argument("--data-dir", default="./data")
    an.add_argument("--out", default=None)
    an.add_argument("--verify", default=None, help="anchor JSON file to verify against")
    an.set_defaults(fn=cmd_anchor)
    us = sub.add_parser("user", help="manage API users (roles: clerk, approver, admin)")
    us.add_argument("action", choices=["add", "list"])
    us.add_argument("username", nargs="?")
    us.add_argument("role", nargs="?", default="clerk")
    us.add_argument("--data-dir", default="./data")
    us.set_defaults(fn=cmd_user)
    cf = sub.add_parser("check-config", help="validate an organisation config (JSON/YAML)")
    cf.add_argument("path")
    cf.set_defaults(fn=cmd_config)
    args = p.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    raise SystemExit(main())
