"""A deal package on disk: property.json, loan_request.json, rent_roll.csv, t12.csv, offering_memo.md.

The rent roll and T-12 are parsed and validated here; the offering memo is broker marketing text and is only
ever handed to the model as untrusted data.
"""

from __future__ import annotations

import csv
import hashlib
import json
from dataclasses import dataclass
from datetime import date
from pathlib import Path

FILES = ("property.json", "loan_request.json", "rent_roll.csv", "t12.csv", "offering_memo.md")
PROPERTY_TYPES = ("multifamily", "office", "retail", "industrial")
T12_CATEGORIES = {
    "income": ("base_rent", "recoveries", "other_income"),
    "one_time": ("non_recurring_income",),
    "expense": ("taxes", "insurance", "utilities", "repairs", "management", "payroll", "admin"),
    "capital": ("capex",),
}
ALL_CATEGORIES = {c for v in T12_CATEGORIES.values() for c in v}


class DealError(ValueError):
    pass


@dataclass
class Lease:
    unit: str
    tenant: str
    sf: int
    status: str  # occupied | vacant
    lease_end: date | None
    monthly_rent_minor: int
    market_rent_minor: int


@dataclass
class Deal:
    id: str
    folder: Path
    property: dict
    request: dict
    rent_roll: list[Lease]
    t12: dict[str, dict[str, list[int]]]  # category -> line item -> 12 monthly amounts (minor)
    memo: str

    @property
    def kind(self) -> str:
        return self.property["type"]


def _minor(x: str) -> int:
    s = x.strip().replace(",", "").replace("$", "")
    neg = (s.startswith("(") and s.endswith(")")) or s.startswith("-")
    s = s.strip("()").lstrip("-")
    whole, _, frac = s.partition(".")
    v = int(whole or 0) * 100 + int((frac + "00")[:2])
    return -v if neg else v


def inputs_hash(folder: Path) -> str:
    h = hashlib.sha256()
    for name in FILES:
        h.update(name.encode() + b"\0" + (folder / name).read_bytes() + b"\0")
    return h.hexdigest()


def load(folder: str | Path) -> Deal:
    f = Path(folder)
    missing = [n for n in FILES if not (f / n).exists()]
    if missing:
        raise DealError(f"{f.name}: missing {', '.join(missing)}")
    prop = json.loads((f / "property.json").read_text(encoding="utf-8"))
    req = json.loads((f / "loan_request.json").read_text(encoding="utf-8"))
    if prop.get("type") not in PROPERTY_TYPES:
        raise DealError(f"property type must be one of {PROPERTY_TYPES}")
    for k in ("amount", "rate", "amort_years", "term_years"):
        if k not in req:
            raise DealError(f"loan_request.json needs {k}")
    leases = []
    with (f / "rent_roll.csv").open(encoding="utf-8", newline="") as fh:
        for n, r in enumerate(csv.DictReader(fh), 2):
            status = r["status"].strip().lower()
            if status not in ("occupied", "vacant"):
                raise DealError(f"rent_roll.csv line {n}: status must be occupied or vacant")
            leases.append(
                Lease(
                    r["unit"].strip(),
                    r.get("tenant", "").strip() or ("Vacant" if status == "vacant" else "Unknown"),
                    int(r["sf"] or 0),
                    status,
                    date.fromisoformat(r["lease_end"]) if r.get("lease_end") else None,
                    _minor(r["monthly_rent"] or "0") if status == "occupied" else 0,
                    _minor(r["market_rent"] or "0"),
                )
            )
    t12: dict[str, dict[str, list[int]]] = {}
    with (f / "t12.csv").open(encoding="utf-8", newline="") as fh:
        for n, r in enumerate(csv.DictReader(fh), 2):
            cat = r["category"].strip()
            if cat not in ALL_CATEGORIES:
                raise DealError(f"t12.csv line {n}: unknown category {cat!r}")
            months = [_minor(r[f"m{i}"] or "0") for i in range(1, 13)]
            t12.setdefault(cat, {})[r["line_item"].strip()] = months
    return Deal(f.name, f, prop, req, leases, t12, (f / "offering_memo.md").read_text(encoding="utf-8"))
