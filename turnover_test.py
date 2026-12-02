"""
Turnover test — does trading less make momentum top-N beat buy & hold?

Compares 4 settings for momentum (6/9/12-month lookbacks):
  A  monthly                          (current baseline)
  B  quarterly                        (rebalance every 3 months)
  C  monthly   + hold buffer          (keep a holding while rank <= N+3, skip small resizes)
  D  quarterly + hold buffer
and shows trading costs, Sharpe in both halves, and rank vs random portfolios
(monkeys) that rebalance at the same frequency.

Usage:
  python turnover_test.py --prices-csv prices_cache.csv --market th
  python turnover_test.py --prices-csv us_prices_cache.csv --market us
Not investment advice.
"""
from __future__ import annotations

import argparse
import sys
import time
from dataclasses import replace

import numpy as np
import pandas as pd

from backtest import BTConfig, add_market_args, load_prices_csv, market_overrides, out_prefix, run_backtest
from sweep import percentile_of, period_metrics

LOOKBACKS = {"6m": 126, "9m": 189, "12m": 252}


def settings(top: int) -> dict[str, dict]:
    buf = {"hold_rank": top + 3, "drift_tolerance": 0.03}
    return {
        "A monthly": {"rebalance_months": 1},
        "B quarterly": {"rebalance_months": 3},
        "C monthly+buffer": {"rebalance_months": 1, **buf},
        "D quarterly+buffer": {"rebalance_months": 3, **buf},
    }


def run(prices, cfg: BTConfig) -> dict:
    res = run_backtest(prices, cfg)
    traded = sum(t["qty"] * t["price"] for t in res.trades)
    fees = sum(t["fee"] for t in res.trades)
    row = {"trades": len(res.trades), "rejected": len(res.rejected),
           "costs": fees + traded * cfg.slippage,
           "years": len(res.equity) / 252}
    row.update(period_metrics(res.equity, res.benchmark))
    return row


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Turnover test")
    p.add_argument("--prices-csv", required=True, help="e.g. prices_cache.csv from sweep.py")
    p.add_argument("--top", type=int, default=5)
    p.add_argument("--cash", type=float, default=1_000_000)
    p.add_argument("--monkeys", type=int, default=30)
    add_market_args(p)
    a = p.parse_args(argv)

    prices = load_prices_csv(a.prices_csv)
    base = BTConfig(strategy="momentum", top_n=a.top, initial_cash=a.cash, **market_overrides(a))
    t0 = time.time()

    rows = []
    for sname, kw in settings(a.top).items():
        for lb_name, lb in LOOKBACKS.items():
            r = run(prices, replace(base, mom_lookback=lb, **kw))
            r.update(setting=sname, lookback=lb_name, rebalance_months=kw["rebalance_months"])
            rows.append(r)
    df = pd.DataFrame(rows)
    print(f"Momentum runs done ({time.time() - t0:.0f}s). Running monkeys...")

    monkey_sharpes = {}
    for freq in (1, 3):
        ms = [run(prices, replace(base, strategy="random", seed=s, rebalance_months=freq))["sharpe_full"]
              for s in range(1, a.monkeys + 1)]
        monkey_sharpes[freq] = np.array(ms)
    print(f"Done ({time.time() - t0:.0f}s)\n")

    df["vs_monkey"] = [percentile_of(r.sharpe_full, monkey_sharpes[r.rebalance_months]) for r in df.itertuples()]
    for c in ["full", "h1", "h2"]:
        df[f"beat_{c}"] = df[f"sharpe_{c}"] > df[f"bench_sharpe_{c}"]

    b = df.iloc[0]
    print(f"Momentum top{a.top}  |  H1 = start -> {b.mid}, H2 = {b.mid} -> end")
    print(f"Buy & hold Sharpe: full {b.bench_sharpe_full:.2f} | H1 {b.bench_sharpe_h1:.2f} | H2 {b.bench_sharpe_h2:.2f}\n")
    print(f"{'setting':<20}{'look':>5}{'Sharpe':>8}{'H1':>7}{'H2':>7}{'CAGR':>8}{'MaxDD':>8}"
          f"{'trades/yr':>10}{'costs/yr':>11}{'vsMonkey':>10}")
    flag = lambda ok: "*" if ok else " "
    for r in df.itertuples():
        print(f"{r.setting:<20}{r.lookback:>5}{r.sharpe_full:>7.2f}{flag(r.beat_full)}"
              f"{r.sharpe_h1:>6.2f}{flag(r.beat_h1)}{r.sharpe_h2:>6.2f}{flag(r.beat_h2)}"
              f"{r.cagr_full:>8.1%}{r.maxdd_full:>8.1%}{r.trades / r.years:>10.0f}"
              f"{r.costs / r.years:>11,.0f}{r.vs_monkey:>9.0f}%")
    print("  * = beats buy & hold Sharpe in that period;  costs = commission + slippage (per year, in the market's currency)")
    for freq, ms in monkey_sharpes.items():
        print(f"  monkeys ({'monthly' if freq == 1 else 'quarterly'}): median Sharpe {np.median(ms):.2f}, best {ms.max():.2f}")

    print("\nSUMMARY by setting (average over 6/9/12m lookbacks)")
    print(f"{'setting':<20}{'Sharpe':>8}{'CAGR':>8}{'MaxDD':>8}{'trades/yr':>10}{'beat B&H both halves':>23}{'vsMonkey':>10}")
    summ = []
    for sname, g in df.groupby("setting", sort=False):
        both = int((g.beat_h1 & g.beat_h2).sum())
        summ.append((sname, g.sharpe_full.mean(), g.cagr_full.mean(), g.maxdd_full.mean(),
                     (g.trades / g.years).mean(), both, g.vs_monkey.mean()))
        print(f"{sname:<20}{g.sharpe_full.mean():>8.2f}{g.cagr_full.mean():>8.1%}{g.maxdd_full.mean():>8.1%}"
              f"{(g.trades / g.years).mean():>10.0f}{f'{both}/{len(g)}':>23}{g.vs_monkey.mean():>9.0f}%")

    best = max(summ, key=lambda x: x[1])
    base_row = summ[0]
    print(f"\nBest setting: {best[0]} (avg Sharpe {best[1]:.2f} vs baseline {base_row[1]:.2f}, "
          f"buy & hold {b.bench_sharpe_full:.2f})")
    margin = best[1] - b.bench_sharpe_full
    if best[5] >= 2 and margin >= 0.10 and best[6] >= 85:
        print("-> PROMISING: clearly beats buy & hold, consistent across lookbacks and both halves.")
    elif best[6] >= 85 and abs(margin) < 0.10:
        print("-> BEATS RANDOM PICKS, but only TIES buy & hold (Sharpe gap < 0.10).")
    elif best[1] > base_row[1]:
        print("-> IMPROVED vs baseline, but still not clearly better than buy & hold.")
    else:
        print("-> NO IMPROVEMENT from trading less.")

    out = out_prefix(a, "turnover_results.csv")
    df.to_csv(out, index=False)
    print(f"\nSaved {out}")
    print("WARNING: today's Shariah screen used for all past dates -> optimistic. Not investment advice.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
