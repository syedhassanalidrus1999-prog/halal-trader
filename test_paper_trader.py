import os

import numpy as np
import pandas as pd
import pytest

from aaoifi_screener import FinancialSnapshot, screen
from paper_trader import PROFILES, MarketData, daily_step, main as pt_main
from storage import Store

SYMS = ["UP1", "UP2", "UP3", "UP4", "UP5", "UP6", "FLAT", "DOWN"]
US = PROFILES["us"]
PG_URL = os.environ.get("PG_TEST_URL")          # e.g. postgresql://app@/halal?host=/tmp&port=5433
BACKENDS = ["sqlite"] + (["postgres"] if PG_URL else [])


def make_market(days=400, seed=0):
    rng = np.random.default_rng(seed)
    idx = pd.bdate_range("2025-01-01", periods=days)
    drift = {"UP1": .0016, "UP2": .0014, "UP3": .0012, "UP4": .0010, "UP5": .0009, "UP6": .0008,
             "FLAT": 0.0, "DOWN": -.001}
    close = pd.DataFrame({s: 50 * np.exp(np.cumsum(rng.normal(d, .008, days))) for s, d in drift.items()},
                         index=idx)
    divs = pd.DataFrame(0.0, index=idx, columns=SYMS)
    return MarketData(close=close, adj=close.copy(), dividends=divs)


def upto(md: MarketData, n: int) -> MarketData:
    return MarketData(md.close.iloc[:n], md.adj.iloc[:n], md.dividends.iloc[:n])


def fake_screener(bad=()):
    def fn(symbols):
        out = []
        for s in symbols:
            snap = FinancialSnapshot(symbol=s, sector="Technology", industry="Software", market_cap=100,
                                     interest_bearing_debt=50 if s in bad else 10,
                                     cash_and_interest_securities=5, total_revenue=100, impermissible_revenue=2)
            out.append(screen(snap))
        return out
    return fn


def _new_store(tmp_path, backend, name, market, cash):
    if backend == "postgres":
        s = Store(PG_URL, schema=f"test_{name}")
        s.reset()
    else:
        s = Store(str(tmp_path / f"{name}.db"))
    for k, v in [("market", market), ("initial_cash", cash), ("cash", cash), ("bench_cash", cash)]:
        s.set(k, v)
    s.commit()
    return s


@pytest.fixture(params=BACKENDS)
def store(request, tmp_path):
    s = _new_store(tmp_path, request.param, "th", "th", 1e6)
    yield s
    s.close()


@pytest.fixture(params=BACKENDS)
def us_store(request, tmp_path):
    s = _new_store(tmp_path, request.param, "us", "us", 30_000)
    yield s
    s.close()


# ---------------------------------------------------------------- Thai portfolio (momentum)
def test_first_run_buys_top_momentum_and_benchmark(store):
    md = make_market()
    rep = daily_step(store, md, SYMS, fake_screener())
    held = store.holdings("strategy")
    assert rep.rebalanced and len(held) == 5
    assert "DOWN" not in held and "FLAT" not in held
    assert rep.rejected == []
    assert store.get("cash") >= 0
    assert len(store.holdings("benchmark")) == len(SYMS)
    assert abs(rep.total - 1e6) / 1e6 < 0.01


def test_idempotent_same_day_and_once_per_month(store):
    md = make_market()
    daily_step(store, upto(md, 300), SYMS, fake_screener())
    n = store.count("trades")
    daily_step(store, upto(md, 300), SYMS, fake_screener())
    daily_step(store, upto(md, 301), SYMS, fake_screener())
    if md.close.index[299].month == md.close.index[300].month:
        assert store.count("trades") == n
    assert store.count("equity") == 2


def test_non_compliant_holding_is_sold_next_month(store):
    md = make_market()
    daily_step(store, upto(md, 300), SYMS, fake_screener())
    victim = sorted(store.holdings("strategy"))[0]
    idx = md.close.index
    nxt = next(i for i in range(300, len(idx)) if idx[i].month != idx[299].month) + 1
    rep = daily_step(store, upto(md, nxt), SYMS, fake_screener(bad={victim}))
    assert rep.rebalanced
    assert victim not in store.holdings("strategy")
    assert any(t["symbol"] == victim and t["side"] == "SELL" for t in rep.trades)
    assert not any(t["symbol"] == victim and t["side"] == "BUY" for t in rep.trades)


def test_dividend_credit_tax_and_purification(store):
    md = make_market()
    daily_step(store, upto(md, 300), SYMS, fake_screener())
    sym, qty = next(iter(store.holdings("strategy").items()))
    cash_before = store.get("cash")
    md.dividends.loc[md.dividends.index[300], sym] = 1.0
    rep = daily_step(store, upto(md, 301), SYMS, fake_screener())
    net = qty * 1.0 * 0.9
    row = store.query("SELECT net_amount, purification_amount FROM dividends "
                      "WHERE book='strategy' AND symbol=?", (sym,))[0]
    assert row[0] == pytest.approx(net)
    assert row[1] == pytest.approx(net * 0.02)
    if not rep.rebalanced:
        assert store.get("cash") == pytest.approx(cash_before + net)
    daily_step(store, upto(md, 301), SYMS, fake_screener())
    assert store.scalar("SELECT COUNT(*) FROM dividends WHERE book='strategy'") == 1


def test_not_enough_history_holds_cash(store):
    md = make_market(days=100)
    rep = daily_step(store, md, SYMS, fake_screener())
    assert store.holdings("strategy") == {}
    assert store.get("cash") == 1e6
    assert rep.trades == []


# ---------------------------------------------------------------- US portfolio (equal weight)
def test_us_equal_weight_buys_all_compliant_with_fractional_shares(us_store):
    md = make_market()
    rep = daily_step(us_store, md, SYMS, fake_screener(bad={"DOWN"}), profile=US)
    held = us_store.holdings("strategy")
    assert set(held) == set(SYMS) - {"DOWN"}
    assert rep.rejected == []
    assert any(abs(q - round(q)) > 1e-9 for q in held.values())
    prices = md.close.iloc[-1]
    values = [held[s] * prices[s] for s in held]
    assert max(values) / min(values) < 1.05
    assert us_store.get("cash") >= 0


def test_us_band_skips_small_resizes_next_month(us_store):
    md = make_market()
    daily_step(us_store, upto(md, 300), SYMS, fake_screener(), profile=US)
    n1 = us_store.count("trades")
    idx = md.close.index
    nxt = next(i for i in range(300, len(idx)) if idx[i].month != idx[299].month) + 1
    rep = daily_step(us_store, upto(md, nxt), SYMS, fake_screener(), profile=US)
    assert rep.rebalanced
    assert len(rep.trades) < n1


def test_us_dividend_tax_15pct(us_store):
    md = make_market()
    daily_step(us_store, upto(md, 300), SYMS, fake_screener(), profile=US)
    sym, qty = next(iter(us_store.holdings("strategy").items()))
    md.dividends.loc[md.dividends.index[300], sym] = 1.0
    daily_step(us_store, upto(md, 301), SYMS, fake_screener(), profile=US)
    net = us_store.scalar("SELECT net_amount FROM dividends WHERE book='strategy' AND symbol=?", (sym,))
    assert net == pytest.approx(qty * 0.85)


# ---------------------------------------------------------------- CLI
def test_cli_init_both_markets_and_guard_against_mixups(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    assert pt_main(["init"]) == 0
    assert pt_main(["init", "--market", "us"]) == 0
    assert Store("paper.db").get("market") == "th"
    assert Store("paper_us.db").get("initial_cash") == 30_000
    assert pt_main(["init", "--market", "us"]) == 1
    with pytest.raises(SystemExit):
        pt_main(["status", "--market", "us", "--db", "paper.db"])
    assert pt_main(["status", "--market", "us"]) == 0
    assert pt_main(["init", "--market", "us", "--reset", "--cash", "5000"]) == 0
    assert Store("paper_us.db").get("initial_cash") == 5000


@pytest.mark.skipif(not PG_URL, reason="PG_TEST_URL not set")
def test_cli_with_database_url_uses_one_db_two_schemas(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DATABASE_URL", PG_URL)
    assert pt_main(["init", "--reset"]) == 0
    assert pt_main(["init", "--market", "us", "--reset"]) == 0
    assert Store(PG_URL, schema="th").get("market") == "th"
    assert Store(PG_URL, schema="us").get("market") == "us"
    assert pt_main(["status", "--market", "us"]) == 0
    assert not (tmp_path / "paper.db").exists()


def test_run_auto_init_creates_portfolio(tmp_path, monkeypatch):
    import paper_trader as pt
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    (tmp_path / "universe_us.txt").write_text("\n".join(SYMS))
    monkeypatch.setattr(pt, "fetch_market", lambda syms: make_market())
    monkeypatch.setattr(pt, "screen_live", fake_screener())
    assert pt_main(["run", "--market", "us"]) == 1                 # without flag: refuses
    assert pt_main(["run", "--market", "us", "--auto-init"]) == 0  # with flag: creates + trades
    s = Store("paper_us.db")
    assert s.get("initial_cash") == 30_000 and s.get("market") == "us"
    assert len(s.holdings("strategy")) == len(SYMS)
    assert pt_main(["run", "--market", "us", "--auto-init"]) == 0  # second run: no re-init
    assert s.get("initial_cash") == 30_000


def test_price_history_backfill_then_incremental(store):
    md = make_market()
    daily_step(store, upto(md, 300), SYMS, fake_screener())
    held = set(store.holdings("strategy")) | set(store.holdings("benchmark"))
    n1 = store.count("prices")
    assert n1 == 60 * len(held)                       # 60-day backfill per symbol
    daily_step(store, upto(md, 301), SYMS, fake_screener())
    daily_step(store, upto(md, 301), SYMS, fake_screener())   # same day again: no duplicates
    held2 = set(store.holdings("strategy")) | set(store.holdings("benchmark"))
    assert store.count("prices") >= n1 + len(held & held2)
    assert store.scalar("SELECT COUNT(*) FROM (SELECT date, symbol FROM prices GROUP BY date, symbol HAVING COUNT(*) > 1) x") == 0


# ---------------------------------------------------------------- DCA portfolio
THDCA = PROFILES["thdca"]


@pytest.fixture(params=BACKENDS)
def dca_store(request, tmp_path):
    s = _new_store(tmp_path, request.param, "thdca", "thdca", 100_000)
    s.set("contrib", 100_000)
    s.commit()
    yield s
    s.close()


def _month_starts(md, start, n):
    idx = md.close.index
    out, last = [], idx[start - 1].month
    for i in range(start, len(idx)):
        if idx[i].month != last:
            out.append(i + 1)
            last = idx[i].month
        if len(out) == n:
            break
    return out


def test_dca_deposit_once_per_month_not_in_start_month(dca_store):
    md = make_market(days=400)
    daily_step(dca_store, upto(md, 300), SYMS, fake_screener(), profile=THDCA)
    daily_step(dca_store, upto(md, 301), SYMS, fake_screener(), profile=THDCA)
    start_deposits = dca_store.count("deposits")
    nxt = _month_starts(md, 301, 2)
    for n in nxt:
        daily_step(dca_store, upto(md, n), SYMS, fake_screener(), profile=THDCA)
        daily_step(dca_store, upto(md, n), SYMS, fake_screener(), profile=THDCA)      # rerun same day
    assert start_deposits == 0
    assert dca_store.count("deposits") == 2
    assert dca_store.get("contrib") == pytest.approx(104_000)
    row = dca_store.query("SELECT contrib FROM equity ORDER BY date DESC LIMIT 1")[0]
    assert row[0] == pytest.approx(104_000)


def test_dca_cash_gets_invested_and_rules_hold(dca_store):
    md = make_market(days=420)
    daily_step(dca_store, upto(md, 300), SYMS, fake_screener(), profile=THDCA)
    for n in _month_starts(md, 300, 4):
        rep = daily_step(dca_store, upto(md, n), SYMS, fake_screener(), profile=THDCA)
        assert rep.rejected == []
        assert dca_store.get("cash") >= 0 and dca_store.get("bench_cash") >= 0
    # no guard rejections and no same-day sell-then-buy-back of a stock
    assert dca_store.count("rejected") == 0
    rows = dca_store.query("SELECT date, symbol, side FROM trades")
    by_day = {}
    for d, s, side in rows:
        by_day.setdefault((d, s), set()).add(side)
    assert not any(v == {"BUY", "SELL"} for v in by_day.values())
    assert all(float(q).is_integer() for q in dca_store.holdings("strategy").values())     # whole shares (odd lots)
    # money gets invested: cash stays near the 3% reserve plus at most a few shares
    assert dca_store.get("cash") <= rep.total * 0.05


def test_cli_run_two_portfolios_share_one_download(tmp_path, monkeypatch):
    import paper_trader as pt
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    (tmp_path / "universe_thai.txt").write_text("\n".join(SYMS))
    calls = {"fetch": 0, "screen": 0}

    def fetch(syms):
        calls["fetch"] += 1
        return make_market()

    def scr(universe):
        calls["screen"] += 1
        return fake_screener()(universe)
    monkeypatch.setattr(pt, "fetch_market", fetch)
    monkeypatch.setattr(pt, "screen_live", scr)
    assert pt_main(["run", "--market", "th,thdca", "--auto-init"]) == 0
    assert calls == {"fetch": 1, "screen": 1}
    assert Store("paper_thdca.db").get("initial_cash") == 100_000
    assert Store("paper.db").get("initial_cash") == 1_000_000
    with pytest.raises(SystemExit):
        pt_main(["status", "--market", "th,thdca"])          # lists only for run


def test_old_database_gets_contrib_column(tmp_path):
    import sqlite3
    p = tmp_path / "old.db"
    c = sqlite3.connect(p)
    c.execute("CREATE TABLE equity (date TEXT PRIMARY KEY, cash REAL, holdings_value REAL, total REAL, benchmark REAL)")
    c.commit(); c.close()
    s = Store(str(p))
    assert "contrib" in s._columns("equity")


def test_us_dca_fractional_and_invested(tmp_path):
    s = _new_store(tmp_path, "sqlite", "usdca", "usdca", 3_000)
    s.set("contrib", 3_000); s.commit()
    prof = PROFILES["usdca"]
    md = make_market(days=420)
    daily_step(s, upto(md, 300), SYMS, fake_screener(bad={"DOWN"}), profile=prof)
    for n in _month_starts(md, 300, 3):
        rep = daily_step(s, upto(md, n), SYMS, fake_screener(bad={"DOWN"}), profile=prof)
        assert rep.rejected == []
    assert s.count("deposits") == 3 and s.get("contrib") == pytest.approx(3_180)
    assert set(s.holdings("strategy")) == set(SYMS) - {"DOWN"}
    assert s.get("cash") <= rep.total * 0.05
    assert s.get("cash") >= 0 and s.get("bench_cash") >= 0


def test_etf_dca_holds_only_the_fund(tmp_path):
    s = _new_store(tmp_path, "sqlite", "etfdca", "etfdca", 3_000)
    s.set("contrib", 3_000); s.commit()
    prof = PROFILES["etfdca"]
    md = make_market(days=420)
    etf = MarketData(md.close[["UP3"]].rename(columns={"UP3": "SPUS"}), md.adj[["UP3"]].rename(columns={"UP3": "SPUS"}),
                     md.dividends[["UP3"]].rename(columns={"UP3": "SPUS"}))
    def never_called(_):
        raise AssertionError("stock screener must not run for an ETF portfolio")
    daily_step(s, upto(etf, 300), ["SPUS"], never_called, profile=prof)
    for n in _month_starts(etf, 300, 3):
        rep = daily_step(s, upto(etf, n), ["SPUS"], never_called, profile=prof)
        assert rep.rejected == []
    assert set(s.holdings("strategy")) == {"SPUS"}
    assert s.get("contrib") == pytest.approx(3_180)
    assert s.get("cash") <= rep.total * 0.03
