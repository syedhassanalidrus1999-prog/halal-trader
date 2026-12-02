"""
Robustness test — "is it a fluke?"

Three checks on the AAOIFI-screened universe:
  1. Parameter sweep : momentum with top N in {3,5,8,10} x lookback {6,9,12 months},
                       lowvol with top N in {3,5,8,10}, riskparity, equal
  2. Sub-periods     : first half vs second half of the test period
  3. Monkey test     : many random portfolios (same N, same rules, same fees).
                       A real edge should beat most monkeys, in most settings.

Usage:
  python sweep.py --screen-csv thai.csv --market th
  python sweep.py --screen-csv us.csv --market us         # outputs us_sweep_*.csv, us_prices_cache.csv
  python sweep.py --prices-csv us_prices_cache.csv --market us --monkeys 50
Prices are downloaded once and cached (<market>_prices_cache.csv).
Not investment advice.
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from dataclasses import replace

import numpy as np
import pandas as pd

from backtest import (BTConfig, add_market_args, load_compliant_symbols, load_prices_csv, load_prices_yf,
                      market_overrides, metrics, out_prefix, run_backtest)

TOPS = [3, 5, 8, 10]
MOM_LOOKBACKS = {"6m": 126, "9m": 189, "12m": 252}


def period_metrics(equity: pd.Series, benchmark: pd.Series) -> dict:
    mid = equity.index[len(equity) // 2]
    out = {}
    for name, sl in [("full", slice(None)), ("h1", slice(None, mid)), ("h2", slice(mid, None))]:
        m, b = metrics(equity.loc[sl]), metrics(benchmark.loc[sl])
        out[f"sharpe_{name}"] = m["sharpe"]
        out[f"bench_sharpe_{name}"] = b["sharpe"]
        out[f"cagr_{name}"] = m["cagr"]
        out[f"maxdd_{name}"] = m["max_drawdown"]
    out["mid"] = mid.date()
    return out


def run_variant(prices, base: BTConfig, label: str, **kw) -> dict:
    cfg = replace(base, **kw)
    res = run_backtest(prices, cfg)
    row = {"variant": label, "strategy": cfg.strategy, "top": cfg.top_n,
           "trades": len(res.trades), "rejected": len(res.rejected)}
    row.update(period_metrics(res.equity, res.benchmark))
    return row


def percentile_of(value: float, dist: np.ndarray) -> float:
    return float((dist < value).mean() * 100)


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Robustness / fluke test")
    src = p.add_mutually_exclusive_group(required=True)
    src.add_argument("--screen-csv")
    src.add_argument("--prices-csv")
    p.add_argument("--start", default="2016-01-01")
    p.add_argument("--cash", type=float, default=1_000_000)
    p.add_argument("--monkeys", type=int, default=30, help="random portfolios per N")
    add_market_args(p)
    a = p.parse_args(argv)

    if a.prices_csv:
        prices = load_prices_csv(a.prices_csv)
    else:
        syms = load_compliant_symbols(a.screen_csv)
        print(f"Downloading prices for {len(syms)} symbols...")
        prices = load_prices_yf(syms, a.start, None)
        cache = out_prefix(a, "prices_cache.csv")
        prices.to_csv(cache)
        print(f"Cached to {cache} (use --prices-csv {cache} next time)")

    base = BTConfig(initial_cash=a.cash, **market_overrides(a))
    print(f"Costs: commission {base.commission:.2%}/side, slippage {base.slippage:.2%}, lot {base.lot_size}")
    t0 = time.time()
    rows = []

    # 1) parameter sweep
    for top in TOPS:
        for lb_name, lb in MOM_LOOKBACKS.items():
            rows.append(run_variant(prices, base, f"momentum top{top} {lb_name}",
                                    strategy="momentum", top_n=top, mom_lookback=lb))
    for top in TOPS:
        rows.append(run_variant(prices, base, f"lowvol top{top}", strategy="lowvol", top_n=top))
    rows.append(run_variant(prices, base, "riskparity", strategy="riskparity"))
    rows.append(run_variant(prices, base, "equal", strategy="equal"))
    print(f"Sweep done ({len(rows)} variants, {time.time() - t0:.0f}s). Running monkeys...")

    # 2) monkey test
    monkeys: dict[int, pd.DataFrame] = {}
    for top in TOPS:
        mrows = [run_variant(prices, base, f"random top{top} #{s}", strategy="random", top_n=top, seed=s)
                 for s in range(1, a.monkeys + 1)]
        monkeys[top] = pd.DataFrame(mrows)
    print(f"Monkeys done ({time.time() - t0:.0f}s total)\n")

    df = pd.DataFrame(rows)
    for col in ["full", "h1", "h2"]:
        df[f"beat_bench_{col}"] = df[f"sharpe_{col}"] > df[f"bench_sharpe_{col}"]
    df["monkey_pct"] = [
        percentile_of(r.sharpe_full, monkeys[r.top]["sharpe_full"].to_numpy())
        if r.strategy in ("momentum", "lowvol") else np.nan
        for r in df.itertuples()
    ]

    # ---------------- report
    mid = df["mid"].iloc[0]
    print(f"Sub-periods: H1 = start -> {mid}, H2 = {mid} -> end")
    print(f"Benchmark Sharpe: full {df.bench_sharpe_full.iloc[0]:.2f} | "
          f"H1 {df.bench_sharpe_h1.iloc[0]:.2f} | H2 {df.bench_sharpe_h2.iloc[0]:.2f}\n")
    print(f"{'variant':<24}{'Sharpe':>7}{'H1':>7}{'H2':>7}{'CAGR':>8}{'MaxDD':>8}{'vsMonkey':>10}")
    for r in df.itertuples():
        mk = "" if np.isnan(r.monkey_pct) else f"{r.monkey_pct:>8.0f}%"
        flag = lambda ok: "*" if ok else " "
        print(f"{r.variant:<24}{r.sharpe_full:>6.2f}{flag(r.beat_bench_full)}"
              f"{r.sharpe_h1:>6.2f}{flag(r.beat_bench_h1)}{r.sharpe_h2:>6.2f}{flag(r.beat_bench_h2)}"
              f"{r.cagr_full:>8.1%}{r.maxdd_full:>8.1%}{mk:>10}")
    print("  * = beats buy & hold benchmark Sharpe in that period")
    print("  vsMonkey = % of random portfolios (same N) this variant beats on Sharpe\n")

    print("Monkey Sharpe distribution (full period):")
    for top, m in monkeys.items():
        s = m["sharpe_full"]
        print(f"  random top{top:<3} median {s.median():.2f}  "
              f"(25%-75%: {s.quantile(.25):.2f} to {s.quantile(.75):.2f}, best {s.max():.2f})")

    # ---------------- verdict
    mom = df[df.strategy == "momentum"]
    n = len(mom)
    beat_all3 = int((mom.beat_bench_full & mom.beat_bench_h1 & mom.beat_bench_h2).sum())
    med_pct = mom.monkey_pct.median()
    print("\nVERDICT (momentum, %d variants)" % n)
    print(f"  Beat benchmark in full period : {int(mom.beat_bench_full.sum())}/{n}")
    print(f"  Beat benchmark in H1 AND H2   : {beat_all3}/{n}")
    print(f"  Median rank vs monkeys        : {med_pct:.0f}%")
    if med_pct >= 90 and beat_all3 >= n * 0.6:
        print("  -> STRONG evidence of a real edge (still verify with paper trading)")
    elif med_pct >= 70:
        print("  -> WEAK evidence: some edge, not robust yet")
    else:
        print("  -> LIKELY LUCK: not clearly better than random picks")

    names = [out_prefix(a, n) for n in ("sweep_results.csv", "sweep_monkeys.csv", "sweep_chart.png")]
    df.to_csv(names[0], index=False)
    pd.concat(monkeys.values()).to_csv(names[1], index=False)
    _chart(df, monkeys, names[2])
    print(f"\nSaved {', '.join(names)}")
    print("WARNING: today's Shariah screen used for all past dates -> optimistic. Not investment advice.")
    return 0


def _chart(df: pd.DataFrame, monkeys: dict[int, pd.DataFrame], path: str = "sweep_chart.png") -> None:
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except ImportError:
        return
    fig, axes = plt.subplots(1, len(monkeys), figsize=(4 * len(monkeys), 3.6), sharey=True)
    bench = df.bench_sharpe_full.iloc[0]
    for ax, (top, m) in zip(axes, monkeys.items()):
        ax.hist(m["sharpe_full"], bins=12, color="#c9d1d9", edgecolor="#8b949e", label="random (monkeys)")
        for r in df[(df.top == top) & (df.strategy == "momentum")].itertuples():
            ax.axvline(r.sharpe_full, color="#1f6feb", linewidth=1.6)
        lv = df[(df.top == top) & (df.strategy == "lowvol")]
        if not lv.empty:
            ax.axvline(lv.sharpe_full.iloc[0], color="#2da44e", linewidth=1.6, linestyle="-.")
        ax.axvline(bench, color="#d1242f", linestyle="--", linewidth=1.4)
        ax.set_title(f"N = {top}")
        ax.set_xlabel("Sharpe (full period)")
    axes[0].set_ylabel("count of random portfolios")
    from matplotlib.lines import Line2D
    handles = [Line2D([], [], color="#1f6feb", label="momentum (6/9/12m)"),
               Line2D([], [], color="#2da44e", linestyle="-.", label="lowvol"),
               Line2D([], [], color="#d1242f", linestyle="--", label="buy & hold"),
               plt.Rectangle((0, 0), 1, 1, color="#c9d1d9", label="random picks")]
    fig.legend(handles=handles, loc="upper center", ncol=4, frameon=False)
    fig.tight_layout(rect=(0, 0, 1, 0.9))
    fig.savefig(path, dpi=120)


if __name__ == "__main__":
    sys.exit(main())
