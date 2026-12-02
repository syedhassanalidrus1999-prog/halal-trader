from datetime import date
import pytest
from trade_guard import Order, Portfolio, ScreenInfo, check_order, find_divestments, holdings_needing_review

TODAY = date(2026, 12, 1)
FRESH = date(2026, 11, 15)


def pf():
    return Portfolio(cash=10_000, holdings={"OK": 10, "BAD": 5},
                     prices={"OK": 100, "BAD": 50})


def screens():
    return {"OK": ScreenInfo("COMPLIANT", FRESH), "BAD": ScreenInfo("NOT_COMPLIANT", FRESH),
            "REV": ScreenInfo("NEEDS_REVIEW", FRESH), "OLD": ScreenInfo("COMPLIANT", date(2026, 6, 1))}


def check(order):
    return check_order(order, pf(), screens(), TODAY)


def test_valid_buy_allowed():
    assert check(Order("OK", "BUY", 10, 100)).allowed


@pytest.mark.parametrize("sym", ["BAD", "REV", "UNKNOWN", "OLD"])
def test_buy_requires_fresh_compliant_screen(sym):
    assert not check(Order(sym, "BUY", 1, 100)).allowed


@pytest.mark.parametrize("inst", ["OPTION", "FUTURE", "CFD", "WARRANT"])
def test_derivatives_rejected(inst):
    assert not check(Order("OK", "BUY", 1, 100, instrument=inst)).allowed


def test_margin_rejected():
    assert not check(Order("OK", "BUY", 1, 100, account_type="MARGIN")).allowed


def test_no_short_selling():
    assert check(Order("OK", "SELL", 10, 100)).allowed
    assert not check(Order("OK", "SELL", 11, 100)).allowed
    assert not check(Order("NONE", "SELL", 1, 100)).allowed


def test_selling_non_compliant_is_allowed():
    assert check(Order("BAD", "SELL", 5, 50)).allowed


def test_no_borrowing():
    p = Portfolio(cash=500, holdings={}, prices={})
    d = check_order(Order("OK", "BUY", 5, 100), p, screens(), TODAY)
    assert not d.allowed and any("insufficient cash" in r for r in d.reasons)


def test_position_limit():
    # portfolio = 10000 + 1000 + 250 = 11250; 20% = 2250; already 1000 in OK
    assert not check(Order("OK", "BUY", 15, 100)).allowed


def test_divestments_and_review():
    p = Portfolio(cash=0, holdings={"OK": 1, "BAD": 5, "REV": 2}, prices={"BAD": 50})
    assert [(o.symbol, o.quantity) for o in find_divestments(p, screens())] == [("BAD", 5)]
    assert holdings_needing_review(p, screens()) == ["REV"]
