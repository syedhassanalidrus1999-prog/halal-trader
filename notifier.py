"""
Telegram alerts for "my portfolio" and "my gold". Runs at the end of every `my_portfolio.py run` (cron, 05:30 Bangkok).

Alerts (each can be switched off on the dashboard page /notify):
  shariah    a holding stops passing the AAOIFI screen (or becomes "needs review")
  cron       the morning run failed
  dca        salary at month end: reminder in the last 4 days of the month, again on the 10th if still not bought
  milestone  portfolio reaches 10/25/50/75/100% of the goal
  gold       Thai gold buy-back price crosses a level you set, or your break-even
  zakat      7 days before the zakat anniversary of your gold
  weekly     Saturday-morning summary
  picker     the paper test "system picks stocks" clearly beats the halal ETF (stock picks unlocked)

Settings live in mine.meta "notify"; every alert is sent once (table my_notifications).
Needs env TELEGRAM_BOT_TOKEN; the chat id comes from env TELEGRAM_CHAT_ID or the dashboard (/notify).
"""
from __future__ import annotations

import json
import os
import urllib.parse
import urllib.request
from calendar import monthrange
from datetime import date, datetime, timedelta, timezone
from typing import Callable, Optional

BKK = timezone(timedelta(hours=7))
EVENTS = ("shariah", "cron", "dca", "milestone", "gold", "zakat", "weekly", "picker")
MILESTONES = (0.10, 0.25, 0.50, 0.75, 1.00)
DEFAULT_GOLD_LEVELS = [65000, 70000, 75000]
BAHT_GRAM, PURITY, OZ_GRAM = 15.244, 0.965, 31.1035
HAWL_DAYS = 354            # one lunar year
GOLD_SYMBOL = "GC=F"


# --------------------------------------------------------------------------- settings / sending
def settings(st) -> dict:
    s = st.get("notify") or {}
    enabled = {e: True for e in EVENTS}
    enabled.update(s.get("enabled") or {})
    return {"enabled": enabled, "gold_levels": s.get("gold_levels") or DEFAULT_GOLD_LEVELS,
            "zakat_start": s.get("zakat_start"), "chat_id": s.get("chat_id")}


def telegram_sender(token: Optional[str] = None, chat_id: Optional[str] = None) -> Optional[Callable[[str], None]]:
    token = token or os.environ.get("TELEGRAM_BOT_TOKEN")
    if not token or not chat_id:
        return None

    def send(text: str) -> None:
        data = urllib.parse.urlencode({"chat_id": chat_id, "text": text, "parse_mode": "HTML",
                                       "disable_web_page_preview": "true"}).encode()
        with urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", data=data, timeout=15) as r:
            body = json.loads(r.read())
            if not body.get("ok"):
                raise RuntimeError(body.get("description", "telegram error"))
    return send


def _ensure(st) -> None:
    st.execute("CREATE TABLE IF NOT EXISTS my_notifications (key TEXT PRIMARY KEY, sent_at TEXT)")


def _sent(st, key: str) -> bool:
    return st.scalar("SELECT COUNT(*) FROM my_notifications WHERE key=?", (key,)) > 0


def _mark(st, key: str, now: datetime, silent: bool = False) -> None:
    """Remember a key. silent=True records it without it having been sent (baseline), shown nowhere."""
    st.execute("DELETE FROM my_notifications WHERE key=?", (key,))
    st.execute("INSERT INTO my_notifications (key, sent_at) VALUES (?, ?)", (key, "baseline" if silent else now.isoformat()))


def _unmark(st, prefix: str) -> None:
    st.execute("DELETE FROM my_notifications WHERE key LIKE ?", (prefix + "%",))


def link(path: str = "") -> str:
    base = os.environ.get("DASHBOARD_URL", "").rstrip("/")
    return f'\n<a href="{base}{path}">เปิด dashboard</a>' if base else ""


# --------------------------------------------------------------------------- pure helpers (tested)
def gold_price(spot_usd_oz: float, usd_thb: float, factor: float) -> float:
    return spot_usd_oz * usd_thb * BAHT_GRAM * PURITY / OZ_GRAM * factor


def crossings(prev: Optional[float], now: float, levels: list[float]) -> list[tuple[float, str]]:
    """Levels crossed between two prices -> [(level, 'up'|'down')]."""
    if prev is None:
        return []
    out = []
    for lv in levels:
        if prev < lv <= now:
            out.append((lv, "up"))
        elif prev >= lv > now:
            out.append((lv, "down"))
    return out


def dca_reminder_kind(today: date, done: bool) -> Optional[str]:
    """Salary at month end: remind in the last 4 days of the month; follow up from the 10th."""
    if done:
        return None
    last = monthrange(today.year, today.month)[1]
    if today.day >= last - 3:
        return "eom"
    if today.day >= 10:
        return "late"
    return None


def satellite_picks(positions: list[dict], max_w: float, n: int = 2) -> list[str]:
    total = sum(p["value"] for p in positions) or 1
    c = [p for p in positions if p["status"] == "COMPLIANT" and p["value"] > 0 and p["value"] / total < max_w]
    return [p["symbol"] for p in sorted(c, key=lambda p: p["value"])[:n]]


def dca_split(dca_thb: float, target: str, sat: float, picks: list[str]) -> list[tuple[str, float]]:
    if not sat or not picks:
        return [(target, dca_thb)]
    each = round(dca_thb * sat / len(picks))
    return [(target, dca_thb - each * len(picks))] + [(s, each) for s in picks]


def twr(rows: list[tuple[float, float]]) -> float:
    """rows = [(total, contrib)] in date order."""
    g = 1.0
    for (t0, c0), (t1, c1) in zip(rows, rows[1:]):
        if t0 > 0:
            g *= (t1 - ((c1 or 0) - (c0 or 0))) / t0
    return g - 1


def fmt_baht(x: float) -> str:
    return f"{x:,.0f}"


# --------------------------------------------------------------------------- the run
def _gold_state(st, closes) -> Optional[dict]:
    """Gold value from mine.gold_lots + calibration written by the dashboard."""
    if not st.has_table("gold_lots"):
        return None
    lots = st.query("SELECT weight_baht, cost_thb FROM gold_lots")
    if not lots or GOLD_SYMBOL not in closes or "THB=X" not in closes:
        return None
    g = closes[GOLD_SYMBOL].dropna()
    fx = closes["THB=X"].dropna()
    if g.empty or fx.empty:
        return None
    factor = (st.get("gold_calib") or {}).get("factor") or 1.0
    price = gold_price(float(g.iloc[-1]), float(fx.iloc[-1]), factor)
    weight = sum(w for w, _ in lots)
    cost = sum(c for _, c in lots)
    return {"price": price, "weight": weight, "cost": cost, "value": weight * price,
            "breakeven": cost / weight if weight else None}


def _picker_state(st) -> Optional[dict]:
    if not (st.has_table("equity", "usdca") and st.has_table("equity", "etfdca")):
        return None
    a = st.query('SELECT date, total, contrib FROM usdca.equity ORDER BY date')
    b = dict((d, (t, c)) for d, t, c in st.query('SELECT date, total, contrib FROM etfdca.equity ORDER BY date'))
    rows = [(d, t, c) for d, t, c in a if d in b]
    if len(rows) < 2:
        return None
    sys_r = twr([(t, c) for _, t, c in rows])
    etf_r = twr([b[d] for d, _, _ in rows])
    return {"days": len(rows), "sys": sys_r, "etf": etf_r, "lead": sys_r - etf_r,
            "ready": len(rows) >= 126 and sys_r - etf_r > 0.02}


def collect(st, snap, cfg, closes, now: datetime, buckets=None) -> list[tuple[str, str]]:
    """Decide what to send now. Returns [(dedupe_key, message)] (not yet filtered by 'already sent').
    snap/cfg = whole account; buckets = [(bucket, bucket_snapshot, bucket_cfg)] for DCA, milestones and the weekly lines."""
    if not buckets:
        buckets = [({"id": "me", "name": ""}, snap, cfg)]
    multi = len(buckets) > 1
    ns = settings(st)
    on = ns["enabled"]
    today = now.astimezone(BKK).date()
    month = today.strftime("%Y-%m")
    out: list[tuple[str, str]] = []
    total_thb = snap.total_thb
    goal = snap.goal_thb

    # Shariah status of holdings
    if on["shariah"]:
        for p in snap.positions:
            if p.is_fund:
                continue
            if p.status in ("NOT_COMPLIANT", "NEEDS_REVIEW"):
                why = "; ".join(p.screen.reasons) if p.screen and p.screen.reasons else ""
                head = "🔴 <b>หุ้นหลุดเกณฑ์ชะรีอะฮ์</b>" if p.status == "NOT_COMPLIANT" else "🟡 <b>หุ้นต้องตรวจเพิ่ม</b>"
                act = (f"ควรขาย {p.symbol} ทั้งหมด (~{p.value:,.2f} USD) แล้วย้ายเงินไป {cfg['dca_target']}"
                       if p.status == "NOT_COMPLIANT" else f"อย่าซื้อ {p.symbol} เพิ่ม และตรวจงบการเงินเอง")
                out.append((f"shariah:{p.symbol}:{p.status}", f"{head}\n{p.symbol}: {why or 'ข้อมูลไม่พอ'}\n{act}" + link("/me")))
            else:
                _unmark(st, f"shariah:{p.symbol}:")      # passes again -> alert again if it fails later

    for b, bsnap, bcfg in buckets:
        sfx = "" if b["id"] == "me" else f":{b['id']}"           # "me" keeps the keys used before sub-portfolios existed
        who = f" · {b['name']}" if multi else ""
        page = f"/me?b={b['id']}"

        # Monthly DCA (salary at month end)
        if on["dca"] and bsnap.dca_thb > 0:
            sat = bcfg.get("satellite_pct") or 0
            positions = [{"symbol": p.symbol, "value": p.value, "status": p.status} for p in bsnap.positions if not p.is_fund]
            picks = satellite_picks(positions, bcfg["max_weight_warn"]) if sat else []
            syms = [bcfg["dca_target"]] + picks
            ph = ",".join("?" * len(syms))
            bought = st.scalar(f"SELECT COALESCE(SUM(qty * price_usd + fee_usd), 0) FROM my_trades WHERE side='BUY' "
                               f"AND bucket=? AND symbol IN ({ph}) AND substr(date, 1, 7)=?", (b["id"], *syms, month)) or 0
            kind = dca_reminder_kind(today, bought >= bsnap.dca_thb / bsnap.fx * 0.9)
            if kind:
                lines = "\n".join(f"• {s} {fmt_baht(t)} บาท (~{t / bsnap.fx:,.2f} USD)"
                                  for s, t in dca_split(bsnap.dca_thb, bcfg["dca_target"], sat, picks))
                head = ("💰 <b>สิ้นเดือนแล้ว ถึงเวลา DCA" if kind == "eom" else "⏰ <b>เดือนนี้ยังไม่ได้ DCA") + f"{who}</b>"
                if bsnap.cash_usd >= 1:
                    lines += f"\n• + เงินปันผลรอลงทุน {bsnap.cash_usd:,.2f} USD ใช้ซื้อ {bcfg['dca_target']} รวมไปด้วย"
                out.append((f"dca:{kind}:{month}{sfx}", f"{head}\n{lines}\nซื้อใน Dime แล้วกด \"บันทึกว่าทำแล้ว\"" + link(page)))

        # Goal milestones (baseline set silently the first time, so old milestones are not re-announced)
        bgoal, btotal = bsnap.goal_thb, bsnap.total_thb
        if on["milestone"] and bgoal:
            base_key = f"milestone_base:{int(bgoal)}{sfx}"
            first = not _sent(st, base_key)
            for m in MILESTONES:
                key = f"milestone:{int(bgoal)}:{int(m * 100)}{sfx}"
                if btotal >= bgoal * m:
                    if first:
                        _mark(st, key, now, silent=True)
                    else:
                        msg = ((f"🎉 <b>ถึงเป้าแล้ว!{who}</b>" if m >= 1 else f"🏁 <b>ถึง {int(m * 100)}% ของเป้าแล้ว{who}</b>") +
                               f"\nพอร์ต {fmt_baht(btotal)} / {fmt_baht(bgoal)} บาท")
                        out.append((key, msg + link(page)))
            if first:
                _mark(st, base_key, now, silent=True)

    # Gold levels + break-even
    gold = _gold_state(st, closes)
    if gold:
        levels = sorted(set(ns["gold_levels"] + ([round(gold["breakeven"])] if gold["breakeven"] else [])))
        prev = st.get("notify_gold_last")
        if on["gold"]:
            for lv, d in crossings(prev, gold["price"], levels):
                be = gold["breakeven"] and lv == round(gold["breakeven"])
                arrow = "📈 ขึ้นผ่าน" if d == "up" else "📉 ลงต่ำกว่า"
                label = f"จุดเท่าทุน {fmt_baht(lv)}" if be else fmt_baht(lv)
                msg = (f"🪙 <b>ราคาทอง{arrow} {label} บาท</b>\nราคารับซื้อประมาณ {fmt_baht(gold['price'])} บาท/บาททอง"
                       f"\nทองของคุณ {fmt_baht(gold['value'])} บาท ({gold['value'] - gold['cost']:+,.0f})")
                out.append((f"gold:{lv}:{d}:{today}", msg + link("/gold")))
        st.set("notify_gold_last", gold["price"])

    # Zakat anniversary
    if on["zakat"] and ns["zakat_start"] and gold:
        start = date.fromisoformat(ns["zakat_start"])
        n = max(1, -(-((today - start).days + 7) // HAWL_DAYS))       # next anniversary index
        due = start + timedelta(days=HAWL_DAYS * n)
        if 0 <= (due - today).days <= 7:
            pure = gold["weight"] * BAHT_GRAM * PURITY
            amt = gold["value"] * 0.025 if pure >= 85 else 0
            msg = (f"🤲 <b>ใกล้ครบรอบซะกาตทอง ({due:%d/%m/%Y})</b>\n" +
                   (f"ประมาณ {fmt_baht(amt)} บาท (2.5% ของมูลค่าทอง {fmt_baht(gold['value'])} บาท)" if amt
                    else "ทองยังไม่ถึงนิศอบ 85 กรัม"))
            out.append((f"zakat:{due}", msg + link("/gold")))

    # Weekly summary (Saturday morning)
    if on["weekly"] and today.weekday() == 5:
        iso = today.isocalendar()
        lines = ["📊 <b>สรุปสัปดาห์</b>"]
        for b, bsnap, _ in buckets:
            eta = f" · ถึงเป้าราว {bsnap.eta['avg']} เดือน (8%/ปี)" if bsnap.eta.get("avg") is not None else ""
            label = f"{b['name']}: " if multi else "หุ้น "
            pct = f"{bsnap.total_thb / bsnap.goal_thb:.0%}" if bsnap.goal_thb else "–"
            lines.append(f"{label}{fmt_baht(bsnap.total_thb)} บาท ({pct} ของเป้า {fmt_baht(bsnap.goal_thb)}){eta}")
        if gold:
            lines.append(f"ทอง {fmt_baht(gold['value'])} บาท ({gold['value'] - gold['cost']:+,.0f}) · "
                         f"ราคา {fmt_baht(gold['price'])} / เท่าทุน {fmt_baht(gold['breakeven'])}")
        todo = [a["text"] for a in snap.advice if a["kind"] in ("sell", "review")]
        for b, bsnap, _ in buckets:
            todo += [(f"{b['name']}: " if multi else "") + a["text"] for a in bsnap.advice if a["kind"] == "buy" and "DCA" in a["text"]]
        if st.has_table("my_dividends"):
            due = st.scalar("SELECT COALESCE(SUM((net_usd + COALESCE(tax_usd, 0)) * purify_rate), 0) FROM my_dividends "
                            "WHERE purified=0 AND purify_rate IS NOT NULL") or 0
            if due * snap.fx >= 1:
                todo.append(f"บริจาคชำระล้างปันผลราว {due * snap.fx:,.0f} บาท")
        lines.append("ต้องทำ: " + ("\n• " + "\n• ".join(todo) if todo else "ไม่มี ✓"))
        out.append((f"weekly:{iso[0]}-{iso[1]}", "\n".join(lines) + link("/me")))

    # Stock picks unlocked
    if on["picker"]:
        pk = _picker_state(st)
        if pk and pk["ready"]:
            out.append(("picker:ready", f"🧪 <b>ระบบเลือกหุ้นชนะ ETF ชัดเจนแล้ว</b>\nนำ {pk['lead']:+.1%} หลังทดสอบ {pk['days']} วันทำการ"
                                        "\nแผน \"หุ้นที่ระบบเลือกให้\" เปิดใช้ได้แล้ว" + link("/me")))
    return out


def notify_after_run(st, snap, cfg, closes, now: Optional[datetime] = None, sender=None, buckets=None) -> list[str]:
    """Send everything new. Returns the keys sent. Never raises (alerts must not break the morning run)."""
    now = now or datetime.now(timezone.utc)
    try:
        _ensure(st)
        ns = settings(st)
        send = sender or telegram_sender(chat_id=os.environ.get("TELEGRAM_CHAT_ID") or ns["chat_id"])
        sent = []
        for key, msg in collect(st, snap, cfg, closes, now, buckets):
            if _sent(st, key):
                continue
            if send is None:
                print("[notify] (no Telegram configured)", key)
                continue
            send(msg)
            _mark(st, key, now)
            sent.append(key)
        st.commit()
        return sent
    except Exception as e:                     # pragma: no cover - logged only
        print("[notify] failed:", e)
        try:
            st.rollback()
        except Exception:
            pass
        return []


def notify_failure(st_target: str, error: BaseException) -> None:
    """Called when the morning run crashes."""
    try:
        from storage import Store
        st = Store(st_target, schema="mine")
        ns = settings(st)
        if not ns["enabled"]["cron"]:
            return
        send = telegram_sender(chat_id=os.environ.get("TELEGRAM_CHAT_ID") or ns["chat_id"])
        if send:
            send(f"⚠️ <b>ระบบรันตอนเช้าไม่สำเร็จ</b>\n{type(error).__name__}: {str(error)[:300]}\nดู log ใน Railway → my-portfolio")
        st.close()
    except Exception as e:                     # pragma: no cover
        print("[notify] could not report failure:", e)
