"""Credit memo rendering: every table comes from the engine; the agent supplies the narrative and risk comments."""

from __future__ import annotations

from datetime import date

from .deal import Deal
from .policy import money, pctf, ratepct, ratio

LABELS = {"approve": "APPROVE", "approve_reduced": "APPROVE AT A REDUCED AMOUNT", "decline": "DECLINE"}


def render(
    deal: Deal,
    as_of: date,
    a: dict,
    rec: str,
    amount_minor: int,
    summary: str,
    risks: list[dict],
    claims: list[dict],
) -> str:
    p, req, rr, t, uw, sz = (
        deal.property,
        deal.request,
        a["rent_roll"],
        a["t12"],
        a["underwriting"],
        a["sizing"],
    )
    lines = [
        f"# Credit memo: {p['name']}",
        "",
        f"Deal {deal.id} · {p['type']} · {p['address']} · prepared {as_of.isoformat()}",
        "",
        f"**Recommendation: {LABELS[rec]}**" + (f" — {money(amount_minor)}" if rec != "decline" else ""),
        "",
        "## Summary",
        "",
        summary.strip(),
        "",
        "## Request",
        "",
        "| Item | Value |",
        "|---|---|",
        f"| Borrower / sponsor | {req.get('sponsor', '-')} |",
        f"| Purpose | {req.get('purpose', '-')} |",
        f"| Requested amount | {money(sz['requested_minor'])} |",
        f"| Rate / amortization / term | {ratepct(sz['rate'])} / {sz['amort_years']} yrs / {req['term_years']} yrs |",
        f"| Appraised value | {money(sz['appraised_value_minor'])} |",
        "",
        "## Rent roll",
        "",
        "| Metric | Value |",
        "|---|---|",
        f"| Physical occupancy | {pctf(rr['physical_occupancy'])} |",
        f"| Economic occupancy | {pctf(rr['economic_occupancy'])} |",
        f"| In-place rent | {money(rr['in_place_rent_minor'])} |",
        f"| Gross potential rent | {money(rr['gross_potential_rent_minor'])} |",
        f"| Mark-to-market | {pctf(rr['mark_to_market'])} |",
    ]
    if "top_tenant" in rr:
        lines += [
            f"| Top tenant | {rr['top_tenant']} ({pctf(rr['top_tenant_share'])}, lease ends {rr['top_tenant_lease_end']}) |",
            f"| WALT | {rr['walt_years']} years |",
            f"| Rent expiring within 24 months | {pctf(rr['rollover_24m_share'])} |",
        ]
    lines += [
        "",
        "## Operating history and underwriting",
        "",
        "| Line | T-12 | Underwritten |",
        "|---|---:|---:|",
        f"| Gross potential rent | | {money(uw['gross_potential_rent_minor'])} |",
        f"| Vacancy and credit loss ({pctf(uw['vacancy_rate'])}) | | {money(-uw['vacancy_minor'])} |",
        f"| Effective gross income | {money(t['effective_gross_income_minor'])} | {money(uw['effective_gross_income_minor'])} |",
        f"| Operating expenses | {money(t['operating_expenses_minor'])} | {money(uw['operating_expenses_minor'])} |",
        f"| Net operating income | {money(t['noi_minor'])} | {money(uw['noi_minor'])} |",
        f"| Reserves (replacement + TI/LC) | | {money(uw['replacement_reserve_minor'] + uw['tilc_reserve_minor'])} |",
        f"| Net cash flow | | {money(uw['net_cash_flow_minor'])} |",
        "",
        f"Excluded from underwriting: non-recurring income {money(uw['excluded_non_recurring_minor'])}, "
        f"capital expenditure {money(uw['excluded_capex_minor'])}. Seller-reported NOI {money(t['noi_as_reported_minor'])}.",
        "",
        "## Sizing",
        "",
        "| Test | Requested loan | Standard | Max loan |",
        "|---|---:|---:|---:|",
        f"| DSCR (on NCF) | {ratio(sz['dscr'])} | ≥ 1.25x | {money(sz['max_loan_by_dscr_minor'])} |",
        f"| LTV | {pctf(sz['ltv'])} | ≤ 65.0% | {money(sz['max_loan_by_ltv_minor'])} |",
        f"| Debt yield | {pctf(sz['debt_yield'])} | ≥ 9.0% | {money(sz['max_loan_by_debt_yield_minor'])} |",
        "",
        f"Maximum loan {money(sz['max_loan_minor'])} ({sz['binding_constraint']} binds). Annual debt service on the "
        f"request {money(sz['annual_debt_service_minor'])}. Stress: DSCR {ratio(sz['stress_dscr_rate_up'])} with "
        f"rates +100 bp, {ratio(sz['stress_dscr_noi_down'])} with NCF −10%.",
        "",
        "## Broker claims checked",
        "",
    ]
    if claims:
        lines += ["| Claim | Broker | Underwritten | Variance | Material |", "|---|---:|---:|---:|---|"]
        lines += [
            f"| {c['metric']} | {c['claimed']} | {c['underwritten']} | {c['variance']} | "
            f"{'yes' if c['material'] else 'no'} |"
            for c in claims
        ]
    else:
        lines.append("No quantitative claims in the offering memo.")
    lines += ["", "## Risks and mitigants", ""]
    lines += [f"- **{r['code']}** ({r['severity']}): {r['comment']}" for r in risks] or ["- None identified."]
    lines += [
        "",
        "---",
        "Figures in this memo are computed by the underwriting engine from the rent roll, T-12 and "
        "loan request. Narrative by the underwriting agent; subject to credit officer approval.",
        "",
    ]
    return "\n".join(lines)
