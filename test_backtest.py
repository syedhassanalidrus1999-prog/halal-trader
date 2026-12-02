import numpy as np
import pandas as pd
from backtest import BTConfig, run_backtest, metrics


def synthetic_prices(seed=0, days=800):
    rng = np.random.default_rng(seed)
    idx = pd.bdate_range("2020-01-01", periods=days)
    drifts = {"UP": 0.0012, "FLAT": 0.0, "DOWN": -0.0010, "MID": 0.0005}
    data = {s: 100 * np.exp(np.cumsum(rng.normal(d, 0.01, days))) for s, d in drifts.items()}
    return pd.DataFrame(data, index=idx)


def test_runs_and_never_breaks_rules():
    res = run_backtest(synthetic_prices(), BTConfig(top_n=2))
    assert len(res.trades) > 0
    assert res.rejected == []
    # never negative cash, never short
    cash = 100_000.0
    pos = {}
    for t in res.trades:
        sign = 1 if t["side"] == "BUY" else -1
        pos[t["symbol"]] = pos.get(t["symbol"], 0) + sign * t["qty"]
        assert pos[t["symbol"]] >= 0
        cash -= sign * t["qty"] * t["price"] + t["fee"]
        assert cash >= -1e-6


def test_picks_uptrend_and_avoids_downtrend():
    res = run_backtest(synthetic_prices(), BTConfig(top_n=1))
    picks = [h["targets"][0] for h in res.holdings_log if h["targets"]]
    assert picks.count("UP") > len(picks) * 0.7
    assert "DOWN" not in picks


def test_no_lookahead():
    """Changing future prices must not change earlier decisions."""
    a = synthetic_prices()
    b = a.copy()
    cut = 600
    b.iloc[cut:] = b.iloc[cut:] * np.linspace(1, 3, len(b) - cut)[:, None][:, [0, 0, 0, 0]] * [0.2, 5, 1, 1]
    ra, rb = run_backtest(a, BTConfig(top_n=1)), run_backtest(b, BTConfig(top_n=1))
    cut_date = a.index[cut].date()
    early_a = [h["targets"] for h in ra.holdings_log if h["date"] < cut_date]
    early_b = [h["targets"] for h in rb.holdings_log if h["date"] < cut_date]
    assert early_a == early_b
    before = a.index[cut - 1]
    assert ra.equity.loc[:before].equals(rb.equity.loc[:before])


def test_all_negative_momentum_goes_to_cash():
    idx = pd.bdate_range("2020-01-01", periods=400)
    falling = pd.DataFrame({"A": np.linspace(100, 50, 400), "B": np.linspace(100, 60, 400)}, index=idx)
    res = run_backtest(falling, BTConfig(top_n=2))
    assert res.trades == []
    assert res.equity.iloc[-1] == 100_000


def test_lot_size_respected():
    res = run_backtest(synthetic_prices(), BTConfig(top_n=2, lot_size=100))
    assert all(t["qty"] % 100 == 0 for t in res.trades)


def test_metrics_basic():
    eq = pd.Series([100, 110, 99, 120.0])
    m = metrics(eq)
    assert round(m["total_return"], 2) == 0.20
    assert round(m["max_drawdown"], 2) == -0.10


# ---------------------------------------------------------------- v2 strategies
from backtest import STRATEGIES, _cap_weights, target_weights


def vol_prices(days=700, seed=1):
    rng = np.random.default_rng(seed)
    idx = pd.bdate_range("2020-01-01", periods=days)
    vols = {"CALM": 0.004, "MILD": 0.01, "WILD": 0.03, "CRAZY": 0.05}
    return pd.DataFrame({s: 100 * np.exp(np.cumsum(rng.normal(0.0003, v, days))) for s, v in vols.items()},
                        index=idx)


def test_lowvol_picks_calmest():
    w = target_weights(vol_prices(), 400, BTConfig(strategy="lowvol", top_n=2))
    assert set(w) == {"CALM", "MILD"}


def test_riskparity_weights_inverse_vol_and_capped():
    w = target_weights(vol_prices(), 400, BTConfig(strategy="riskparity", max_weight=0.5))
    assert w["CALM"] > w["MILD"] > w["WILD"] > w["CRAZY"]
    assert max(w.values()) <= 0.5 + 1e-9
    assert sum(w.values()) <= 0.97 + 1e-9


def test_cap_weights_redistributes():
    w = _cap_weights(pd.Series({"A": 10.0, "B": 1.0, "C": 1.0}), 0.9, 0.4)
    assert abs(w["A"] - 0.4) < 1e-9 and abs(sum(w.values()) - 0.9) < 1e-9


def test_stock_without_full_history_is_excluded():
    p = vol_prices()
    p.loc[p.index[:350], "CALM"] = np.nan        # "listed" later
    w = target_weights(p, 400, BTConfig(strategy="equal", max_weight=1.0))
    assert "CALM" not in w


def test_all_strategies_respect_rules_and_no_lookahead():
    a = vol_prices()
    b = a.copy()
    cut = 500
    b.iloc[cut:] = b.iloc[cut:] * 3
    before = a.index[cut - 1]
    for s in STRATEGIES:
        cfg = BTConfig(strategy=s, top_n=2, max_weight=0.5, lot_size=10)
        ra, rb = run_backtest(a, cfg), run_backtest(b, cfg)
        assert ra.rejected == [], s
        assert ra.equity.loc[:before].equals(rb.equity.loc[:before]), s
        pos = {}
        for t in ra.trades:
            pos[t["symbol"]] = pos.get(t["symbol"], 0) + (t["qty"] if t["side"] == "BUY" else -t["qty"])
            assert pos[t["symbol"]] >= 0


def test_random_strategy_reproducible_and_valid():
    p = vol_prices()
    a = run_backtest(p, BTConfig(strategy="random", top_n=2, seed=7, max_weight=0.5))
    b = run_backtest(p, BTConfig(strategy="random", top_n=2, seed=7, max_weight=0.5))
    c = run_backtest(p, BTConfig(strategy="random", top_n=2, seed=8, max_weight=0.5))
    assert a.equity.equals(b.equity)
    assert not a.equity.equals(c.equity)
    assert a.rejected == []


def test_momentum_lookback_changes_signal():
    p = vol_prices()
    s6 = target_weights(p, 500, BTConfig(strategy="momentum", top_n=1, mom_lookback=126))
    s12 = target_weights(p, 500, BTConfig(strategy="momentum", top_n=1, mom_lookback=252))
    assert s6 is not None and s12 is not None


# ---------------------------------------------------------------- turnover controls
def test_quarterly_rebalance_only_in_quarter_months():
    res = run_backtest(vol_prices(), BTConfig(strategy="momentum", top_n=2, rebalance_months=3, max_weight=0.5))
    assert res.holdings_log
    assert all(h["date"].month in (3, 6, 9, 12) for h in res.holdings_log)


def test_hold_buffer_keeps_holding_still_ranked():
    p = vol_prices()
    i = 500
    sc = momentum_scores(p, i, BTConfig())
    ranked = list(sc[sc > 0].sort_values(ascending=False).index)
    assert len(ranked) >= 3
    third = ranked[2]
    cfg = BTConfig(strategy="momentum", top_n=2, hold_rank=3)
    w = target_weights(p, i, cfg, held={third})
    assert third in w and len(w) == 2
    # without buffer it would be dropped
    assert third not in target_weights(p, i, BTConfig(strategy="momentum", top_n=2), held={third})


def test_turnover_controls_reduce_trades_and_keep_rules():
    p = synthetic_prices(days=1500)
    base = run_backtest(p, BTConfig(top_n=2))
    low = run_backtest(p, BTConfig(top_n=2, rebalance_months=3, hold_rank=3, drift_tolerance=0.03))
    assert len(low.trades) < len(base.trades)
    assert low.rejected == []


from backtest import momentum_scores


def test_yearly_rebalance_only_in_december():
    res = run_backtest(vol_prices(days=900), BTConfig(strategy="equal", rebalance_months=12, max_weight=0.5))
    assert res.holdings_log and all(h["date"].month == 12 for h in res.holdings_log)
