import pytest
from aaoifi_screener import FinancialSnapshot, Status, screen, purification_amount, load_csv


def snap(**kw):
    base = dict(symbol="X", sector="Technology", industry="Software", market_cap=100.0,
                interest_bearing_debt=10.0, cash_and_interest_securities=10.0,
                total_revenue=100.0, impermissible_revenue=1.0)
    base.update(kw)
    return FinancialSnapshot(**base)


def test_clean_company_is_compliant():
    r = screen(snap())
    assert r.status == Status.COMPLIANT
    assert r.debt_ratio == pytest.approx(0.10)


@pytest.mark.parametrize("field,value", [
    ("interest_bearing_debt", 30.0),   # exactly 30% -> fails (must be below)
    ("interest_bearing_debt", 45.0),
    ("cash_and_interest_securities", 31.0),
    ("impermissible_revenue", 5.0),    # exactly 5% -> fails
])
def test_ratio_breach_is_not_compliant(field, value):
    assert screen(snap(**{field: value})).status == Status.NOT_COMPLIANT


@pytest.mark.parametrize("industry", ["Banks - Regional", "Beverages - Brewers", "Gambling", "Tobacco"])
def test_prohibited_business(industry):
    r = screen(snap(industry=industry))
    assert r.status == Status.NOT_COMPLIANT
    assert r.business_screen == "FAIL"


def test_non_alcoholic_beverages_not_flagged():
    r = screen(snap(sector="Consumer Defensive", industry="Beverages - Non-Alcoholic"))
    assert r.business_screen == "PASS"
    assert r.status == Status.COMPLIANT
    assert screen(snap(industry="Beverages - Wineries & Distilleries")).business_screen == "FAIL"


def test_missing_data_never_compliant():
    assert screen(snap(interest_bearing_debt=None)).status == Status.NEEDS_REVIEW
    assert screen(snap(market_cap=0)).status == Status.NEEDS_REVIEW
    assert screen(snap(sector="", industry="")).status == Status.NEEDS_REVIEW


def test_missing_data_but_hard_fail_still_fails():
    r = screen(snap(interest_bearing_debt=None, industry="Casinos"))
    assert r.status == Status.NOT_COMPLIANT


def test_mixed_sector_needs_review_and_override():
    assert screen(snap(industry="Lodging")).status == Status.NEEDS_REVIEW
    assert screen(snap(industry="Lodging", manual_business_override="PASS")).status == Status.COMPLIANT
    assert screen(snap(manual_business_override="FAIL")).status == Status.NOT_COMPLIANT


def test_near_limit_warning():
    r = screen(snap(interest_bearing_debt=27.0))
    assert r.status == Status.COMPLIANT
    assert any("close to 30%" in w for w in r.warnings)


def test_partial_impermissible_flagged():
    r = screen(snap(impermissible_is_partial=True))
    assert any("interest income only" in w for w in r.warnings)


def test_purification():
    r = screen(snap(impermissible_revenue=2.0))   # 2% impure
    assert purification_amount(1000.0, r) == 20.0


def test_sample_csv_expected_statuses():
    results = {s.symbol: screen(s).status for s in load_csv(str(__import__("pathlib").Path(__file__).with_name("sample_companies.csv")))}
    assert results == {
        "DEMO1": Status.COMPLIANT, "DEMO2": Status.NOT_COMPLIANT, "DEMO3": Status.NOT_COMPLIANT,
        "DEMO4": Status.NOT_COMPLIANT, "DEMO5": Status.NOT_COMPLIANT, "DEMO6": Status.COMPLIANT,
        "DEMO7": Status.NEEDS_REVIEW, "DEMO8": Status.NEEDS_REVIEW, "DEMO9": Status.COMPLIANT,
    }


def test_manual_exclusion_list_fails_business_screen():
    from aaoifi_screener import EXCLUSIONS
    assert "HRL" in EXCLUSIONS
    r = screen(snap(symbol="HRL", sector="Consumer Defensive", industry="Packaged Foods"))
    assert r.status == Status.NOT_COMPLIANT
    assert r.business_screen == "FAIL" and "pork" in r.business_reason.lower()
