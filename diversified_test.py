"""
Diversified test — "hold every compliant stock" strategies (equal / riskparity)

Questions:
  1. How often must we rebalance?   monthly vs quarterly vs yearly
  2. Does a drift band help?        skip resizing a stock if the change < band x portfolio
  3. Is holding ALL compliant stocks better than holding a random subset?
     (monkeys = random 20 or 40 stocks, equal weight, quarterly rebalance)
  4. Does it beat buy & hold in BOTH halves of the period?

Usage:
  python diversified_test.py --prices-csv us_prices_cache.csv --market us
  python diversified_test.py --prices-csv prices_cache.csv --market th
Not investment advice.
"""
from __future__ import annotations

import argparse
import sys
import time
from dataclasses import replace

import numpy as np
import pandas as pd

from backtest import BTConfig, add_market_args, load_prices_csv, market_overrides, out_prefix
from sweep import percentile_of
from turnover_test import run

FREQS = {"monthly": 1, "quarterly": 3, "yearly": 12}
BANDS = {"no band": 0.0, "band 0.3%": 0.003}
MONKEY_SIZES = [20, 40]


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Diversified strategies test")
    p.add_argument("--prices-csv", required=True)
    p.add_argument("--cash", type=float, default=1_000_000)
    p.add_argument("--monkeys", type=int, default=30)
    add_market_args(p)
    a = p.parse_args(argv)

    prices = load_prices_csv(a.prices_csv)
    n_stocks = prices.shape[1]
    base = BTConfig(initial_cash=a.cash, max_weight=0.15, **market_overrides(a))
    print(f"Universe: {n_stocks} stocks | commission {base.commission:.2%}/side, lot {base.lot_size}")
    t0 = time.time()

    rows = []
    for strat in ("equal", "riskparity"):
        for fname, f in FREQS.items():
            for bname, band in BANDS.items():
                r = run(prices, replace(base, strategy=strat, rebalance_months=f, drift_tolerance=band))
                r.update(strategy=strat, freq=fname, band=bname)
                rows.append(r)
    df = pd.DataFrame(rows)
    print(f"Strategy runs done ({time.time() - t0:.0f}s). Running monkeys...")

    monkeys = {}
    for n in [m for m in MONKEY_SIZES if m < n_stocks]:
        monkeys[n] = np.array([
            run(prices, replace(base, strategy="random", top_n=n, seed=s, rebalance_months=3,
                                max_weight=1.0))["sharpe_full"]
            for s in range(1, a.monkeys + 1)])
    print(f"Done ({time.time() - t0:.0f}s)\n")

    for c in ["full", "h1", "h2"]:
        df[f"beat_{c}"] = df[f"sharpe_{c}"] > df[f"bench_sharpe_{c}"]
    for n, ms in monkeys.items():
        df[f"vs_rand{n}"] = [percentile_of(v, ms) for v in df.sharpe_full]

    b = df.iloc[0]
    print(f"H1 = start -> {b.mid}, H2 = {b.mid} -> end")
    print(f"Buy & hold Sharpe: full {b.bench_sharpe_full:.2f} | H1 {b.bench_sharpe_h1:.2f} | "
          f"H2 {b.bench_sharpe_h2:.2f}\n")
    mcols = [f"vs_rand{n}" for n in monkeys]
    hdr = "".join(f"{'vsRand' + str(n):>10}" for n in monkeys)
    print(f"{'strategy':<11}{'rebalance':<11}{'band':<11}{'Sharpe':>7}{'H1':>7}{'H2':>7}{'CAGR':>8}"
          f"{'MaxDD':>8}{'trades/yr':>10}{'costs/yr':>11}{hdr}")
    flag = lambda ok: "*" if ok else " "
    for r in df.itertuples():
        mk = "".join(f"{getattr(r, c):>9.0f}%" for c in mcols)
        print(f"{r.strategy:<11}{r.freq:<11}{r.band:<11}{r.sharpe_full:>6.2f}{flag(r.beat_full)}"
              f"{r.sharpe_h1:>6.2f}{flag(r.beat_h1)}{r.sharpe_h2:>6.2f}{flag(r.beat_h2)}"
              f"{r.cagr_full:>8.1%}{r.maxdd_full:>8.1%}{r.trades / r.years:>10.0f}"
              f"{r.costs / r.years:>11,.0f}{mk}")
    print("  * = beats buy & hold Sharpe in that period;  vsRandN = % of random N-stock portfolios beaten")
    for n, ms in monkeys.items():
        print(f"  random {n} stocks (quarterly): median Sharpe {np.median(ms):.2f}, best {ms.max():.2f}")

    # ---------------- verdict
    df["both_halves"] = df.beat_h1 & df.beat_h2
    df["score"] = df.sharpe_full - 0.02 * (df.trades / df.years) / 100   # tiny tie-break for fewer trades
    good = df[df.beat_full]
    print("\nVERDICT")
    print(f"  Settings beating buy & hold (full period): {len(good)}/{len(df)}")
    print(f"  ... and in BOTH halves:                    {int(df.both_halves.sum())}/{len(df)}")
    if monkeys:
        best_m = mcols[-1]
        print(f"  Median rank vs random {list(monkeys)[-1]}-stock portfolios: {df[best_m].median():.0f}%")
    pick = df.sort_values("score", ascending=False).iloc[0]
    print(f"  Best: {pick.strategy} / {pick.freq} / {pick.band} -> Sharpe {pick.sharpe_full:.2f}, "
          f"{pick.trades / pick.years:.0f} trades/yr, costs {pick.costs / pick.years:,.0f}/yr")
    cheap = df[(df.sharpe_full >= pick.sharpe_full - 0.03)].sort_values("trades").iloc[0]
    if cheap.name != pick.name:
        print(f"  Almost as good, far fewer trades: {cheap.strategy} / {cheap.freq} / {cheap.band} -> "
              f"Sharpe {cheap.sharpe_full:.2f}, {cheap.trades / cheap.years:.0f} trades/yr")
    robust = df.both_halves.sum() >= len(df) / 2 and (not monkeys or df[mcols[-1]].median() >= 70)
    print("  -> ROBUST: diversification works across settings and periods." if robust else
          "  -> NOT ROBUST: results depend on the exact settings or period.")

    out = out_prefix(a, "diversified_results.csv")
    df.drop(columns=["score"]).to_csv(out, index=False)
    print(f"\nSaved {out}")
    print("WARNING: today's Shariah screen used for all past dates -> optimistic. Not investment advice.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
