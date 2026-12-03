import json
import os

import numpy as np
import pandas as pd
import pytest

import my_portfolio as mp
from aaoifi_screener import FinancialSnapshot, screen

PG_URL = os.environ.get("PG_TEST_URL")

CFG = {
    "name": "test", "goal_thb": 100000, "dca_thb": 2000, "dca_target": "SPUS", "funds": ["HLAL"],
    "max_weight_warn": 0.35, "value_date": "2026-12-03",
    "holdings": [
        {"symbol": "MSFT", "qty": None, "cost_usd": 914.79, "value_usd": 1091.62},
        {"symbol": "NVDA", "qty": 3, "cost_usd": 767.70},
        {"symbol": "AMT", "qty": 1.5, "cost_usd": 309.50},
        {"symbol": "HLAL", "qty": 2, "cost_usd": 100.0},
    ],
}


def closes():
    idx = pd.bdate_range("2026-11-20", "2026-12-04")
    df = pd.DataFrame({"MSFT": 500.0, "NVDA": 190.0, "AMT": 210.0, "HLAL": 55.0, "THB=X": 33.8}, index=idx)
    df.loc["2026-12-04", "MSFT"] = 510.0     # price moved after the value_date snapshot
    return df


def screener(bad=(), unclear=()):
    def fn(symbols):
        out = []
        for s in symbols:
            snap = FinancialSnapshot(symbol=s, sector="Technology", industry="Software", market_cap=100,
                                     interest_bearing_debt=50 if s in bad else 10,
                                     cash_and_interest_securities=None if s in unclear else 5,
                                     total_revenue=100, impermissible_revenue=1)
            out.append(screen(snap))
        return out
    return fn


def cfg(**kw):
    c = json.loads(json.dumps(CFG))
    c.update(kw)
    c["funds"] = [s.upper() for s in c["funds"]] + [c["dca_target"]]
    return c


def test_months_to_goal_and_projection():
    assert mp.months_to_goal(100_000, 100_000, 2000, 0.0) == 0
    assert mp.months_to_goal(81_890, 100_000, 2000, 0.0) == 10       # 18,110 / 2,000 -> 10 months
    assert mp.months_to_goal(81_890, 100_000, 2000, 0.08) < 10        # growth helps
    assert mp.months_to_goal(1, 1e12, 0, 0.0) is None                 # never
    p = mp.projection(1000, 100, 0.0, 3)
    assert p == [1000, 1100, 1200, 1300]


def test_snapshot_values_estimates_qty_and_screens():
    snap = mp.build_snapshot(cfg(), closes(), screener(bad={"AMT"}))
    pos = {p.symbol: p for p in snap.positions}
    assert pos["MSFT"].qty_estimated and pos["MSFT"].qty == pytest.approx(1091.62 / 500.0)   # from value_date close
    assert pos["MSFT"].price == 510.0                                                       # valued at latest
    assert not pos["NVDA"].qty_estimated and pos["NVDA"].qty == 3
    assert pos["AMT"].status == "NOT_COMPLIANT" and pos["NVDA"].status == "COMPLIANT"
    assert pos["HLAL"].status == "FUND" and pos["HLAL"].screen is None
    assert snap.fx == 33.8 and snap.total_thb == pytest.approx(snap.total_usd * 33.8)
    assert snap.asof.isoformat() == "2026-12-04"


def test_advice_sell_review_dca_and_concentration():
    snap = mp.build_snapshot(cfg(), closes(), screener(bad={"AMT"}, unclear={"NVDA"}))
    kinds = [(a["kind"], a.get("symbol")) for a in snap.advice]
    assert ("sell", "AMT") in kinds
    assert ("review", "NVDA") in kinds and ("sell", "NVDA") not in kinds     # unclear -> never auto-sell
    buys = [a for a in snap.advice if a["kind"] == "buy"]
    assert all(b["symbol"] == "SPUS" for b in buys)
    assert buys[0]["usd"] == pytest.approx(1.5 * 210.0)                      # sale proceeds go to the ETF
    assert buys[-1]["usd"] == pytest.approx(2000 / 33.8, abs=0.01)           # the monthly DCA
    assert ("warn", "MSFT") in kinds                                         # MSFT is > 35% of the portfolio
    assert any(a["kind"] == "info" for a in snap.advice)                     # estimated qty notice


def test_screener_never_sees_funds():
    seen = []
    def fn(symbols):
        seen.extend(symbols)
        return screener()(symbols)
    mp.build_snapshot(cfg(), closes(), fn)
    assert "HLAL" not in seen and "SPUS" not in seen and set(seen) == {"MSFT", "NVDA", "AMT"}


@pytest.mark.parametrize("backend", ["sqlite"] + (["postgres"] if PG_URL else []))
def test_cli_run_saves_and_reruns_same_day(tmp_path, backend, monkeypatch):
    path = tmp_path / "my.json"
    path.write_text(json.dumps(CFG), encoding="utf-8")
    monkeypatch.delenv("MY_PORTFOLIO_JSON", raising=False)
    if backend == "postgres":
        db = PG_URL
        st = mp.open_store(db); st.reset(); st.close()
    else:
        db = str(tmp_path / "mine.db")
    a = type("A", (), {"config": str(path), "db": db})()
    for _ in range(2):   # idempotent
        assert mp.cmd_run(a, fetch=lambda syms: closes()[syms], screen_fn=screener(bad={"AMT"})) == 0
    st = mp.open_store(db)
    assert st.scalar("SELECT COUNT(*) FROM my_snapshots") == 1
    assert st.scalar("SELECT COUNT(*) FROM my_positions") == 4
    adv = json.loads(st.scalar("SELECT payload FROM my_advice"))
    assert adv["eta"]["flat"] >= 1 and adv["dca_target"] == "SPUS"
    st.close()
    assert mp.cmd_status(a) == 0


def test_env_var_overrides_file(monkeypatch, tmp_path):
    monkeypatch.setenv("MY_PORTFOLIO_JSON", json.dumps(cfg(goal_thb=5)))
    assert mp.load_config(str(tmp_path / "missing.json"))["goal_thb"] == 5
