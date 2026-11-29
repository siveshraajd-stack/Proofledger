"""Versioned, per-organisation policy configuration (Phase 3.2).

A Config holds numeric tolerances, the block/warn policy per finding code, unit-of-measure
tables and an optional HSN -> GST-rate table. It is loaded from JSON or YAML, hashed, and its
id (`version:hash8`) is stored on every case and in the audit log so a decision can always be
tied to the exact rules that produced it.

Some codes can never be downgraded to a warning: they are the trust-boundary findings.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Optional

# Findings that always block payment, whatever the policy file says.
PROTECTED_BLOCKING = frozenset({
    "UNGROUNDED_VALUE", "UNPARSEABLE_VALUE", "INSTRUCTIONS_FOUND", "BANK_DETAILS_CHANGED",
    "VENDOR_BLOCKED", "DUPLICATE_INVOICE", "TAX_MATH", "MISSING_EVIDENCE", "UNSUPPORTED_MULTIPLE",
    "LOW_OCR_CONFIDENCE",
})

DEFAULT_UOM_ALIASES = {
    "pcs": "pcs", "pc": "pcs", "nos": "pcs", "no": "pcs", "piece": "pcs", "pieces": "pcs", "unit": "pcs",
    "units": "pcs", "kg": "kg", "kgs": "kg", "kilogram": "kg", "box": "box", "boxes": "box",
    "ltr": "ltr", "l": "ltr", "litre": "ltr", "liter": "ltr", "mtr": "mtr", "m": "mtr", "meter": "mtr",
}


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Config:
    version: str = "default-1"
    tol_money: Decimal = Decimal("0.05")   # line / header consistency
    tol_tax: Decimal = Decimal("1.00")     # rounding tolerance on tax and totals
    tol_rate: Decimal = Decimal("0.01")
    max_round_off: Decimal = Decimal("1.00")
    min_hsn_digits: int = 4                # see engine: Notification 78/2020-CT (VERIFY current value)
    policy: dict = field(default_factory=dict)            # code -> "block" | "warn"
    uom_aliases: dict = field(default_factory=lambda: dict(DEFAULT_UOM_ALIASES))
    uom_conversions: dict = field(default_factory=dict)   # "box>pcs": Decimal factor (1 box = n pcs)
    hsn_rates: dict = field(default_factory=dict)         # HSN prefix -> expected GST rate (%)
    ocr_min_confidence: float = 0.85
    content_hash: str = ""

    @property
    def config_id(self) -> str:
        return f"{self.version}:{self.content_hash[:8]}" if self.content_hash else self.version

    def blocks(self, code: str, default: bool) -> bool:
        """Apply the policy to a finding's default blocking flag."""
        if code in PROTECTED_BLOCKING:
            return True
        p = self.policy.get(code)
        if p == "block":
            return True
        if p == "warn":
            return False
        return default

    def normalize_unit(self, unit: Optional[str]) -> Optional[str]:
        if not unit:
            return None
        u = unit.strip().lower().rstrip(".")
        return self.uom_aliases.get(u, u)

    def hsn_rate(self, hsn: Optional[str]) -> Optional[Decimal]:
        if not hsn:
            return None
        for n in range(len(hsn), 1, -1):
            if hsn[:n] in self.hsn_rates:
                return self.hsn_rates[hsn[:n]]
        return None


def _dec(v, name: str) -> Decimal:
    try:
        d = Decimal(str(v))
    except Exception:
        raise ConfigError(f"{name}: '{v}' is not a number")
    if not d.is_finite() or d < 0:
        raise ConfigError(f"{name}: must be a non-negative number")
    return d


def config_from_dict(d: dict) -> Config:
    if not isinstance(d, dict):
        raise ConfigError("config must be an object")
    known = {"version", "tolerances", "policy", "uom_aliases", "uom_conversions", "hsn_rates",
             "min_hsn_digits", "ocr_min_confidence"}
    extra = set(d) - known
    if extra:
        raise ConfigError(f"unknown config keys: {sorted(extra)}")
    kw: dict = {"version": str(d.get("version", "custom-1"))[:40]}
    tol = d.get("tolerances", {})
    for key, attr in (("money", "tol_money"), ("tax", "tol_tax"), ("rate", "tol_rate"), ("round_off", "max_round_off")):
        if key in tol:
            kw[attr] = _dec(tol[key], f"tolerances.{key}")
    unknown_tol = set(tol) - {"money", "tax", "rate", "round_off"}
    if unknown_tol:
        raise ConfigError(f"unknown tolerances: {sorted(unknown_tol)}")
    pol = d.get("policy", {})
    for code, val in pol.items():
        if val not in ("block", "warn"):
            raise ConfigError(f"policy.{code}: must be 'block' or 'warn'")
        if val == "warn" and code in PROTECTED_BLOCKING:
            raise ConfigError(f"policy.{code}: this finding can never be downgraded to a warning")
    kw["policy"] = dict(pol)
    if "uom_aliases" in d:
        kw["uom_aliases"] = {**DEFAULT_UOM_ALIASES, **{str(k).lower(): str(v).lower() for k, v in d["uom_aliases"].items()}}
    conv = {}
    for k, v in d.get("uom_conversions", {}).items():
        if ">" not in k:
            raise ConfigError(f"uom_conversions.{k}: key must look like 'box>pcs'")
        f = _dec(v, f"uom_conversions.{k}")
        if f == 0:
            raise ConfigError(f"uom_conversions.{k}: factor must be > 0")
        conv[k.lower().replace(" ", "")] = f
    kw["uom_conversions"] = conv
    kw["hsn_rates"] = {str(k): _dec(v, f"hsn_rates.{k}") for k, v in d.get("hsn_rates", {}).items()}
    if "min_hsn_digits" in d:
        if d["min_hsn_digits"] not in (0, 2, 4, 6, 8):
            raise ConfigError("min_hsn_digits must be one of 0, 2, 4, 6, 8")
        kw["min_hsn_digits"] = int(d["min_hsn_digits"])
    if "ocr_min_confidence" in d:
        c = float(d["ocr_min_confidence"])
        if not 0 <= c <= 1:
            raise ConfigError("ocr_min_confidence must be between 0 and 1")
        kw["ocr_min_confidence"] = c
    canon = json.dumps(d, sort_keys=True, default=str, separators=(",", ":"))
    kw["content_hash"] = hashlib.sha256(canon.encode()).hexdigest()
    return Config(**kw)


def load_config(path: str | Path) -> Config:
    p = Path(path)
    raw = p.read_text(encoding="utf-8")
    if p.suffix.lower() in (".yaml", ".yml"):
        try:
            import yaml
        except ImportError:  # pragma: no cover
            raise ConfigError("PyYAML is required for YAML configs (pip install pyyaml)")
        data = yaml.safe_load(raw)
    else:
        data = json.loads(raw)
    return config_from_dict(data or {})


DEFAULT_CONFIG = Config()
