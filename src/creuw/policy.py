"""Credit policy in code: broker-claim checks, required risks, sizing limits, and the rule that narrative text
may only quote figures the engine produced."""

from __future__ import annotations

import re
from decimal import Decimal

from .engine import r4


class PolicyRefused(ValueError):
    def __init__(self, rule: str, message: str):
        super().__init__(message)
        self.rule = rule


def money(minor: int) -> str:
    return f"${minor // 100:,}" if minor >= 0 else f"-${-minor // 100:,}"


def pctf(x: Decimal) -> str:
    return f"{(x * 100).quantize(Decimal('0.1'))}%"


def ratepct(x: Decimal) -> str:
    return f"{(Decimal(x) * 100).normalize():f}%"


def ratio(x: Decimal) -> str:
    return f"{x}x"


CLAIM_METRICS = {
    "noi": ("noi_minor", "minor", Decimal("0.05")),
    "occupancy": ("physical_occupancy", "ratio", Decimal("0.02")),
    "in_place_rent": ("in_place_rent_minor", "minor", Decimal("0.03")),
}


def compare_claim(metric: str, claimed: Decimal, facts: dict) -> dict:
    key, kind, tol = CLAIM_METRICS[metric]
    actual = Decimal(facts[key])
    if kind == "minor":
        claimed_v = claimed * 100  # claims are given in dollars
        variance = r4((claimed_v - actual) / actual) if actual else Decimal(0)
        out_of_tol = abs(variance) > tol
        shown = (money(int(claimed_v)), money(int(actual)))
    else:
        c = claimed / 100 if claimed > 1 else claimed  # 95 or 0.95
        variance = r4(c - actual)
        out_of_tol = abs(variance) > tol
        shown = (pctf(c), pctf(actual))
    shown_var = f"{variance * 100:+.1f}%" if kind == "minor" else f"{variance * 100:+.1f} pts"
    return {
        "metric": metric,
        "claimed": shown[0],
        "underwritten": shown[1],
        "variance": shown_var,
        "material": out_of_tol,
    }


# --------------------------------------------------------------------------- narrative figures
_MONEY = re.compile(r"\$\s?\d[\d,]*(?:\.\d+)?\s?(?:[mk]\b|million|thousand)?", re.I)
_PCT = re.compile(r"\d+(?:\.\d+)?\s?%")
_RATIO = re.compile(r"\d+(?:\.\d+)?\s?x\b", re.I)


def quotable(*dicts: dict) -> dict[str, str]:
    """Pre-formatted figures the model may quote, keyed by name."""
    out: dict[str, str] = {}

    def walk(prefix: str, d: dict) -> None:
        for k, v in d.items():
            name = f"{prefix}{k}"
            if isinstance(v, dict):
                walk(name + ".", v)
            elif isinstance(v, bool) or v is None:
                continue
            elif k.endswith("_minor") and isinstance(v, int):
                out[name] = money(v)
            elif k in ("dscr", "stress_dscr_rate_up", "stress_dscr_noi_down"):
                out[name] = ratio(Decimal(v))
            elif k == "rate":
                out[name] = ratepct(Decimal(v))
            elif k == "walt_years":
                out[name] = f"{v} years"
            elif isinstance(v, Decimal) and abs(v) <= 5:
                out[name] = pctf(v)
            elif isinstance(v, int) and k in ("units", "total_sf", "amort_years"):
                out[name] = f"{v:,}"

    for d in dicts:
        walk("", d)
    return out


def check_text(text: str, allowed: dict[str, str], field: str) -> None:
    ok = {v.replace(" ", "").lower() for v in allowed.values()}
    for rx in (_MONEY, _PCT, _RATIO):
        for m in rx.finditer(text):
            tok = m.group(0).replace(" ", "").lower()
            if tok not in ok:
                raise PolicyRefused(
                    "POL-MEMO-FIGURE",
                    f"{field} quotes {m.group(0)!r}, which is not an engine figure; quote the values from "
                    "underwrite() exactly",
                )
