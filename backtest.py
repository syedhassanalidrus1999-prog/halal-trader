"""
Phase 4 — Backtest halal long-only strategies (v2: multiple strategies + comparison)

Strategies (all long-only, monthly rebalance on the first trading day of the month,
signals use prices up to the PREVIOUS close only = no look-ahead):
  momentum   : top N by 12-1 momentum (positive only), equal weight; else cash
  lowvol     : N stocks with the lowest 1-year volatility, equal weight
  riskparity : all eligible stocks, weight ~ 1/volatility (capped per stock)
  equal      : all eligible stocks, equal weight, rebalanced monthly
Cash earns nothing (no interest). Every order goes through trade_guard.check_order().

Usage:
  python backtest.py --screen-csv thai.csv --strategy all --lot 100 --cash 1000000
  python backtest.py --screen-csv thai.csv --strategy lowvol --top 8 --lot 100
  python backtest.py --prices-csv prices.csv --strategy all            # offline prices

IMPORTANT LIMITATION: uses TODAY's Shariah screen for every past date (survivorship /
look-ahead bias) -> results are optimistic. Not investment advice.
"""
from __future__ import annotations

import argparse
import csv
import math
import sys
from dataclasses import dataclass, field, replace

import numpy as np
import pandas as pd

from trade_guard import GuardConfig, Order, Portfolio, ScreenInfo, check_order

TRADING_DAYS = 252
STRATEGIES = ["momentum", "lowvol", "riskparity", "equal"]

# Market presets (override with --commission / --lot)
MARKETS = {
    "th": {"commission": 0.0016, "slippage": 0.0005, "lot_size": 100},  # SET: ~0.16% incl. VAT, board lot 100
    "us": {"commission": 0.0010, "slippage": 0.0005, "lot_size": 1},    # ~0.1% typical for Thai investors via broker/FX
}


def add_market_args(p) -> None:
    p.add_argument("--market", choices=list(MARKETS), help="th or us: sets commission and lot size")
    p.add_argument("--commission", type=float, default=None, help="commission per side, e.g. 0.001 = 0.1%%")
    p.add_argument("--lot", type=int, default=None, help="lot size (100 for SET, 1 for US)")


def market_overrides(a) -> dict:
    kw = dict(MARKETS.get(a.market, {})) if a.market else {}
    if a.commission is not None:
        kw["commission"] = a.commission
    if a.lot is not None:
        kw["lot_size"] = a.lot
    return kw


def out_prefix(a, name: str) -> str:
    return f"{a.market}_{name}" if getattr(a, "market", None) else name


@dataclass
class BTConfig:
    strategy: str = "momentum"
    top_n: int = 3
    lookback: int = 252            # warm-up / signal window (~12 months)
    skip: int = 21                 # momentum: skip latest ~1 month
    mom_lookback: int = 252        # momentum window (<= lookback); 126 = 6 months
    seed: int = 0                  # random strategy (the "monkey" baseline)
    # --- turnover control (fewer trades = lower costs) ---
    rebalance_months: int = 1      # 1 = monthly, 3 = quarterly
    hold_rank: int = 0             # momentum: keep a holding while its rank <= hold_rank (0 = off)
    drift_tolerance: float = 0.0   # skip resizing a kept position if the change < this share of portfolio
    max_weight: float = 0.15       # riskparity / equal: cap per stock
    invest_fraction: float = 0.97  # keep a little cash for fees
    commission: float = 0.0016     # ~0.16% per side (typical Thai online broker incl. VAT)
    slippage: float = 0.0005
    initial_cash: float = 100_000.0
    lot_size: int = 1              # 100 for SET board lots


@dataclass
class BTResult:
    equity: pd.Series
    benchmark: pd.Series
    trades: list[dict] = field(default_factory=list)
    rejected: list[dict] = field(default_factory=list)
    holdings_log: list[dict] = field(default_factory=list)


# --------------------------------------------------------------------------- data
def load_compliant_symbols(screen_csv: str) -> list[str]:
    with open(screen_csv, newline="", encoding="utf-8") as fh:
        return [r["symbol"] for r in csv.DictReader(fh) if r["status"] == "COMPLIANT"]


def load_prices_yf(symbols: list[str], start: str, end: str | None) -> pd.DataFrame:
    import yfinance as yf
    df = yf.download(symbols, start=start, end=end, auto_adjust=True, progress=False)["Close"]
    if isinstance(df, pd.Series):
        df = df.to_frame(symbols[0])
    return df.dropna(how="all", axis=1).dropna(how="all").sort_index()


def load_prices_csv(path: str) -> pd.DataFrame:
    return pd.read_csv(path, parse_dates=[0], index_col=0).sort_index()


# --------------------------------------------------------------------------- signals
def _window(prices: pd.DataFrame, i: int, cfg: BTConfig) -> pd.DataFrame | None:
    """Prices from (i-1-lookback) to (i-1): previous close only. Only stocks with full history."""
    last = i - 1
    if last - cfg.lookback < 0:
        return None
    w = prices.iloc[last - cfg.lookback: last + 1]
    return w.loc[:, w.notna().all()]


def momentum_scores(prices: pd.DataFrame, i: int, cfg: BTConfig) -> pd.Series:
    w = _window(prices, i, cfg)
    if w is None or w.empty:
        return pd.Series(dtype=float)
    n = min(cfg.mom_lookback, cfg.lookback)
    return (w.iloc[-1 - cfg.skip] / w.iloc[-1 - n] - 1).dropna()


def volatility(prices: pd.DataFrame, i: int, cfg: BTConfig) -> pd.Series:
    w = _window(prices, i, cfg)
    if w is None or w.empty:
        return pd.Series(dtype=float)
    vol = w.pct_change().iloc[1:].std() * np.sqrt(TRADING_DAYS)
    return vol[vol > 0].dropna()


def _cap_weights(raw: pd.Series, total: float, cap: float) -> dict[str, float]:
    """Normalize to `total`, cap each weight, redistribute the excess (leftover stays cash)."""
    w = raw / raw.sum() * total
    for _ in range(20):
        over = w > cap
        if not over.any():
            break
        excess = (w[over] - cap).sum()
        w[over] = cap
        under = ~over & (w < cap)
        if not under.any():
            break
        w[under] += excess * w[under] / w[under].sum()
    return {k: float(v) for k, v in w.items() if v > 0}


def target_weights(prices: pd.DataFrame, i: int, cfg: BTConfig,
                   held: set[str] | None = None) -> dict[str, float] | None:
    """Returns target weights, {} for all-cash, or None if not enough history yet.
    `held` = symbols currently owned (used by the momentum hold buffer)."""
    s = cfg.strategy
    if s == "fund":   # hold a single (already Shariah-screened) fund or ETF
        cols = [c for c in prices.columns if prices[c].iloc[: i].notna().any()]
        return {cols[0]: cfg.invest_fraction} if cols else None
    if s == "momentum":
        sc = momentum_scores(prices, i, cfg)
        if sc.empty:
            return None
        ranked = list(sc[sc > 0].sort_values(ascending=False).index)
        picks: list[str] = []
        if cfg.hold_rank > cfg.top_n and held:
            # Buffer: keep current holdings that are still ranked within hold_rank
            picks = [s_ for s_ in ranked[: cfg.hold_rank] if s_ in held][: cfg.top_n]
        for s_ in ranked:
            if len(picks) >= cfg.top_n:
                break
            if s_ not in picks:
                picks.append(s_)
        return {p: cfg.invest_fraction / cfg.top_n for p in picks}
    vol = volatility(prices, i, cfg)
    if vol.empty:
        return None
    if s == "random":
        # "Monkey throwing darts": N random eligible stocks, reproducible per (seed, date)
        rng = np.random.default_rng([cfg.seed, i])
        n = min(cfg.top_n, len(vol))
        picks = list(rng.choice(np.array(vol.index), size=n, replace=False))
        return {p: cfg.invest_fraction / cfg.top_n for p in picks}
    if s == "lowvol":
        picks = list(vol.sort_values().index[: cfg.top_n])
        return {p: cfg.invest_fraction / cfg.top_n for p in picks}
    if s == "riskparity":
        return _cap_weights(1 / vol, cfg.invest_fraction, cfg.max_weight)
    if s == "equal":
        return _cap_weights(pd.Series(1.0, index=vol.index), cfg.invest_fraction, cfg.max_weight)
    raise ValueError(f"unknown strategy {s}")


def _max_weight_for(cfg: BTConfig) -> float:
    if cfg.strategy == "fund":
        return cfg.invest_fraction
    if cfg.strategy in ("momentum", "lowvol", "random"):
        return cfg.invest_fraction / cfg.top_n
    return cfg.max_weight


# --------------------------------------------------------------------------- simulation
def run_backtest(prices: pd.DataFrame, cfg: BTConfig = BTConfig()) -> BTResult:
    prices = prices.ffill()
    symbols = list(prices.columns)
    pf = Portfolio(cash=cfg.initial_cash, holdings={s: 0.0 for s in symbols}, prices={})
    guard_cfg = GuardConfig(
        max_screen_age_days=10_000,
        max_position_fraction=min(1.0, _max_weight_for(cfg) + 0.05),
        fee_buffer=cfg.commission + cfg.slippage,
    )
    res = BTResult(equity=pd.Series(dtype=float), benchmark=pd.Series(dtype=float))
    equity_vals, dates = [], prices.index
    last_month = None

    for i, dt in enumerate(dates):
        row = prices.iloc[i]
        pf.prices = {s: float(row[s]) for s in symbols if not math.isnan(row[s])}
        is_rebalance = (last_month is not None and dt.month != last_month
                        and (dt.year * 12 + dt.month) % cfg.rebalance_months == 0)
        last_month = dt.month

        if is_rebalance:
            held = {s for s, q in pf.holdings.items() if q > 0}
            weights = target_weights(prices, i, cfg, held)
            if weights is not None:
                # Universe was pre-filtered to COMPLIANT (see limitation in docstring)
                screens = {s: ScreenInfo("COMPLIANT", dt.date()) for s in symbols}
                _rebalance(pf, weights, screens, dt, cfg, guard_cfg, res)
                res.holdings_log.append({"date": dt.date(), "targets": sorted(weights, key=weights.get, reverse=True),
                                         "weights": {k: round(v, 4) for k, v in weights.items()}})

        equity_vals.append(pf.total_value())

    equity = pd.Series(equity_vals, index=dates, name=cfg.strategy)
    # Evaluate only after the warm-up window, so all lines start on the same day.
    start = dates[min(cfg.lookback + 1, len(dates) - 1)]
    res.equity = equity.loc[start:]
    # Benchmark: equal-weight buy & hold of stocks that have a price on the start date
    base = prices.loc[start:]
    base = base.loc[:, base.iloc[0].notna()]
    rel = base.div(base.iloc[0])
    res.benchmark = (rel.mean(axis=1) * res.equity.iloc[0]).rename("benchmark")
    return res


def _shares(value: float, price: float, lot: float) -> float:
    """Whole lots only. lot can be fractional (e.g. 0.01 share for US brokers with fractional shares)."""
    if price <= 0:
        return 0
    return round(math.floor(value / price / lot + 1e-9) * lot, 6)


def _execute(pf: Portfolio, order: Order, screens, dt, cfg: BTConfig, guard_cfg, res: BTResult):
    decision = check_order(order, pf, screens, dt.date(), guard_cfg)
    if not decision.allowed:
        res.rejected.append({"date": dt.date(), "symbol": order.symbol, "side": order.side,
                             "qty": order.quantity, "reasons": "; ".join(decision.reasons)})
        return
    slip = 1 + cfg.slippage if order.side == "BUY" else 1 - cfg.slippage
    fill = order.price * slip
    gross = fill * order.quantity
    fee = gross * cfg.commission
    if order.side == "BUY":
        pf.cash -= gross + fee
        pf.holdings[order.symbol] = pf.holdings.get(order.symbol, 0) + order.quantity
    else:
        pf.cash += gross - fee
        pf.holdings[order.symbol] -= order.quantity
    res.trades.append({"date": dt.date(), "symbol": order.symbol, "side": order.side,
                       "qty": order.quantity, "price": round(fill, 4), "fee": round(fee, 2)})


def _rebalance(pf, weights: dict[str, float], screens, dt, cfg, guard_cfg, res):
    total = pf.total_value()
    desired = {s: _shares(total * w, pf.prices.get(s, 0), cfg.lot_size) for s, w in weights.items()}
    if cfg.drift_tolerance > 0:
        # Don't resize kept positions for small drifts (saves fees); entries/exits still happen
        for s in list(desired):
            have = pf.holdings.get(s, 0)
            price = pf.prices.get(s, 0)
            if have > 0 and abs(desired[s] - have) * price < cfg.drift_tolerance * total:
                desired[s] = have
    # 1) sells first (raise cash; never sell more than owned)
    for s, qty in list(pf.holdings.items()):
        price = pf.prices.get(s)
        if not qty or not price:
            continue
        want = desired.get(s, 0)
        if qty > want:
            _execute(pf, Order(s, "SELL", qty - want, price), screens, dt, cfg, guard_cfg, res)
    # 2) buys, largest weight first
    for s in sorted(weights, key=weights.get, reverse=True):
        price = pf.prices.get(s)
        if not price:
            continue
        diff = desired[s] - pf.holdings.get(s, 0)
        if diff > 0:
            _execute(pf, Order(s, "BUY", diff, price), screens, dt, cfg, guard_cfg, res)


# --------------------------------------------------------------------------- metrics & output
def metrics(equity: pd.Series) -> dict:
    equity = equity.dropna()
    rets = equity.pct_change().dropna()
    years = max(len(equity) / TRADING_DAYS, 1e-9)
    cagr = (equity.iloc[-1] / equity.iloc[0]) ** (1 / years) - 1
    vol = rets.std() * np.sqrt(TRADING_DAYS)
    sharpe = (rets.mean() * TRADING_DAYS) / vol if vol > 0 else float("nan")
    dd = equity / equity.cummax() - 1
    return {"total_return": equity.iloc[-1] / equity.iloc[0] - 1, "cagr": cagr,
            "volatility": vol, "sharpe": sharpe, "max_drawdown": dd.min()}


def print_comparison(results: dict[str, BTResult]) -> None:
    first = next(iter(results.values()))
    rows = {name: metrics(r.equity) for name, r in results.items()}
    rows["benchmark (B&H)"] = metrics(first.benchmark)
    print(f"\nPeriod: {first.equity.index[0].date()} -> {first.equity.index[-1].date()}")
    print(f"{'':<17}{'Total':>9}{'CAGR':>8}{'Vol':>8}{'MaxDD':>9}{'Sharpe':>8}{'Trades':>8}{'Reject':>8}")
    for name, m in rows.items():
        r = results.get(name)
        t = f"{len(r.trades):>8}{len(r.rejected):>8}" if r else ""
        print(f"{name:<17}{m['total_return']:>9.1%}{m['cagr']:>8.1%}{m['volatility']:>8.1%}"
              f"{m['max_drawdown']:>9.1%}{m['sharpe']:>8.2f}{t}")
    for name, r in results.items():
        if r.holdings_log:
            last = r.holdings_log[-1]
            top = ", ".join(f"{k} {v:.0%}" for k, v in sorted(last["weights"].items(), key=lambda x: -x[1])[:6])
            print(f"  {name:<11} latest ({last['date']}): {top or 'CASH'}"
                  f"{' ...' if len(last['weights']) > 6 else ''}")
        for rj in r.rejected[:3]:
            print(f"  {name:<11} REJECT {rj['date']} {rj['side']} {rj['symbol']}: {rj['reasons']}")
    print("\nWARNING: Uses today's Shariah screen for all past dates -> results are optimistic. "
          "Not investment advice.")


def save_outputs(results: dict[str, BTResult], prefix: str = "backtest") -> None:
    first = next(iter(results.values()))
    eq = pd.concat([r.equity.rename(n) for n, r in results.items()] + [first.benchmark], axis=1)
    eq.to_csv(f"{prefix}_equity.csv")
    trades = [dict(t, strategy=n) for n, r in results.items() for t in r.trades]
    pd.DataFrame(trades).to_csv(f"{prefix}_trades.csv", index=False)
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        fig, (ax1, ax2) = plt.subplots(2, 1, figsize=(11, 7), sharex=True,
                                       gridspec_kw={"height_ratios": [3, 1]})
        for col in eq.columns:
            style = {"color": "#8b949e", "linestyle": "--"} if col == "benchmark" else {}
            ax1.plot(eq.index, eq[col], label=col, linewidth=1.4, **style)
            if col != "benchmark":
                dd = eq[col] / eq[col].cummax() - 1
                ax2.plot(dd.index, dd, linewidth=1)
        ax1.set_title("Halal strategies backtest (AAOIFI-screened universe)")
        ax1.legend()
        ax1.grid(alpha=0.3)
        ax2.set_ylabel("Drawdown")
        ax2.grid(alpha=0.3)
        fig.tight_layout()
        fig.savefig(f"{prefix}_chart.png", dpi=120)
        print(f"Saved {prefix}_equity.csv, {prefix}_trades.csv, {prefix}_chart.png")
    except ImportError:
        print(f"Saved {prefix}_equity.csv, {prefix}_trades.csv (pip install matplotlib for chart)")


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Halal strategies backtest")
    src = p.add_mutually_exclusive_group(required=True)
    src.add_argument("--screen-csv", help="results CSV from aaoifi_screener --out")
    src.add_argument("--symbols", nargs="+", help="symbols to test (skips screen — testing only)")
    src.add_argument("--prices-csv", help="offline price CSV")
    p.add_argument("--strategy", default="all", choices=STRATEGIES + ["all"])
    p.add_argument("--start", default="2016-01-01")
    p.add_argument("--end", default=None)
    p.add_argument("--top", type=int, default=5, help="N stocks for momentum / lowvol")
    p.add_argument("--max-weight", type=float, default=0.15, help="cap per stock for riskparity / equal")
    p.add_argument("--cash", type=float, default=1_000_000)
    add_market_args(p)
    a = p.parse_args(argv)

    if a.prices_csv:
        prices = load_prices_csv(a.prices_csv)
    else:
        syms = load_compliant_symbols(a.screen_csv) if a.screen_csv else a.symbols
        if not syms:
            print("No COMPLIANT symbols to test.")
            return 1
        thai = [s.endswith(".BK") for s in syms]
        if any(thai) and not all(thai):
            print("WARNING: Mixed THB and USD stocks — run one market at a time for correct results.")
            return 1
        print(f"Universe ({len(syms)}): {', '.join(syms)}")
        prices = load_prices_yf(syms, a.start, a.end)

    base = BTConfig(top_n=a.top, max_weight=a.max_weight, initial_cash=a.cash, **market_overrides(a))
    if len(prices) < base.lookback + 30:
        print("Not enough price history for the lookback window.")
        return 1
    names = STRATEGIES if a.strategy == "all" else [a.strategy]
    results = {n: run_backtest(prices, replace(base, strategy=n)) for n in names}
    print_comparison(results)
    save_outputs(results, out_prefix(a, "backtest"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
