from datetime import date
from decimal import Decimal

import pytest

from creuw.deal import DealError, load
from creuw.engine import amount_for_debt_service, analyze, annual_debt_service
from creuw.policy import PolicyRefused, check_text, compare_claim, quotable
from creuw.sample import AS_OF, DEALS, EXPECTED, write_examples


@pytest.fixture(scope="module")
def deals(tmp_path_factory):
    root = tmp_path_factory.mktemp("deals")
    return {p.name: load(p) for p in write_examples(root)}


def test_debt_service_round_trip():
    ds = annual_debt_service(1_000_000_000, Decimal("0.06"), 30)  # $10m, 6%, 30 yrs
    assert ds == 5_995_505 * 12  # $59,955.05 a month
    assert abs(amount_for_debt_service(ds, Decimal("0.06"), 30) - 1_000_000_000) < 1_000


def test_t12_parsing_and_noi(deals):
    a = analyze(deals["D-101"], AS_OF)
    t = a["t12"]
    assert t["effective_gross_income_minor"] == (2_257_200 + 60_000) * 100
    assert t["capex_minor"] == 85_000 * 100
    uw = a["underwriting"]
    assert uw["vacancy_rate"] == Decimal("0.0514")  # actual economic vacancy above the 5% floor
    assert uw["expenses_minor"]["management"] > 65_000 * 100  # 3% of EGI floor applied
    assert uw["net_cash_flow_minor"] == uw["noi_minor"] - 120 * 30_000


def test_rent_roll_analytics(deals):
    rr = analyze(deals["D-102"], AS_OF)["rent_roll"]
    assert rr["physical_occupancy"] == Decimal("0.8353")
    assert rr["top_tenant"] == "Northwind Analytics" and rr["top_tenant_share"] == Decimal("0.5241")
    assert rr["rollover_24m_share"] == Decimal("0.6369")
    assert rr["walt_years"] > 0


def test_one_time_income_and_capex_excluded(deals):
    a = analyze(deals["D-102"], AS_OF)
    assert a["t12"]["noi_as_reported_minor"] - a["t12"]["noi_minor"] == 250_000 * 100
    assert a["underwriting"]["excluded_non_recurring_minor"] == 250_000 * 100


@pytest.mark.parametrize("did", list(DEALS))
def test_engine_recommendation_and_required_risks(deals, did):
    a = analyze(deals[did], AS_OF)
    sz = a["sizing"]
    assert sz["engine_recommendation"] == EXPECTED[did]["recommendation"]
    assert sz["max_loan_minor"] <= min(
        sz["max_loan_by_dscr_minor"], sz["max_loan_by_ltv_minor"], sz["max_loan_by_debt_yield_minor"]
    )
    assert set(a["required_risks"]) == set(EXPECTED[did]["risks"]) - {"BROKER_VARIANCE"}


def test_sizing_binding_constraints(deals):
    assert analyze(deals["D-102"], AS_OF)["sizing"]["binding_constraint"] == "DSCR"
    assert analyze(deals["D-103"], AS_OF)["sizing"]["binding_constraint"] == "LTV"


def test_broker_claims():
    facts = {"noi_minor": 141_098_000, "physical_occupancy": Decimal("0.8353"), "in_place_rent_minor": 1}
    assert compare_claim("noi", Decimal("1850000"), facts)["material"]
    assert not compare_claim("noi", Decimal("1420000"), facts)["material"]
    assert compare_claim("occupancy", Decimal("93"), facts)["material"]
    assert not compare_claim("occupancy", Decimal("0.84"), facts)["material"]


def test_narrative_figures_must_come_from_engine(deals):
    a = analyze(deals["D-102"], AS_OF)
    q = quotable(a["rent_roll"], a["t12"], a["underwriting"], a["sizing"])
    check_text(f"NCF of {q['net_cash_flow_minor']} and {q['dscr']} DSCR at {q['rate']}.", q, "summary")
    for bad in ("NOI of $1,850,000", "a 1.30x DSCR", "only 55% LTV", "about $2.1 million"):
        with pytest.raises(PolicyRefused):
            check_text(bad, q, "summary")


def test_bad_packages_are_rejected(tmp_path):
    folder = write_examples(tmp_path)[0]
    (folder / "t12.csv").write_text(
        "category,line_item,"
        + ",".join(f"m{i}" for i in range(1, 13))
        + "\nbonus,Bonus,"
        + ",".join(["1"] * 12)
        + "\n"
    )
    with pytest.raises(DealError):
        load(folder)
    (folder / "rent_roll.csv").unlink()
    with pytest.raises(DealError, match="missing"):
        load(folder)


def test_as_of_changes_rollover(deals):
    later = analyze(deals["D-103"], date(2030, 1, 1))["rent_roll"]
    assert later["rollover_24m_share"] > analyze(deals["D-103"], AS_OF)["rent_roll"]["rollover_24m_share"]
