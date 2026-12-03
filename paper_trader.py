"""
Phase 5 — Paper trading (fake money, real prices) for two markets

  Thai portfolio (default, paper.db)    : momentum top 5, 12-month, hold buffer to rank 8, lots of 100
  US portfolio   (--market us, paper_us.db): equal weight ALL compliant stocks, monthly check,
                                             0.3% drift band, fractional shares (0.01)

Commands (add --market us for the US portfolio):
  python paper_trader.py init --cash 1000000                 # Thai, once
  python paper_trader.py init --market us --cash 30000       # US, once (USD)
  python paper_trader.py run   [--market us]                 # every trading day
  python paper_trader.py status [--market us]
  python paper_trader.py report [--market us]

When to run (Bangkok time):
  Thai: after 17:30 on Thai trading days (market closes 16:30)
  US  : after 06:00 Tue-Sat (US market closes 04:00 BKK in winter, 03:00 in summer)

What `run` does:
  1. Downloads prices + dividends for the market's universe file
  2. Credits dividends of stocks held (minus withholding tax: TH 10%, US 15% with W-8BEN)
     and logs the PURIFICATION amount (dividend x impermissible-income ratio) for charity
  3. First run of each month: re-screens the universe (AAOIFI), computes targets from data up
     to YESTERDAY's close, trades at today's close. Every order passes trade_guard.
     Holdings that are no longer COMPLIANT are sold.
  4. Saves today's equity next to a buy & hold benchmark (equal-weight compliant basket bought on
     day one, same fees and dividend rules)

Storage: local SQLite files by default (paper.db / paper_us.db). If DATABASE_URL is set (Railway
Postgres), both portfolios live in one Postgres database, in schemas "th" and "us".

Not modelled: Thai tax on foreign income brought into Thailand, FX conversion costs.
Not investment advice. Have the Shariah methodology reviewed by a qualified scholar.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Callable, Optional

import pandas as pd

from aaoifi_screener import ScreenResult, load_yfinance, read_symbol_file, screen
from backtest import BTConfig, BTResult, _max_weight_for, _rebalance, target_weights
from storage import Store, default_target, is_postgres_url
from trade_guard import GuardConfig, Portfolio, ScreenInfo


@dataclass(frozen=True)
class MarketProfile:
    name: str
    cfg: BTConfig
    dividend_tax: float
    universe: str
    db: str
    currency: str
    default_cash: float
    qty_fmt: str


PROFILES = {
    "th": MarketProfile(
        name="th",
        cfg=BTConfig(strategy="momentum", top_n=5, mom_lookback=252, hold_rank=8, drift_tolerance=0.03,
                     lot_size=100, commission=0.0016, slippage=0.0005),
        dividend_tax=0.10, universe="universe_thai.txt", db="paper.db", currency="THB",
        default_cash=1_000_000, qty_fmt=",.0f"),
    "us": MarketProfile(
        name="us",
        cfg=BTConfig(strategy="equal", max_weight=0.15, drift_tolerance=0.003,
                     lot_size=0.01, commission=0.0010, slippage=0.0005),
        dividend_tax=0.15, universe="universe_us.txt", db="paper_us.db", currency="USD",
        default_cash=30_000, qty_fmt=",.2f"),
}
MAX_SCREEN_AGE_DAYS = 100

# --------------------------------------------------------------------------- market data
@dataclass
class MarketData:
    close: pd.DataFrame          # raw close (trading price)
    adj: pd.DataFrame            # adjusted close (signals)
    dividends: pd.DataFrame      # dividend per share on ex-date

    @property
    def asof(self) -> date:
        return self.close.dropna(how="all").index[-1].date()


def fetch_market(symbols: list[str], days: int = 500) -> MarketData:
    import yfinance as yf
    start = (date.today() - timedelta(days=days)).isoformat()
    df = yf.download(symbols, start=start, auto_adjust=False, actions=True, progress=False)

    def part(name):
        if name not in df.columns.get_level_values(0):
            return pd.DataFrame(0.0, index=df.index, columns=symbols)
        x = df[name]
        return x.to_frame(symbols[0]) if isinstance(x, pd.Series) else x

    close = part("Close").dropna(how="all")
    return MarketData(close=close, adj=part("Adj Close").reindex(close.index),
                      dividends=part("Dividends").reindex(close.index).fillna(0.0))


def screen_live(symbols: list[str]) -> list[ScreenResult]:
    return [screen(s) for s in load_yfinance(symbols)]


# --------------------------------------------------------------------------- daily step
@dataclass
class StepReport:
    asof: date
    dividends: list[str] = field(default_factory=list)
    rebalanced: bool = False
    trades: list[dict] = field(default_factory=list)
    rejected: list[dict] = field(default_factory=list)
    targets: list[str] = field(default_factory=list)
    n_targets: int = 0
    total: float = 0.0
    benchmark: float = 0.0


def _value(cash: float, holdings: dict[str, float], prices: pd.Series) -> float:
    return cash + sum(q * float(prices.get(s, 0.0) or 0.0) for s, q in holdings.items())


def _last_prices(md: MarketData) -> pd.Series:
    return md.close.ffill().iloc[-1]


def process_dividends(store: Store, md: MarketData, rep: StepReport, dividend_tax: float) -> None:
    last = store.get("last_dividend_date")
    screens = store.latest_screens()
    for book, cash_key in (("strategy", "cash"), ("benchmark", "bench_cash")):
        h = store.holdings(book)
        cash = store.get(cash_key, 0.0)
        for dt, row in md.dividends.iterrows():
            d = dt.date()
            if last and d <= date.fromisoformat(last):
                continue
            for sym, dps in row.items():
                if sym in h and dps and dps > 0:
                    net = h[sym] * float(dps) * (1 - dividend_tax)
                    rate = screens.get(sym, (None, None, None))[2]
                    purify = net * rate if rate is not None else None
                    inserted = store.insert_ignore("dividends", {
                        "date": d.isoformat(), "book": book, "symbol": sym, "qty": h[sym], "dps": float(dps),
                        "net_amount": net, "purification_rate": rate, "purification_amount": purify,
                        "donated": 0})
                    if inserted:
                        cash += net
                        if book == "strategy":
                            p = "unknown -> review" if purify is None else f"{purify:,.2f}"
                            rep.dividends.append(f"{d} {sym}: +{net:,.2f} net, purify {p}")
        store.set(cash_key, cash)
    store.set("last_dividend_date", md.asof.isoformat())


def maybe_rebalance(store: Store, md: MarketData, universe: list[str],
                    screen_fn: Callable[[list[str]], list[ScreenResult]],
                    rep: StepReport, cfg: BTConfig, force: bool = False) -> None:
    month = md.asof.strftime("%Y-%m")
    if not force and store.has_rebalance(month):
        return

    # 1) fresh Shariah screen
    results = screen_fn(universe)
    for r in results:
        store.upsert("screenings", {"date": md.asof.isoformat(), "symbol": r.symbol, "status": r.status.value,
                                    "debt_ratio": r.debt_ratio, "cash_ratio": r.cash_ratio,
                                    "impermissible_ratio": r.impermissible_ratio, "reasons": "; ".join(r.reasons)})
    compliant = [r.symbol for r in results if r.status.value == "COMPLIANT" and r.symbol in md.adj.columns]
    screens = {r.symbol: ScreenInfo(r.status.value, md.asof) for r in results}

    # 2) signal from data up to YESTERDAY's close (same as backtest), trade at today's close
    held = set(store.holdings("strategy"))
    adj = md.adj[compliant].ffill() if compliant else pd.DataFrame(index=md.adj.index)
    weights = target_weights(adj, len(adj) - 1, cfg, held) if compliant else {}
    if weights is None:
        weights = {}
        rep.targets = ["(not enough price history yet -> hold cash)"]

    prices = _last_prices(md)
    pf = Portfolio(cash=store.get("cash"), holdings=store.holdings("strategy"),
                   prices={s: float(p) for s, p in prices.items() if not math.isnan(p)})
    guard = GuardConfig(max_screen_age_days=MAX_SCREEN_AGE_DAYS,
                        max_position_fraction=min(1.0, _max_weight_for(cfg) + 0.05),
                        fee_buffer=cfg.commission + cfg.slippage)
    res = BTResult(equity=pd.Series(dtype=float), benchmark=pd.Series(dtype=float))
    _rebalance(pf, weights, screens, pd.Timestamp(md.asof), cfg, guard, res)

    store.set("cash", pf.cash)
    store.save_holdings("strategy", pf.holdings)
    for t in res.trades:
        store.insert("trades", {"date": str(t["date"]), "symbol": t["symbol"], "side": t["side"],
                                "qty": t["qty"], "price": t["price"], "fee": t["fee"]})
    for r in res.rejected:
        store.insert("rejected", {"date": str(r["date"]), "symbol": r["symbol"], "side": r["side"],
                                  "qty": r["qty"], "reasons": r["reasons"]})
    store.upsert("rebalances", {"month": month, "date": md.asof.isoformat(), "targets": json.dumps(weights)})

    # 3) benchmark: buy the compliant basket once, equal weight, same fees, then hold
    if not store.get("bench_started") and compliant:
        bcash = store.get("bench_cash")
        each = bcash * cfg.invest_fraction / len(compliant)
        bh = {}
        for s in compliant:
            p = float(prices.get(s, float("nan")))
            if p > 0:
                q = round(math.floor(each / p / cfg.lot_size + 1e-9) * cfg.lot_size, 6)
                cost = q * p * (1 + cfg.slippage) * (1 + cfg.commission)
                if q > 0 and cost <= bcash:
                    bh[s], bcash = q, bcash - cost
        store.save_holdings("benchmark", bh)
        store.set("bench_cash", bcash)
        store.set("bench_started", md.asof.isoformat())

    rep.rebalanced = True
    rep.trades, rep.rejected = res.trades, res.rejected
    rep.n_targets = len(weights)
    if not rep.targets:
        rep.targets = sorted(weights, key=weights.get, reverse=True) or ["CASH (no stocks selected)"]


PRICE_BACKFILL_DAYS = 60


def save_price_history(store: Store, closes: pd.DataFrame, symbols: set[str]) -> None:
    """Daily closes for the dashboard sparklines: backfill 60 days the first time, then only new days."""
    last = store.last_price_dates()
    for sym in symbols:
        if sym not in closes:
            continue
        col = closes[sym].dropna().iloc[-PRICE_BACKFILL_DAYS:]
        since = last.get(sym)
        for dt, v in col.items():
            d = dt.date().isoformat()
            if since and d <= since:
                continue
            store.upsert("prices", {"date": d, "symbol": sym, "close": round(float(v), 4)})


def daily_step(store: Store, md: MarketData, universe: list[str],
               screen_fn: Callable[[list[str]], list[ScreenResult]] = screen_live,
               force_rebalance: bool = False, profile: MarketProfile = PROFILES["th"]) -> StepReport:
    rep = StepReport(asof=md.asof)
    process_dividends(store, md, rep, profile.dividend_tax)
    maybe_rebalance(store, md, universe, screen_fn, rep, profile.cfg, force_rebalance)
    prices = _last_prices(md)
    h = store.holdings("strategy")
    cash = store.get("cash")
    rep.total = _value(cash, h, prices)
    rep.benchmark = _value(store.get("bench_cash"), store.holdings("benchmark"), prices)
    held_any = set(h) | set(store.holdings("benchmark"))
    store.set("last_prices", {s: round(float(prices[s]), 4) for s in held_any
                              if s in prices and not math.isnan(prices[s])})
    closes = md.close.ffill()
    save_price_history(store, closes, held_any)
    if len(closes) >= 2:   # previous close -> daily % change on the dashboard
        prev = closes.iloc[-2]
        store.set("prev_prices", {s: round(float(prev[s]), 4) for s in held_any
                                  if s in prev and not math.isnan(prev[s])})
    store.set("last_run", {"asof": md.asof.isoformat(), "rebalanced": rep.rebalanced,
                           "trades": len(rep.trades), "rejected": len(rep.rejected)})
    store.upsert("equity", {"date": md.asof.isoformat(), "cash": cash, "holdings_value": rep.total - cash,
                            "total": rep.total, "benchmark": rep.benchmark})
    store.commit()
    return rep


# --------------------------------------------------------------------------- CLI
def _target(a) -> tuple[MarketProfile, str]:
    prof = PROFILES[a.market]
    return prof, default_target(prof.db, a.db)


def _where(target: str, prof: MarketProfile) -> str:
    return f"Postgres schema '{prof.name}'" if is_postgres_url(target) else target


def _open(a) -> tuple[MarketProfile, Store]:
    prof, target = _target(a)
    store = Store(target, schema=prof.name)
    stored = store.get("market", "th")
    if store.get("cash") is not None and stored != prof.name:
        print(f"WARNING: {_where(target, prof)} belongs to market '{stored}', not '{prof.name}'.")
        sys.exit(1)
    return prof, store


def cmd_init(a) -> int:
    prof, target = _target(a)
    store = Store(target, schema=prof.name)
    if store.get("cash") is not None:
        if not a.reset:
            print(f"{_where(target, prof)} already initialised. Use --reset to start over.")
            return 1
        store.reset()
    cash = a.cash if a.cash is not None else prof.default_cash
    for k, v in [("market", prof.name), ("initial_cash", cash), ("cash", cash), ("bench_cash", cash),
                 ("universe_file", a.universe or prof.universe), ("start_date", date.today().isoformat())]:
        store.set(k, v)
    store.commit()
    print(f"Paper portfolio [{prof.name.upper()}] created in {_where(target, prof)}: {cash:,.0f} {prof.currency}. "
          f"Next: python paper_trader.py run{' --market us' if prof.name == 'us' else ''}")
    return 0


def cmd_run(a) -> int:
    prof, store = _open(a)
    if store.get("cash") is None:
        if not a.auto_init:
            print(f"Not initialised. Run: python paper_trader.py init{' --market us' if prof.name == 'us' else ''}")
            return 1
        # First cron run on a fresh database: create the portfolio with the market's default cash
        for k, v in [("market", prof.name), ("initial_cash", prof.default_cash), ("cash", prof.default_cash),
                     ("bench_cash", prof.default_cash), ("universe_file", prof.universe),
                     ("start_date", date.today().isoformat())]:
            store.set(k, v)
        store.commit()
        print(f"[{prof.name.upper()}] Auto-initialised paper portfolio: {prof.default_cash:,.0f} {prof.currency}")
    universe = read_symbol_file(store.get("universe_file"))
    print(f"[{prof.name.upper()}] Downloading prices for {len(universe)} symbols...")
    md = fetch_market(universe)
    rep = daily_step(store, md, universe, screen_fn=screen_live, force_rebalance=a.force_rebalance, profile=prof)
    _print_step(rep, store, prof)
    return 0


def _print_step(rep: StepReport, store: Store, prof: MarketProfile) -> None:
    init, cur = store.get("initial_cash"), prof.currency
    print(f"\n=== Paper trading [{prof.name.upper()}] {rep.asof} ===")
    for d in rep.dividends:
        print(f"  DIVIDEND {d}")
    if rep.rebalanced:
        tg = rep.targets if len(rep.targets) <= 10 else rep.targets[:10] + [f"... ({rep.n_targets} stocks)"]
        print(f"  Monthly rebalance. Targets: {', '.join(tg)}")
        for t in rep.trades[:40]:
            print(f"  {t['side']:<4} {t['symbol']:<10} {t['qty']:>10{prof.qty_fmt}} @ {t['price']:>10,.2f}"
                  f"  fee {t['fee']:,.2f}")
        if len(rep.trades) > 40:
            print(f"  ... {len(rep.trades) - 40} more trades (see paper_trader.py report)")
        for r in rep.rejected:
            print(f"  REJECTED {r['side']} {r['symbol']}: {r['reasons']}")
        if not rep.trades:
            print("  No trades needed.")
    else:
        print("  No rebalance today (already done this month).")
    print(f"  Strategy : {rep.total:>14,.2f} {cur} ({rep.total / init - 1:+.2%})")
    print(f"  Benchmark: {rep.benchmark:>14,.2f} {cur} ({rep.benchmark / init - 1:+.2%})")


def cmd_status(a) -> int:
    prof, store = _open(a)
    init, cur = store.get("initial_cash"), prof.currency
    if init is None:
        print("Not initialised.")
        return 1
    rows = store.query("SELECT date, total, benchmark FROM equity ORDER BY date DESC LIMIT 1")
    last = rows[0] if rows else None
    print(f"[{prof.name.upper()}] Started {store.get('start_date')} with {init:,.0f} {cur}")
    if last:
        print(f"As of {last[0]}: strategy {last[1]:,.2f} ({last[1] / init - 1:+.2%}) | "
              f"benchmark {last[2]:,.2f} ({last[2] / init - 1:+.2%})")
    print(f"Cash: {store.get('cash'):,.2f} {cur}")
    h = store.holdings("strategy")
    print(f"Holdings ({len(h)}):")
    for s, q in sorted(h.items()):
        print(f"  {s:<10} {q:>12{prof.qty_fmt}}")
    owed = store.scalar("SELECT COALESCE(SUM(purification_amount),0) FROM dividends "
                        "WHERE book='strategy' AND donated=0")
    print(f"Purification to donate: {owed:,.2f} {cur}")
    print(f"Trades: {store.count('trades')}  Rejected by guard: {store.count('rejected')}")
    return 0


def cmd_report(a) -> int:
    prof, store = _open(a)
    eq = store.read_df("SELECT * FROM equity ORDER BY date")
    if not eq.empty:
        eq["date"] = pd.to_datetime(eq["date"])
        eq = eq.set_index("date")
    if eq.empty:
        print("No data yet.")
        return 1
    pre = "paper" if prof.name == "th" else "paper_us"
    eq.to_csv(f"{pre}_equity.csv")
    store.read_df("SELECT * FROM trades ORDER BY id").to_csv(f"{pre}_trades.csv", index=False)
    store.read_df("SELECT * FROM dividends ORDER BY date").to_csv(f"{pre}_dividends.csv", index=False)
    label = "momentum top5" if prof.cfg.strategy == "momentum" else "equal weight + 0.3% band"
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        fig, ax = plt.subplots(figsize=(10, 4.5))
        ax.plot(eq.index, eq["total"], label=f"Strategy ({label})", color="#1f6feb")
        ax.plot(eq.index, eq["benchmark"], label="Buy & hold compliant basket", color="#8b949e", linestyle="--")
        ax.set_title(f"Paper trading [{prof.name.upper()}] — fake money, real prices ({prof.currency})")
        ax.legend()
        ax.grid(alpha=0.3)
        fig.tight_layout()
        fig.savefig(f"{pre}_chart.png", dpi=120)
    except ImportError:
        pass
    print(f"Saved {pre}_equity.csv, {pre}_trades.csv, {pre}_dividends.csv, {pre}_chart.png")
    return 0


def main(argv=None) -> int:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--market", choices=list(PROFILES), default="th")
    common.add_argument("--db", default=None,
                        help="SQLite file or postgresql:// URL (default: $DATABASE_URL, else paper.db / paper_us.db)")
    p = argparse.ArgumentParser(description="Halal paper trader (TH / US)")
    sub = p.add_subparsers(dest="cmd", required=True)
    pi = sub.add_parser("init", parents=[common])
    pi.add_argument("--cash", type=float, default=None)
    pi.add_argument("--universe", default=None)
    pi.add_argument("--reset", action="store_true")
    pr = sub.add_parser("run", parents=[common])
    pr.add_argument("--force-rebalance", action="store_true")
    pr.add_argument("--auto-init", action="store_true",
                    help="create the portfolio (default cash) if it does not exist yet - for cron on Railway")
    sub.add_parser("status", parents=[common])
    sub.add_parser("report", parents=[common])
    a = p.parse_args(argv)
    return {"init": cmd_init, "run": cmd_run, "status": cmd_status, "report": cmd_report}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
