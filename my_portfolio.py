"""
My real portfolio (held at the broker, e.g. Dime) — tracking + monthly advice. It never places orders.

What it does each run:
  1. values the holdings in my_portfolio.json (USD and THB)
  2. screens every stock with the AAOIFI screener (ETFs in "funds" are trusted to their own Shariah board)
  3. measures progress to the goal (e.g. 100,000 THB) and how many months are left with the monthly DCA
  4. writes "what to do this month": sell non-compliant stocks, review unclear ones, buy the DCA target

Holdings and settings live in the database (table my_holdings + meta) and are edited on the dashboard
(/me: record a trade, fix a holding, change the goal). my_portfolio.json (or env MY_PORTFOLIO_JSON) is only
read once, to seed an empty database. A holding with "qty": null there gets its share count estimated from
"value_usd" at the close of "value_date".

  python my_portfolio.py run       # fetch prices, screen, save snapshot + advice
  python my_portfolio.py status    # print the latest snapshot
Storage: DATABASE_URL (Postgres schema "mine") or the local file mine.db.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import dataclass, field
from datetime import date
from typing import Callable, Optional

import pandas as pd

from aaoifi_screener import ScreenResult, Status
from storage import Store, default_target

SCHEMA = "mine"
FX_SYMBOL = "THB=X"          # Yahoo: THB per 1 USD
GROWTH_CASES = {"flat": 0.0, "avg": 0.08}   # yearly return assumptions for the projection (not a forecast)

DDL = {
    "my_snapshots": [("date", "TEXT"), ("total_usd", "REAL"), ("total_thb", "REAL"), ("fx", "REAL"),
                     ("cost_usd", "REAL"), ("goal_thb", "REAL")],
    "my_positions": [("date", "TEXT"), ("symbol", "TEXT"), ("qty", "REAL"), ("qty_estimated", "INTEGER"),
                     ("price", "REAL"), ("value_usd", "REAL"), ("cost_usd", "REAL"), ("status", "TEXT"),
                     ("debt_ratio", "REAL"), ("cash_ratio", "REAL"), ("impermissible_ratio", "REAL"),
                     ("reasons", "TEXT")],
    "my_advice": [("date", "TEXT"), ("payload", "TEXT")],
    "my_holdings": [("bucket", "TEXT NOT NULL DEFAULT 'me'"), ("symbol", "TEXT"), ("qty", "REAL"), ("cost_usd", "REAL"),
                    ("estimated", "INTEGER")],
    "my_buckets": [("id", "TEXT"), ("name", "TEXT"), ("goal_thb", "REAL"), ("dca_thb", "REAL"), ("dca_target", "TEXT"),
                   ("satellite_pct", "REAL DEFAULT 0"), ("sort", "INTEGER DEFAULT 0"), ("created_at", "TEXT")],
    "my_bucket_snapshots": [("date", "TEXT"), ("bucket", "TEXT"), ("total_usd", "REAL"), ("total_thb", "REAL"),
                            ("cost_usd", "REAL"), ("goal_thb", "REAL")],
}
PKS = {"my_snapshots": ["date"], "my_positions": ["date", "symbol"], "my_advice": ["date"], "my_holdings": ["bucket", "symbol"],
       "my_buckets": ["id"], "my_bucket_snapshots": ["date", "bucket"]}
SETTING_KEYS = ("name", "goal_thb", "dca_thb", "dca_target", "funds", "max_weight_warn")


# --------------------------------------------------------------------------- config
def load_config(path: str = "my_portfolio.json") -> dict:
    raw = os.environ.get("MY_PORTFOLIO_JSON")
    cfg = json.loads(raw) if raw else json.load(open(path, encoding="utf-8"))
    for h in cfg["holdings"]:
        h["symbol"] = h["symbol"].strip().upper()
    cfg.setdefault("funds", [])
    cfg.setdefault("max_weight_warn", 0.35)
    cfg["funds"] = [s.upper() for s in cfg["funds"]] + [cfg["dca_target"].upper()]
    return cfg


# --------------------------------------------------------------------------- maths
def months_to_goal(value: float, goal: float, monthly: float, yearly_return: float, cap: int = 600) -> Optional[int]:
    """Months until value >= goal, adding `monthly` at the end of each month."""
    m = (1 + yearly_return) ** (1 / 12) - 1
    v, n = value, 0
    while v < goal:
        if n >= cap:
            return None
        v = v * (1 + m) + monthly
        n += 1
    return n


def projection(value: float, monthly: float, yearly_return: float, months: int) -> list[float]:
    m = (1 + yearly_return) ** (1 / 12) - 1
    out, v = [value], value
    for _ in range(months):
        v = v * (1 + m) + monthly
        out.append(v)
    return out


def add_months(d: date, n: int) -> date:
    y, mo = divmod(d.month - 1 + n, 12)
    return date(d.year + y, mo + 1, 1)


# --------------------------------------------------------------------------- one run
@dataclass
class Position:
    symbol: str
    qty: float
    qty_estimated: bool
    price: float
    cost_usd: float
    status: str
    is_fund: bool
    screen: Optional[ScreenResult] = None

    @property
    def value(self) -> float:
        return self.qty * self.price


@dataclass
class Snapshot:
    asof: date
    fx: float
    positions: list[Position]
    goal_thb: float
    dca_thb: float
    advice: list[dict] = field(default_factory=list)
    eta: dict = field(default_factory=dict)
    cash_usd: float = 0.0           # dividends received and not yet reinvested

    @property
    def total_usd(self) -> float:
        return sum(p.value for p in self.positions) + self.cash_usd

    @property
    def total_thb(self) -> float:
        return self.total_usd * self.fx

    @property
    def cost_usd(self) -> float:
        return sum(p.cost_usd for p in self.positions)


def _price_on(closes: pd.Series, d: date) -> float:
    s = closes.dropna()
    s = s[s.index <= pd.Timestamp(d)]
    if s.empty:
        raise ValueError(f"no price for {closes.name} on or before {d}")
    return float(s.iloc[-1])


def build_snapshot(cfg: dict, closes: pd.DataFrame, screen_fn: Callable[[list[str]], list[ScreenResult]],
                   cash_usd: float = 0.0) -> Snapshot:
    closes = closes.sort_index().ffill()
    prices = closes.drop(columns=[FX_SYMBOL, "GC=F"], errors="ignore").dropna(how="all")
    asof = (prices.index[-1] if not prices.empty else closes[FX_SYMBOL].dropna().index[-1]).date()
    fx = float(closes[FX_SYMBOL].dropna().iloc[-1])
    funds = set(cfg["funds"])
    stocks = [h["symbol"] for h in cfg["holdings"] if h["symbol"] not in funds]
    screens = {r.symbol: r for r in screen_fn(stocks)} if stocks else {}

    positions = []
    for h in cfg["holdings"]:
        s = h["symbol"]
        price = float(closes[s].dropna().iloc[-1])
        if h.get("qty") in (None, "", 0):
            est, qty = True, float(h["value_usd"]) / _price_on(closes[s], date.fromisoformat(cfg["value_date"]))
        else:
            est, qty = bool(h.get("estimated")), float(h["qty"])
        if s in funds:
            status, scr = "FUND", None
        else:
            scr = screens.get(s)
            status = scr.status.value if scr else Status.NEEDS_REVIEW.value
        positions.append(Position(s, qty, est, price, float(h.get("cost_usd") or 0), status, s in funds, scr))

    snap = Snapshot(asof, fx, positions, float(cfg["goal_thb"]), float(cfg["dca_thb"]), cash_usd=cash_usd)
    snap.eta = {k: months_to_goal(snap.total_thb, snap.goal_thb, snap.dca_thb, r) for k, r in GROWTH_CASES.items()}
    snap.advice = make_advice(snap, cfg)
    return snap


def make_advice(snap: Snapshot, cfg: dict) -> list[dict]:
    out = []
    target = cfg["dca_target"].upper()
    total = (snap.total_usd - snap.cash_usd) or 1
    freed = 0.0
    for p in snap.positions:
        why = "; ".join(p.screen.reasons) if p.screen and p.screen.reasons else ""
        if p.status == Status.NOT_COMPLIANT.value:
            freed += p.value
            out.append({"kind": "sell", "symbol": p.symbol, "usd": round(p.value, 2),
                        "text": f"ขาย {p.symbol} ทั้งหมด (~{p.value:,.2f} USD) เพราะไม่ผ่านเกณฑ์ AAOIFI" + (f": {why}" if why else "")})
        elif p.status == Status.NEEDS_REVIEW.value:
            out.append({"kind": "review", "symbol": p.symbol,
                        "text": f"{p.symbol} ข้อมูลไม่พอจะตัดสิน: อย่าซื้อเพิ่ม และตรวจงบการเงินเอง" + (f" ({why})" if why else "")})
    if freed:
        out.append({"kind": "buy", "symbol": target, "usd": round(freed, 2),
                    "text": f"เอาเงินที่ขายได้ (~{freed:,.2f} USD) ไปซื้อ {target}"})
    dca_usd = snap.dca_thb / snap.fx
    out.append({"kind": "buy", "symbol": target, "usd": round(dca_usd, 2), "thb": snap.dca_thb,
                "text": f"DCA เดือนนี้: ซื้อ {target} {snap.dca_thb:,.0f} บาท (~{dca_usd:,.2f} USD)"})
    for p in snap.positions:
        w = p.value / total
        if w > cfg["max_weight_warn"] and not p.is_fund:
            out.append({"kind": "warn", "symbol": p.symbol,
                        "text": f"{p.symbol} คิดเป็น {w:.0%} ของพอร์ต ไม่ต้องขาย แต่อย่าซื้อเพิ่ม ให้เงินใหม่ช่วยเกลี่ยสัดส่วน"})
    if any(p.qty_estimated for p in snap.positions):
        out.append({"kind": "info", "text": "จำนวนหุ้นบางตัวเป็นค่าประมาณ แก้ให้ตรงกับแอปได้ในหน้า dashboard (แก้ยอดถือ)"})
    return out


# --------------------------------------------------------------------------- storage
def open_store(target: str) -> Store:
    st = Store(target, schema=SCHEMA)
    for t, cols in DDL.items():
        parts = [f"{n} {'DOUBLE PRECISION' if (st.pg and ty == 'REAL') else ty}" for n, ty in cols]
        st.execute(f"CREATE TABLE IF NOT EXISTS {t} ({', '.join(parts)}, PRIMARY KEY ({', '.join(PKS[t])}))")
    idcol = "id SERIAL PRIMARY KEY" if st.pg else "id INTEGER PRIMARY KEY AUTOINCREMENT"
    real = "DOUBLE PRECISION" if st.pg else "REAL"
    st.execute(f"CREATE TABLE IF NOT EXISTS my_trades ({idcol}, bucket TEXT NOT NULL DEFAULT 'me', date TEXT, symbol TEXT, "
               f"side TEXT, qty {real}, price_usd {real}, fee_usd {real}, realized_usd {real}, created_at TEXT)")
    migrate_buckets(st)
    st.commit()
    return st


def migrate_buckets(st: Store) -> None:
    """Older databases had one portfolio: give holdings/trades/dividends a bucket column ("me")."""
    # ALTER TABLE locks the table even when there is nothing to change, so only run it when needed
    if st.pg:
        if "bucket" not in st._columns("my_holdings"):
            st.execute("ALTER TABLE my_holdings ADD COLUMN bucket TEXT NOT NULL DEFAULT 'me'")
        pk = [r[0] for r in st.query(
            "SELECT a.attname FROM pg_index i JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = ANY(i.indkey) "
            "WHERE i.indrelid = 'my_holdings'::regclass AND i.indisprimary")]
        if pk == ["symbol"]:
            st.execute("ALTER TABLE my_holdings DROP CONSTRAINT IF EXISTS my_holdings_pkey")
            st.execute("ALTER TABLE my_holdings ADD PRIMARY KEY (bucket, symbol)")
        for t in ("my_trades", "my_dividends"):
            if st.has_table(t) and "bucket" not in st._columns(t):
                st.execute(f"ALTER TABLE {t} ADD COLUMN bucket TEXT NOT NULL DEFAULT 'me'")
    else:
        if "bucket" not in st._columns("my_holdings"):
            st.execute("ALTER TABLE my_holdings RENAME TO my_holdings_old")
            st.execute("CREATE TABLE my_holdings (bucket TEXT NOT NULL DEFAULT 'me', symbol TEXT, qty REAL, cost_usd REAL, "
                       "estimated INTEGER, PRIMARY KEY (bucket, symbol))")
            st.execute("INSERT INTO my_holdings (bucket, symbol, qty, cost_usd, estimated) "
                       "SELECT 'me', symbol, qty, cost_usd, estimated FROM my_holdings_old")
            st.execute("DROP TABLE my_holdings_old")
        for t in ("my_trades", "my_dividends"):
            if st.has_table(t) and "bucket" not in st._columns(t):
                st.execute(f"ALTER TABLE {t} ADD COLUMN bucket TEXT NOT NULL DEFAULT 'me'")
    if not st.scalar("SELECT COUNT(*) FROM my_buckets WHERE id='me'"):
        _upsert(st, "my_buckets", {"id": "me", "name": "ของฉัน", "goal_thb": float(st.get("goal_thb") or 100000),
                                   "dca_thb": float(st.get("dca_thb") or 0), "dca_target": (st.get("dca_target") or "SPUS").upper(),
                                   "satellite_pct": float(st.get("satellite_pct") or 0), "sort": 0, "created_at": ""})


def seed_from_config(st: Store, cfg: dict, closes: pd.DataFrame) -> None:
    """Copy the JSON file into the database once (estimating qty where it is null)."""
    for h in cfg["holdings"]:
        est = h.get("qty") in (None, "", 0)
        qty = (float(h["value_usd"]) / _price_on(closes[h["symbol"]], date.fromisoformat(cfg["value_date"]))) if est \
            else float(h["qty"])
        _upsert(st, "my_holdings", {"bucket": "me", "symbol": h["symbol"], "qty": qty,
                                    "cost_usd": float(h.get("cost_usd") or 0), "estimated": int(est)})
    for k in SETTING_KEYS:
        if k in cfg:
            st.set(k, [f for f in cfg[k] if f != cfg["dca_target"].upper()] if k == "funds" else cfg[k])
    _upsert(st, "my_buckets", {"id": "me", "name": "ของฉัน", "goal_thb": float(cfg["goal_thb"]), "dca_thb": float(cfg["dca_thb"]),
                               "dca_target": cfg["dca_target"].upper(), "satellite_pct": 0.0, "sort": 0, "created_at": ""})
    st.set("seeded", True)
    st.commit()


def load_buckets(st: Store) -> list[dict]:
    rows = st.query("SELECT id, name, goal_thb, dca_thb, dca_target, satellite_pct FROM my_buckets ORDER BY sort, created_at")
    return [{"id": i, "name": n, "goal_thb": float(g or 0), "dca_thb": float(d or 0), "dca_target": (t or "SPUS").upper(),
             "satellite_pct": float(sp or 0)} for i, n, g, d, t, sp in rows]


def config_from_db(st: Store, bucket: Optional[dict] = None) -> dict:
    """Settings + holdings for one bucket, or for the whole account (bucket=None: holdings summed, settings of "me")."""
    buckets = load_buckets(st)
    b = bucket or next((x for x in buckets if x["id"] == "me"), buckets[0])
    cfg = {"name": st.get("name"), "goal_thb": b["goal_thb"], "dca_thb": b["dca_thb"], "dca_target": b["dca_target"],
           "satellite_pct": b["satellite_pct"], "max_weight_warn": st.get("max_weight_warn") or 0.35, "bucket": b}
    cfg["funds"] = [f.upper() for f in (st.get("funds") or ["SPUS", "HLAL", "MNZL"])] + [cfg["dca_target"]]
    if bucket:
        rows = st.query("SELECT symbol, qty, cost_usd, estimated FROM my_holdings WHERE qty > 1e-9 AND bucket=? ORDER BY symbol",
                        (bucket["id"],))
    else:
        rows = st.query("SELECT symbol, SUM(qty), SUM(cost_usd), MAX(estimated) FROM my_holdings WHERE qty > 1e-9 "
                        "GROUP BY symbol ORDER BY symbol")
    cfg["holdings"] = [{"symbol": s, "qty": q, "cost_usd": c, "estimated": bool(e)} for s, q, c, e in rows]
    return cfg


def _upsert(st: Store, table: str, row: dict) -> None:
    cols, pk = list(row), PKS[table]
    ph = ", ".join(["?"] * len(cols))
    if st.pg:
        upd = ", ".join(f"{c}=EXCLUDED.{c}" for c in cols if c not in pk)
        sql = f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({ph}) ON CONFLICT ({', '.join(pk)}) DO UPDATE SET {upd}"
    else:
        sql = f"INSERT OR REPLACE INTO {table} ({', '.join(cols)}) VALUES ({ph})"
    st.execute(sql, row.values())


def save(st: Store, snap: Snapshot, cfg: dict) -> None:
    d = snap.asof.isoformat()
    _upsert(st, "my_snapshots", {"date": d, "total_usd": snap.total_usd, "total_thb": snap.total_thb, "fx": snap.fx,
                                 "cost_usd": snap.cost_usd, "goal_thb": snap.goal_thb})
    st.execute("DELETE FROM my_positions WHERE date=?", (d,))   # holdings may have been removed from the file
    for p in snap.positions:
        s = p.screen
        _upsert(st, "my_positions", {
            "date": d, "symbol": p.symbol, "qty": p.qty, "qty_estimated": int(p.qty_estimated), "price": p.price,
            "value_usd": p.value, "cost_usd": p.cost_usd, "status": p.status,
            "debt_ratio": s.debt_ratio if s else None, "cash_ratio": s.cash_ratio if s else None,
            "impermissible_ratio": s.impermissible_ratio if s else None,
            "reasons": "; ".join(s.reasons) if s else ("กองทุนคัดกรองโดยคณะกรรมการชะรีอะฮ์ของกองทุนเอง" if p.is_fund else "")})
    _upsert(st, "my_advice", {"date": d, "payload": json.dumps(
        {"advice": snap.advice, "eta": snap.eta, "dca_thb": snap.dca_thb, "dca_target": cfg["dca_target"],
         "name": cfg.get("name", "พอร์ตของฉัน")}, ensure_ascii=False)})
    st.set("last_run", d)
    st.commit()


# --------------------------------------------------------------------------- CLI
def print_snapshot(snap: Snapshot) -> None:
    print(f"\nพอร์ตของฉัน ณ {snap.asof}   (1 USD = {snap.fx:.2f} บาท)")
    print(f"{'หุ้น':<6}{'จำนวน':>10}{'ราคา':>10}{'มูลค่า USD':>12}{'กำไร%':>8}  สถานะ")
    for p in snap.positions:
        pnl = (p.value / p.cost_usd - 1) if p.cost_usd else 0
        q = f"{p.qty:.4f}" + ("*" if p.qty_estimated else "")
        print(f"{p.symbol:<6}{q:>10}{p.price:>10.2f}{p.value:>12,.2f}{pnl:>8.1%}  {p.status}")
    print(f"\nรวม {snap.total_usd:,.2f} USD = {snap.total_thb:,.0f} บาท   เป้า {snap.goal_thb:,.0f} บาท "
          f"({snap.total_thb / snap.goal_thb:.0%})")
    for k, label in (("flat", "ถ้าตลาดนิ่ง"), ("avg", "ถ้าตลาดขึ้นเฉลี่ย 8%/ปี")):
        n = snap.eta.get(k)
        print(f"  {label}: " + ("ถึงเป้าแล้ว" if n == 0 else f"อีก ~{n} เดือน ({add_months(snap.asof, n):%m/%Y})" if n else "เกิน 50 ปี"))
    print("\nสิ่งที่ควรทำเดือนนี้:")
    for a in snap.advice:
        print("  -", a["text"])
    if any(p.qty_estimated for p in snap.positions):
        print("\n* = จำนวนหุ้นประมาณจาก value_usd")


def cmd_run(a, fetch=None, screen_fn=None) -> int:
    if fetch is None:
        from paper_trader import fetch_market
        fetch = lambda syms: fetch_market(syms, days=40).close
    if screen_fn is None:
        from paper_trader import screen_live
        screen_fn = screen_live
    st = open_store(default_target("mine.db", a.db))
    if not st.get("seeded"):
        seed_cfg = load_config(a.config)
        closes = fetch(sorted({h["symbol"] for h in seed_cfg["holdings"]}) + [FX_SYMBOL])
        seed_from_config(st, seed_cfg, closes)
        print("เริ่มพอร์ตจาก", a.config, "(ครั้งแรกครั้งเดียว ต่อจากนี้แก้ในหน้า dashboard)")
    cfg = config_from_db(st)
    buckets = load_buckets(st)
    syms = sorted({h["symbol"] for h in cfg["holdings"]})
    closes = fetch(syms + [FX_SYMBOL, "GC=F"])
    cache: dict = {}

    def screen_once(symbols):
        todo = [s for s in symbols if s not in cache]
        if todo:
            cache.update({r.symbol: r for r in screen_fn(todo)})
        return [cache[s] for s in symbols if s in cache]

    has_div = st.has_table("my_dividends")
    pending = lambda where, args=(): float(st.scalar(f"SELECT COALESCE(SUM(net_usd), 0) FROM my_dividends WHERE reinvested=0{where}",
                                                     args) or 0) if has_div else 0.0
    snap = build_snapshot(cfg, closes, screen_once, cash_usd=pending(""))
    save(st, snap, cfg)
    print_snapshot(snap)

    per_bucket = []
    for b in buckets:
        bcfg = config_from_db(st, b)
        bsnap = build_snapshot(bcfg, closes, screen_once, cash_usd=pending(" AND bucket=?", (b["id"],)))
        _upsert(st, "my_bucket_snapshots", {"date": bsnap.asof.isoformat(), "bucket": b["id"], "total_usd": bsnap.total_usd,
                                            "total_thb": bsnap.total_thb, "cost_usd": bsnap.cost_usd, "goal_thb": bsnap.goal_thb})
        per_bucket.append((b, bsnap, bcfg))
    st.commit()
    if len(buckets) > 1:
        print("\nพอร์ตย่อย:")
        for b, bs, _ in per_bucket:
            print(f"  {b['name']}: {bs.total_thb:,.0f} บาท / เป้า {bs.goal_thb:,.0f} ({bs.total_thb / bs.goal_thb:.0%})")
    import notifier
    sent = notifier.notify_after_run(st, snap, cfg, closes, now=getattr(a, "now", None), sender=getattr(a, "sender", None),
                                     buckets=per_bucket)
    if sent:
        print("\nส่งแจ้งเตือน Telegram:", ", ".join(sent))
    st.close()
    return 0


def cmd_status(a) -> int:
    st = open_store(default_target("mine.db", a.db))
    row = st.query("SELECT date, total_usd, total_thb, fx, goal_thb FROM my_snapshots ORDER BY date DESC LIMIT 1")
    if not row:
        print("ยังไม่มีข้อมูล รัน `python my_portfolio.py run` ก่อน")
        return 1
    d, usd, thb, fx, goal = row[0]
    print(f"{d}: {usd:,.2f} USD = {thb:,.0f} บาท (เป้า {goal:,.0f}, {thb / goal:.0%})")
    adv = json.loads(st.scalar("SELECT payload FROM my_advice WHERE date=?", (d,)))
    for x in adv["advice"]:
        print("  -", x["text"])
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Track my real portfolio (no orders are placed)")
    ap.add_argument("command", choices=["run", "status"])
    ap.add_argument("--config", default="my_portfolio.json")
    ap.add_argument("--db", default=None, help="database (default: DATABASE_URL, else mine.db)")
    a = ap.parse_args(argv)
    if a.command == "status":
        return cmd_status(a)
    try:
        return cmd_run(a)
    except Exception as e:
        import notifier
        notifier.notify_failure(default_target("mine.db", a.db), e)
        raise


if __name__ == "__main__":
    sys.exit(main())
