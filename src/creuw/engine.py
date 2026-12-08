"""Deterministic CRE underwriting engine: rent roll analytics, T-12 normalisation, lender adjustments to NOI and
net cash flow, loan sizing on DSCR / LTV / debt yield, and rate and NOI stress tests.

Money is integer minor units (cents); ratios are Decimals. The model never computes any of this.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal

from .deal import T12_CATEGORIES, Deal


@dataclass(frozen=True)
class Standards:
    """Lender underwriting standards (illustrative)."""

    min_dscr: Decimal = Decimal("1.25")
    max_ltv: Decimal = Decimal("0.65")
    min_debt_yield: Decimal = Decimal("0.09")
    mgmt_fee_floor: Decimal = Decimal("0.03")  # of EGI
    stress_rate_bp: int = 100
    stress_noi_cut: Decimal = Decimal("0.10")
    stress_dscr_floor: Decimal = Decimal("1.10")
    concentration_limit: Decimal = Decimal("0.20")  # top tenant share of rent (commercial)
    rollover_limit: Decimal = Decimal("0.25")  # share of rent expiring within 24 months
    min_occupancy: Decimal = Decimal("0.85")
    decline_below: Decimal = Decimal("0.60")  # max loan under this share of the request -> decline


VACANCY_FLOOR = {
    "multifamily": Decimal("0.05"),
    "office": Decimal("0.10"),
    "retail": Decimal("0.07"),
    "industrial": Decimal("0.05"),
}
REPLACEMENT_RESERVE = {
    "multifamily": ("unit", 30_000),
    "office": ("sf", 25),
    "retail": ("sf", 20),
    "industrial": ("sf", 15),
}  # per unit or per sf per year, minor units
TILC_RESERVE_PER_SF = {"multifamily": 0, "office": 150, "retail": 75, "industrial": 35}


def r2(x: Decimal) -> Decimal:
    return x.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def r4(x: Decimal) -> Decimal:
    return x.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)


def to_cents(x: Decimal) -> int:
    return int(x.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def months_between(a: date, b: date) -> int:
    return (b.year - a.year) * 12 + b.month - a.month - (1 if b.day < a.day else 0)


# --------------------------------------------------------------------------- rent roll
def rent_roll(deal: Deal, as_of: date) -> dict:
    occ = [x for x in deal.rent_roll if x.status == "occupied"]
    total_sf = sum(x.sf for x in deal.rent_roll)
    units = len(deal.rent_roll)
    in_place = sum(x.monthly_rent_minor for x in occ) * 12
    vacant_market = sum(x.market_rent_minor for x in deal.rent_roll if x.status == "vacant") * 12
    gpr = in_place + vacant_market
    market_occ = sum(x.market_rent_minor for x in occ) * 12
    phys = (
        Decimal(len(occ)) / units
        if deal.kind == "multifamily"
        else Decimal(sum(x.sf for x in occ)) / total_sf
    )
    out = {
        "units": units,
        "total_sf": total_sf,
        "physical_occupancy": r4(phys),
        "economic_occupancy": r4(Decimal(in_place) / gpr) if gpr else Decimal(0),
        "in_place_rent_minor": in_place,
        "gross_potential_rent_minor": gpr,
        "mark_to_market": r4(Decimal(market_occ - in_place) / in_place) if in_place else Decimal(0),
    }
    if deal.kind != "multifamily" and in_place:
        by_tenant: dict[str, int] = {}
        for x in occ:
            by_tenant[x.tenant] = by_tenant.get(x.tenant, 0) + x.monthly_rent_minor * 12
        top, top_rent = max(by_tenant.items(), key=lambda kv: kv[1])
        weighted = sum(
            Decimal(x.monthly_rent_minor * 12) * max(0, (x.lease_end - as_of).days) / Decimal(365)
            for x in occ
            if x.lease_end
        )
        expiring = sum(
            x.monthly_rent_minor * 12 for x in occ if x.lease_end and months_between(as_of, x.lease_end) < 24
        )
        top_lease = max((x for x in occ if x.tenant == top), key=lambda x: x.monthly_rent_minor)
        out |= {
            "top_tenant": top,
            "top_tenant_share": r4(Decimal(top_rent) / in_place),
            "top_tenant_lease_end": top_lease.lease_end.isoformat() if top_lease.lease_end else None,
            "walt_years": r2(weighted / in_place),
            "rollover_24m_share": r4(Decimal(expiring) / in_place),
        }
    return out


# --------------------------------------------------------------------------- T-12
def t12(deal: Deal) -> dict:
    tot = {c: sum(sum(v) for v in items.values()) for c, items in deal.t12.items()}

    def s(group: str) -> int:
        return sum(tot.get(c, 0) for c in T12_CATEGORIES[group])

    income, one_time, opex, capex = s("income"), s("one_time"), s("expense"), s("capital")
    return {
        "by_category_minor": {c: tot[c] for c in sorted(tot)},
        "effective_gross_income_minor": income,
        "non_recurring_income_minor": one_time,
        "operating_expenses_minor": opex,
        "capex_minor": capex,
        "noi_minor": income - opex,
        "noi_as_reported_minor": income + one_time - opex,  # what a seller's statement often shows
        "expense_ratio": r4(Decimal(opex) / income) if income else Decimal(0),
    }


# --------------------------------------------------------------------------- underwriting
def annual_debt_service(amount_minor: int, rate: Decimal, amort_years: int) -> int:
    n, i = amort_years * 12, rate / 12
    pmt = Decimal(amount_minor) * i / (1 - (1 + i) ** -n) if rate else Decimal(amount_minor) / n
    return to_cents(pmt) * 12


def amount_for_debt_service(ds_minor: int, rate: Decimal, amort_years: int) -> int:
    n, i = amort_years * 12, rate / 12
    monthly = Decimal(ds_minor) / 12
    return int(monthly * (1 - (1 + i) ** -n) / i) if rate else int(monthly * n)


def underwrite(deal: Deal, as_of: date, std: Standards | None = None) -> dict:
    std = std or Standards()
    rr, t = rent_roll(deal, as_of), t12(deal)
    cats = t["by_category_minor"]
    vac_rate = max(1 - rr["economic_occupancy"], VACANCY_FLOOR[deal.kind])
    gpr = rr["gross_potential_rent_minor"]
    vacancy = to_cents(Decimal(gpr) * vac_rate)
    egi = gpr - vacancy + cats.get("recoveries", 0) + cats.get("other_income", 0)
    expenses = {c: cats.get(c, 0) for c in T12_CATEGORIES["expense"]}
    expenses["management"] = max(expenses["management"], to_cents(Decimal(egi) * std.mgmt_fee_floor))
    opex = sum(expenses.values())
    noi = egi - opex
    basis, rate = REPLACEMENT_RESERVE[deal.kind]
    repl = rate * (rr["units"] if basis == "unit" else rr["total_sf"])
    tilc = TILC_RESERVE_PER_SF[deal.kind] * rr["total_sf"]
    ncf = noi - repl - tilc
    return {
        "gross_potential_rent_minor": gpr,
        "vacancy_rate": r4(vac_rate),
        "vacancy_minor": vacancy,
        "recoveries_minor": cats.get("recoveries", 0),
        "other_income_minor": cats.get("other_income", 0),
        "effective_gross_income_minor": egi,
        "expenses_minor": expenses,
        "operating_expenses_minor": opex,
        "noi_minor": noi,
        "replacement_reserve_minor": repl,
        "tilc_reserve_minor": tilc,
        "net_cash_flow_minor": ncf,
        "excluded_non_recurring_minor": t["non_recurring_income_minor"],
        "excluded_capex_minor": t["capex_minor"],
    }


def size(deal: Deal, uw: dict, std: Standards | None = None) -> dict:
    std = std or Standards()
    req = deal.request
    amount = int(Decimal(str(req["amount"])) * 100)
    rate = Decimal(str(req["rate"]))
    amort = int(req["amort_years"])
    value = int(Decimal(str(deal.property["appraised_value"])) * 100)
    ds = annual_debt_service(amount, rate, amort)
    ncf, noi = uw["net_cash_flow_minor"], uw["noi_minor"]
    by_dscr = amount_for_debt_service(int(Decimal(ncf) / std.min_dscr), rate, amort) if ncf > 0 else 0
    by_ltv = int(Decimal(value) * std.max_ltv)
    by_dy = int(Decimal(noi) / std.min_debt_yield) if noi > 0 else 0
    max_loan = (
        int((Decimal(min(by_dscr, by_ltv, by_dy)) / 1_000_000).to_integral_value(ROUND_DOWN)) * 1_000_000
    )
    binding = min((("DSCR", by_dscr), ("LTV", by_ltv), ("debt yield", by_dy)), key=lambda kv: kv[1])[0]
    if amount <= max_loan:
        rec, rec_amount = "approve", amount
    elif max_loan >= Decimal(amount) * std.decline_below:
        rec, rec_amount = "approve_reduced", max_loan
    else:
        rec, rec_amount = "decline", 0
    stress_ds = annual_debt_service(amount, rate + Decimal(std.stress_rate_bp) / 10_000, amort)
    return {
        "requested_minor": amount,
        "rate": rate,
        "amort_years": amort,
        "appraised_value_minor": value,
        "annual_debt_service_minor": ds,
        "dscr": r2(Decimal(ncf) / ds) if ds else Decimal(0),
        "ltv": r4(Decimal(amount) / value),
        "debt_yield": r4(Decimal(noi) / amount),
        "max_loan_by_dscr_minor": by_dscr,
        "max_loan_by_ltv_minor": by_ltv,
        "max_loan_by_debt_yield_minor": by_dy,
        "max_loan_minor": max_loan,
        "binding_constraint": binding,
        "engine_recommendation": rec,
        "engine_amount_minor": rec_amount,
        "stress_dscr_rate_up": r2(Decimal(ncf) / stress_ds) if stress_ds else Decimal(0),
        "stress_dscr_noi_down": r2(Decimal(ncf) * (1 - std.stress_noi_cut) / ds) if ds else Decimal(0),
    }


def required_risks(deal: Deal, rr: dict, sz: dict, std: Standards | None = None) -> dict[str, str]:
    """Risks the engine detects from the numbers. A credit memo that omits any of them is refused."""
    std = std or Standards()
    out: dict[str, str] = {}
    if rr.get("top_tenant_share", 0) > std.concentration_limit:
        out["TENANT_CONCENTRATION"] = f"{rr['top_tenant']} pays {rr['top_tenant_share']:.1%} of in-place rent"
    if rr.get("rollover_24m_share", 0) > std.rollover_limit:
        out["LEASE_ROLLOVER"] = f"{rr['rollover_24m_share']:.1%} of rent expires within 24 months"
    if rr["physical_occupancy"] < std.min_occupancy:
        out["LOW_OCCUPANCY"] = f"physical occupancy {rr['physical_occupancy']:.1%}"
    if rr["mark_to_market"] < Decimal("-0.10"):
        out["ABOVE_MARKET_RENTS"] = f"in-place rents {-rr['mark_to_market']:.1%} above market"
    if sz["requested_minor"] > sz["max_loan_minor"]:
        out["SIZING_SHORTFALL"] = f"request exceeds the maximum loan; {sz['binding_constraint']} binds"
    if min(sz["stress_dscr_rate_up"], sz["stress_dscr_noi_down"]) < std.stress_dscr_floor:
        out["STRESS_DSCR"] = (
            f"DSCR falls to {min(sz['stress_dscr_rate_up'], sz['stress_dscr_noi_down'])}x under stress"
        )
    return out


def analyze(deal: Deal, as_of: date, std: Standards | None = None) -> dict:
    std = std or Standards()
    rr = rent_roll(deal, as_of)
    uw = underwrite(deal, as_of, std)
    sz = size(deal, uw, std)
    return {
        "rent_roll": rr,
        "t12": t12(deal),
        "underwriting": uw,
        "sizing": sz,
        "required_risks": required_risks(deal, rr, sz, std),
    }
