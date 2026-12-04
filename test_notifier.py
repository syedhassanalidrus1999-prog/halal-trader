import json
import os
from datetime import date, datetime, timezone

import pandas as pd
import pytest

import my_portfolio as mp
import notifier as nt
import test_my_portfolio as t

PG_URL = os.environ.get("PG_TEST_URL")


def test_crossings_and_dca_windows():
    assert nt.crossings(None, 70000, [65000]) == []
    assert nt.crossings(64000, 70500, [65000, 70000, 75000]) == [(65000, "up"), (70000, "up")]
    assert nt.crossings(76000, 74000, [75000]) == [(75000, "down")]
    assert nt.dca_reminder_kind(date(2026, 12, 28), done=False) == "eom"      # last 4 days of Dec
    assert nt.dca_reminder_kind(date(2026, 12, 27), done=False) == "late"     # after the 10th
    assert nt.dca_reminder_kind(date(2027, 2, 25), done=False) == "eom"       # Feb has 28 days
    assert nt.dca_reminder_kind(date(2026, 12, 5), done=False) is None
    assert nt.dca_reminder_kind(date(2026, 12, 30), done=True) is None
    assert nt.dca_split(6000, "SPUS", 0.2, ["DVN", "NVDA"]) == [("SPUS", 4800), ("DVN", 600), ("NVDA", 600)]
    assert abs(nt.twr([(100, 100), (210, 200), (231, 200)]) - 0.21) < 1e-9


def _run(tmp_path, backend, today, bad=(), gold=None, notify=None, extra=None):
    """One morning run on day `today` with a fake Telegram; returns the messages sent."""
    db = str(tmp_path / "mine.db") if backend == "sqlite" else PG_URL
    cfg_path = tmp_path / "my.json"
    if not cfg_path.exists():
        cfg_path.write_text(json.dumps(t.CFG), encoding="utf-8")
    df = t.closes()
    df.index = pd.bdate_range(end=pd.Timestamp(today), periods=len(df))
    if gold is not None:
        df["GC=F"] = gold
    sent = []
    now = datetime.fromisoformat(today + "T06:00:00+07:00")
    a = type("A", (), {"config": str(cfg_path), "db": db, "now": now, "sender": staticmethod(lambda m: sent.append(m))})()
    st = mp.open_store(db)
    if notify is not None:
        st.set("notify", notify)
    for k, v in (extra or {}).items():
        st.set(k, v)
    st.commit(); st.close()
    mp.cmd_run(a, fetch=lambda syms: df.reindex(columns=syms), screen_fn=t.screener(bad=set(bad)))
    return sent, db


@pytest.mark.parametrize("backend", ["sqlite"] + (["postgres"] if PG_URL else []))
def test_alerts_sent_once_and_reset(tmp_path, backend, monkeypatch):
    monkeypatch.delenv("MY_PORTFOLIO_JSON", raising=False)
    if backend == "postgres":
        st = mp.open_store(PG_URL); st.reset(); st.execute("DROP TABLE IF EXISTS my_notifications"); st.commit(); st.close()
    # Tue 1 Dec: AMT fails -> shariah alert; no DCA reminder yet; milestones baseline silently
    sent, db = _run(tmp_path, backend, "2026-12-01", bad={"AMT"})
    assert len(sent) == 1 and "AMT" in sent[0] and "หลุดเกณฑ์" in sent[0]
    # same state next day -> nothing new
    sent, _ = _run(tmp_path, backend, "2026-12-02", bad={"AMT"})
    assert sent == []
    # AMT passes, later fails again -> alerted again
    _run(tmp_path, backend, "2026-12-03")
    sent, _ = _run(tmp_path, backend, "2026-12-04", bad={"AMT"})
    assert any("AMT" in m for m in sent)
    # month end: DCA reminder once
    sent, _ = _run(tmp_path, backend, "2026-12-29")
    assert len([m for m in sent if "DCA" in m]) == 1 and "SPUS" in sent[-1]
    sent, _ = _run(tmp_path, backend, "2026-12-30")
    assert not any("DCA" in m for m in sent)


def test_disabled_events_and_weekly(tmp_path, monkeypatch):
    monkeypatch.delenv("MY_PORTFOLIO_JSON", raising=False)
    off = {"enabled": {"shariah": False}}
    sent, _ = _run(tmp_path, "sqlite", "2026-12-01", bad={"AMT"}, notify=off)
    assert sent == []
    sent, _ = _run(tmp_path, "sqlite", "2026-12-05", notify=off)      # Saturday -> weekly summary
    assert len(sent) == 1 and "สรุปสัปดาห์" in sent[0] and "ต้องทำ" in sent[0]
    sent, _ = _run(tmp_path, "sqlite", "2026-12-05", notify=off)
    assert sent == []


def test_gold_level_crossing(tmp_path, monkeypatch):
    monkeypatch.delenv("MY_PORTFOLIO_JSON", raising=False)
    db = str(tmp_path / "mine.db")
    st = mp.open_store(db)
    st.execute("CREATE TABLE gold_lots (id INTEGER PRIMARY KEY, label TEXT, weight_baht REAL, cost_thb REAL, bought_on TEXT, created_at TEXT)")
    st.execute("INSERT INTO gold_lots (label, weight_baht, cost_thb) VALUES ('a', 10, 800000)")
    st.set("gold_calib", {"factor": 1.0})
    st.commit(); st.close()
    # 3600 $/oz * 33.8 -> ~57,550 baht; then 4100 -> ~65,540 (crosses 65,000 up)
    sent, _ = _run(tmp_path, "sqlite", "2026-12-01", gold=3600.0)
    assert not any("ทอง" in m for m in sent)
    sent, _ = _run(tmp_path, "sqlite", "2026-12-02", gold=4100.0)
    gold_msgs = [m for m in sent if "ราคาทอง" in m]
    assert len(gold_msgs) == 1 and "65,000" in gold_msgs[0]


def test_failure_is_reported(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(nt, "telegram_sender", lambda **kw: (lambda m: calls.append(m)))
    db = str(tmp_path / "mine.db")
    mp.open_store(db).close()
    nt.notify_failure(db, RuntimeError("yahoo down"))
    assert calls and "yahoo down" in calls[0]


def test_pending_dividends_count_as_cash_and_show_in_reminder(tmp_path, monkeypatch):
    monkeypatch.delenv("MY_PORTFOLIO_JSON", raising=False)
    db = str(tmp_path / "mine.db")
    st = mp.open_store(db)
    st.execute("CREATE TABLE my_dividends (id INTEGER PRIMARY KEY, date TEXT, symbol TEXT, net_usd REAL, tax_usd REAL, "
               "purify_rate REAL, reinvested INTEGER DEFAULT 0, purified INTEGER DEFAULT 0, created_at TEXT)")
    st.execute("INSERT INTO my_dividends (date, symbol, net_usd, tax_usd, purify_rate) VALUES ('2026-11-27', 'SPUS', 20, 3.5, 0.02)")
    st.commit(); st.close()
    _run(tmp_path, "sqlite", "2026-12-01")
    sent, _ = _run(tmp_path, "sqlite", "2026-12-29")
    dca = [m for m in sent if "DCA" in m]
    assert dca and "ปันผลรอลงทุน 20.00 USD" in dca[0]
    st = mp.open_store(db)
    total, = st.query("SELECT total_usd FROM my_snapshots ORDER BY date DESC LIMIT 1")[0]
    pos = st.scalar("SELECT SUM(value_usd) FROM my_positions WHERE date=(SELECT MAX(date) FROM my_positions)")
    assert abs(total - pos - 20) < 1e-6
    st.close()
    sent, _ = _run(tmp_path, "sqlite", "2027-01-02")          # Saturday -> weekly lists purification
    assert any("ชำระล้าง" in m for m in sent if "สรุปสัปดาห์" in m)
