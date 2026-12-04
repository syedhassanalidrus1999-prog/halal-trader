// "My real portfolio" (Postgres schema "mine"): page, trade log, holding edits and settings.
// Holdings live in mine.my_holdings and are changed here; my_portfolio.py (cron) screens them and saves daily snapshots.
// Nothing here places orders at a broker.

const { num, fail, poster, flashFrom } = require("./forms");

const DEFAULT_FUNDS = ["SPUS", "HLAL", "MNZL"];
const SYMBOL_RE = /^[A-Z0-9][A-Z0-9.\-]{0,14}$/;
const TH_MONTH = ["ม.ค.", "ก.พ.", "มี.ค.", "เม.ย.", "พ.ค.", "มิ.ย.", "ก.ค.", "ส.ค.", "ก.ย.", "ต.ค.", "พ.ย.", "ธ.ค."];

// ---------------------------------------------------------------- pure helpers (unit-tested)
function monthsToGoal(value, goal, monthly, yearly, cap = 600) {
  const m = Math.pow(1 + yearly, 1 / 12) - 1;
  let v = value, n = 0;
  while (v < goal) { if (n >= cap) return null; v = v * (1 + m) + monthly; n++; }
  return n;
}
function addMonthKey(key, n) {
  const [y, m] = key.split("-").map(Number);
  return new Date(Date.UTC(y, m - 1 + n, 1)).toISOString().slice(0, 7);
}
function thMonth(key) { const [y, m] = key.split("-").map(Number); return `${TH_MONTH[m - 1]} ${String(y + 543).slice(2)}`; }
function bangkokToday() { return new Date(Date.now() + 7 * 3600e3).toISOString().slice(0, 10); }

/** Apply one trade to a holding {qty, cost}. Average-cost method. Returns {qty, cost, realized}. */
function applyTrade(h, t) {
  const qty0 = h ? h.qty : 0, cost0 = h ? h.cost : 0;
  if (t.side === "BUY") return { qty: qty0 + t.qty, cost: cost0 + t.qty * t.price + t.fee, realized: 0 };
  if (t.qty > qty0 + 1e-9) throw new Error(`ขายเกินจำนวนที่ถือ (ถืออยู่ ${qty0.toFixed(4)} หุ้น)`);
  const left = Math.max(qty0 - t.qty, 0);
  const soldCost = qty0 ? cost0 * (t.qty / qty0) : 0;
  return { qty: left < 1e-6 ? 0 : left, cost: left < 1e-6 ? 0 : cost0 - soldCost, realized: t.qty * t.price - t.fee - soldCost };
}

/** Holdings that may receive the "satellite" part of the DCA: compliant stocks below the concentration limit, lightest first. */
function satellitePicks(holdings, settings, n = 2) {
  return holdings.filter((h) => h.status === "COMPLIANT" && !h.isFund && h.weight < settings.max_weight_warn && h.value > 0)
    .sort((a, b) => a.weight - b.weight).slice(0, n).map((h) => h.symbol);
}

/** Monthly buy list for a DCA amount: (1 - satellite) to the ETF, the rest split over the picks. */
function dcaSplit(dcaThb, target, satellite, picks) {
  if (!satellite || !picks.length) return [{ symbol: target, thb: dcaThb }];
  const each = Math.round((dcaThb * satellite) / picks.length);
  return [{ symbol: target, thb: dcaThb - each * picks.length }, ...picks.map((s) => ({ symbol: s, thb: each }))];
}

/** A few plans to compare. Only more money makes the goal come sooner on average; picking stocks changes risk, not the expected date. */
function planOptions({ valueThb, goal, dca, satellite, picks, target }) {
  const base = dca > 0 ? dca : 2000;
  const r500 = (x) => Math.round(x / 500) * 500;
  const mk = (id, name, amount, sat, risk, note) => {
    const eta = (r) => monthsToGoal(valueThb, goal, amount, r);
    return { id, name, dca: amount, satellite: sat, risk, note, split: dcaSplit(amount, target, sat, picks),
      flat: eta(0), m6: eta(0.06), m8: eta(0.08), m10: eta(0.10),
      current: amount === dca && sat === (satellite || 0) };
  };
  const out = [
    mk("etf", "ETF ล้วน", base, 0, "ต่ำ", `ทั้งหมดเข้า ${target} กระจายความเสี่ยงหลายร้อยบริษัท`),
    mk("more", "เพิ่มเงิน 50%", r500(base * 1.5), 0, "ต่ำ", "เร็วขึ้นเพราะเงินเข้ามากขึ้น ความเสี่ยงเท่าเดิม"),
    mk("double", "เพิ่มเงิน 2 เท่า", base * 2, 0, "ต่ำ", "เร็วที่สุดในบรรดาแผนที่เสี่ยงต่ำ ถ้างบเดือนละเท่านี้ไหว"),
  ];
  if (picks.length) out.push(mk("core", "หลัก + หุ้นเสริม", base, 0.2, "ปานกลาง",
    `80% เข้า ${target} อีก 20% เติมหุ้นที่ถืออยู่และผ่านเกณฑ์ตัวที่สัดส่วนน้อย โดยเฉลี่ยไม่ได้ถึงเร็วกว่า แต่ขึ้นลงแรงกว่า`));
  return out;
}

/** Dividend totals. Rows: {net_usd, tax_usd, purify_rate, reinvested, purified, date}. */
function dividendSummary(rows, year) {
  const gross = (r) => (r.net_usd || 0) + (r.tax_usd || 0);
  const sum = (f, xs = rows) => xs.reduce((a, r) => a + f(r), 0);
  const thisYear = rows.filter((r) => String(r.date).startsWith(String(year)));
  return {
    totalNet: sum((r) => r.net_usd || 0), yearNet: sum((r) => r.net_usd || 0, thisYear), tax: sum((r) => r.tax_usd || 0),
    pending: sum((r) => (r.reinvested ? 0 : r.net_usd || 0)),
    purifyDue: sum((r) => (r.purified || r.purify_rate == null ? 0 : gross(r) * r.purify_rate)),
    unknownRate: rows.some((r) => !r.purified && r.purify_rate == null),
  };
}

/** Time-weighted return of an equity series [{total, contrib}] (deposits removed). */
function twrOf(rows) {
  let g = 1;
  for (let k = 1; k < rows.length; k++) {
    const p = rows[k - 1], r = rows[k], dep = (r.contrib ?? 0) - (p.contrib ?? 0);
    if (p.total > 0) g *= (r.total - dep) / p.total;
  }
  return g - 1;
}

/** What to do this month, from current holdings + latest screening. */
function makeAdvice({ holdings, total, settings, fx, dcaBoughtUsd, picks = [] }) {
  const out = [];
  const target = settings.dca_target;
  let freed = 0;
  for (const h of holdings) {
    if (h.status === "NOT_COMPLIANT") {
      freed += h.value || 0;
      out.push({ kind: "sell", symbol: h.symbol, prefill: { side: "SELL", symbol: h.symbol, qty: h.qty },
        text: `ขาย ${h.symbol} ทั้งหมด (~${(h.value || 0).toFixed(2)} USD) เพราะไม่ผ่านเกณฑ์ AAOIFI${h.reasons ? ": " + h.reasons : ""}` });
    } else if (h.status === "NEEDS_REVIEW") {
      out.push({ kind: "review", symbol: h.symbol, text: `${h.symbol} ข้อมูลไม่พอจะตัดสิน: อย่าซื้อเพิ่ม และตรวจงบการเงินเอง` });
    } else if (h.status === "PENDING") {
      out.push({ kind: "info", symbol: h.symbol, text: `${h.symbol} ยังไม่ได้คัดกรอง ระบบจะตรวจให้รอบถัดไป (ตีห้าครึ่ง) อย่าเพิ่งซื้อเพิ่ม` });
    }
  }
  if (freed > 0) out.push({ kind: "buy", symbol: target, prefill: { side: "BUY", symbol: target },
    text: `เอาเงินที่ขายได้ (~${freed.toFixed(2)} USD) ไปซื้อ ${target}` });
  const dcaUsd = fx ? settings.dca_thb / fx : 0;
  if (settings.dca_thb > 0) {
    if (dcaBoughtUsd >= dcaUsd * 0.9) out.push({ kind: "done", symbol: target, text: `DCA เดือนนี้: ซื้อแล้ว ${dcaBoughtUsd.toFixed(2)} USD ✓` });
    else for (const b of dcaSplit(settings.dca_thb, target, settings.satellite_pct, picks))
      out.push({ kind: "buy", symbol: b.symbol, prefill: { side: "BUY", symbol: b.symbol },
        text: `DCA เดือนนี้: ซื้อ ${b.symbol} ${b.thb.toLocaleString("en-US")} บาท (~${fx ? (b.thb / fx).toFixed(2) : "–"} USD)` });
  }
  for (const h of holdings) {
    const w = total ? (h.value || 0) / total : 0;
    if (!h.isFund && w > settings.max_weight_warn)
      out.push({ kind: "warn", symbol: h.symbol, text: `${h.symbol} คิดเป็น ${Math.round(w * 100)}% ของพอร์ต ไม่ต้องขาย แต่อย่าซื้อเพิ่ม ให้เงินใหม่ช่วยเกลี่ยสัดส่วน` });
  }
  if (holdings.some((h) => h.estimated)) out.push({ kind: "info", text: "จำนวนหุ้นบางตัวเป็นค่าประมาณ แก้ให้ตรงกับ Dime ได้ในส่วน \"แก้ยอดถือ\" ด้านล่าง" });
  return out;
}

// ---------------------------------------------------------------- database
const DDL = [
  `CREATE SCHEMA IF NOT EXISTS mine`,
  `CREATE TABLE IF NOT EXISTS mine.meta (key TEXT PRIMARY KEY, value TEXT)`,
  `CREATE TABLE IF NOT EXISTS mine.my_holdings (symbol TEXT PRIMARY KEY, qty DOUBLE PRECISION, cost_usd DOUBLE PRECISION, estimated INTEGER DEFAULT 0)`,
  `CREATE TABLE IF NOT EXISTS mine.my_dividends (id SERIAL PRIMARY KEY, date TEXT, symbol TEXT, net_usd DOUBLE PRECISION,
     tax_usd DOUBLE PRECISION, purify_rate DOUBLE PRECISION, reinvested INTEGER DEFAULT 0, purified INTEGER DEFAULT 0, created_at TEXT)`,
  `CREATE TABLE IF NOT EXISTS mine.my_trades (id SERIAL PRIMARY KEY, date TEXT, symbol TEXT, side TEXT, qty DOUBLE PRECISION,
     price_usd DOUBLE PRECISION, fee_usd DOUBLE PRECISION, realized_usd DOUBLE PRECISION, created_at TEXT)`,
];

function register(app, { pool, quotes, fmt, avatarColor, tableExists, meta }) {

  async function ensure(client = pool) { for (const sql of DDL) await client.query(sql); }

  async function getSettings() {
    const m = (await tableExists("mine", "meta")) ? await meta("mine") : {};
    const target = (m.dca_target || "SPUS").toUpperCase();
    return {
      name: m.name || "พอร์ตของฉัน", goal_thb: Number(m.goal_thb ?? 100000), dca_thb: Number(m.dca_thb ?? 0), dca_target: target,
      funds: [...new Set([...(m.funds || DEFAULT_FUNDS), target].map((s) => s.toUpperCase()))],
      max_weight_warn: Number(m.max_weight_warn ?? 0.35), seeded: !!m.seeded,
      satellite_pct: Number(m.satellite_pct ?? 0),
      purify_rates: m.purify_rates || {},
    };
  }
  async function setMeta(client, key, value) {
    await client.query(`INSERT INTO mine.meta (key, value) VALUES ($1, $2) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value`,
      [key, JSON.stringify(value)]);
  }

  /** First visit after upgrading: copy holdings + settings from the latest cron snapshot. */
  async function seedFromSnapshot() {
    if (!(await tableExists("mine", "my_snapshots"))) return;
    const s = await getSettings();
    if (s.seeded) return;
    const last = (await pool.query(`SELECT date, goal_thb FROM mine.my_snapshots ORDER BY date DESC LIMIT 1`)).rows[0];
    if (!last) return;
    const client = await pool.connect();
    try {
      await client.query("BEGIN");
      await ensure(client);
      const pos = (await client.query(`SELECT * FROM mine.my_positions WHERE date=$1`, [last.date])).rows;
      for (const p of pos)
        await client.query(`INSERT INTO mine.my_holdings (symbol, qty, cost_usd, estimated) VALUES ($1,$2,$3,$4) ON CONFLICT (symbol) DO NOTHING`,
          [p.symbol, p.qty, p.cost_usd, p.qty_estimated || 0]);
      const adv = JSON.parse((await client.query(`SELECT payload FROM mine.my_advice WHERE date=$1`, [last.date])).rows[0]?.payload || "{}");
      if (adv.name) await setMeta(client, "name", adv.name);
      await setMeta(client, "goal_thb", Number(last.goal_thb));
      await setMeta(client, "dca_thb", Number(adv.dca_thb || 0));
      await setMeta(client, "dca_target", adv.dca_target || "SPUS");
      await setMeta(client, "funds", DEFAULT_FUNDS);
      await setMeta(client, "max_weight_warn", 0.35);
      await setMeta(client, "seeded", true);
      await client.query("COMMIT");
    } catch (e) { await client.query("ROLLBACK"); throw e; } finally { client.release(); }
  }

  /** Paper test "system picks stocks" (usdca) vs "one halal ETF" (etfdca), same money. Unlocks stock picks only when clearly ahead. */
  async function pickerScoreboard() {
    if (!(await tableExists("usdca", "equity")) || !(await tableExists("etfdca", "equity"))) return null;
    const q = (m) => pool.query(`SELECT date, total, contrib FROM "${m}".equity ORDER BY date`).then((r) => r.rows);
    const [a, b] = await Promise.all([q("usdca"), q("etfdca")]);
    const common = new Set(b.map((r) => r.date));
    const aa = a.filter((r) => common.has(r.date)), bb = b.filter((r) => aa.some((x) => x.date === r.date));
    if (aa.length < 2) return { days: aa.length, ready: false };
    const sys = twrOf(aa), etf = twrOf(bb), lead = sys - etf;
    const MIN_DAYS = 126;   // ~6 months of trading days
    return { days: aa.length, minDays: MIN_DAYS, since: aa[0].date, sys, etf, lead, ready: aa.length >= MIN_DAYS && lead > 0.02 };
  }

  async function minePortfolio() {
    await seedFromSnapshot();
    if (!(await tableExists("mine", "my_holdings"))) return null;
    const settings = await getSettings();
    if (!settings.seeded) return null;
    const rows = (await pool.query(`SELECT symbol, qty, cost_usd, estimated FROM mine.my_holdings WHERE qty > 1e-9 ORDER BY symbol`)).rows;
    const hasPos = await tableExists("mine", "my_positions");
    const lastPos = hasPos ? Object.fromEntries((await pool.query(
      `SELECT DISTINCT ON (symbol) symbol, date, status, price, debt_ratio, reasons FROM mine.my_positions ORDER BY symbol, date DESC`)).rows
      .map((r) => [r.symbol, r])) : {};
    const snaps = (await tableExists("mine", "my_snapshots"))
      ? (await pool.query(`SELECT date, total_thb, fx FROM mine.my_snapshots ORDER BY date`)).rows : [];
    const trades = (await pool.query(`SELECT * FROM mine.my_trades ORDER BY date DESC, id DESC LIMIT 30`)).rows;
    const lastTradePrice = Object.fromEntries([...trades].reverse().map((t) => [t.symbol, t.price_usd]));

    const live = await quotes.getQuotes([...rows.map((r) => r.symbol), "THB=X"]);
    const fx = live["THB=X"]?.price ?? snaps[snaps.length - 1]?.fx ?? null;
    let total = 0, prevTotal = 0, liveCount = 0;
    const holdings = rows.map((r) => {
      const q = live[r.symbol];
      if (q?.price != null) liveCount++;
      const price = q?.price ?? lastPos[r.symbol]?.price ?? lastTradePrice[r.symbol] ?? null;
      const value = price == null ? null : r.qty * price;
      const dayPct = q?.changePct ?? null;
      const isFund = settings.funds.includes(r.symbol);
      const lp = lastPos[r.symbol];
      const status = isFund ? "FUND" : lp?.status || "PENDING";
      total += value || 0;
      prevTotal += value == null ? 0 : dayPct == null ? value : value / (1 + dayPct);
      return { symbol: r.symbol, qty: r.qty, cost_usd: r.cost_usd, estimated: !!r.estimated, price, value, dayPct, isFund, status,
        debt_ratio: isFund ? null : lp?.debt_ratio ?? null, reasons: isFund ? "กองทุนคัดกรองโดยคณะกรรมการชะรีอะฮ์ของกองทุนเอง" : lp?.reasons || "",
        pnl: r.cost_usd ? (value ?? 0) - r.cost_usd : null, pnlPct: r.cost_usd && value != null ? value / r.cost_usd - 1 : null,
        avatar: avatarColor(r.symbol) };
    });
    holdings.sort((a, b) => (b.value || 0) - (a.value || 0));
    holdings.forEach((h) => (h.weight = total ? (h.value || 0) / total : 0));
    const cost = holdings.reduce((a, h) => a + (h.cost_usd || 0), 0);
    const holdingsValue = total;
    await ensure();
    const divRows = (await pool.query(`SELECT * FROM mine.my_dividends ORDER BY date DESC, id DESC`)).rows;
    const div = dividendSummary(divRows, bangkokToday().slice(0, 4));
    total += div.pending;                         // dividends not yet reinvested are cash in the portfolio
    const totalThb = fx ? total * fx : null;

    const monthNow = bangkokToday().slice(0, 7);
    const picks = satellitePicks(holdings, settings);
    const dcaSyms = [settings.dca_target, ...(settings.satellite_pct ? picks : [])];
    const dcaBoughtUsd = (await pool.query(
      `SELECT COALESCE(SUM(qty * price_usd + fee_usd), 0) AS v FROM mine.my_trades WHERE side='BUY' AND symbol = ANY($1) AND substr(date, 1, 7)=$2`,
      [dcaSyms, monthNow])).rows[0].v;
    const advice = makeAdvice({ holdings, total: holdingsValue, settings, fx, dcaBoughtUsd: Number(dcaBoughtUsd), picks });
    if (div.pending >= 1) advice.unshift({ kind: "buy", symbol: settings.dca_target, prefill: { side: "BUY", symbol: settings.dca_target, useDiv: true },
      text: `เงินปันผลรอลงทุน ${div.pending.toFixed(2)} USD: ใช้ซื้อ ${settings.dca_target} รวมกับ DCA รอบนี้` });
    if (div.purifyDue * (fx || 0) >= 1) advice.push({ kind: "info", text: `ชำระล้างปันผล: ควรบริจาคราว ${(div.purifyDue * fx).toFixed(0)} บาท (ดูส่วน "ปันผล")` });
    const plans = totalThb == null ? [] : planOptions({ valueThb: totalThb, goal: settings.goal_thb, dca: settings.dca_thb,
      satellite: settings.satellite_pct, picks, target: settings.dca_target });
    const scoreboard = await pickerScoreboard();

    const goal = settings.goal_thb, dca = settings.dca_thb;
    const eta = totalThb == null ? { flat: null, avg: null }
      : { flat: monthsToGoal(totalThb, goal, dca, 0), avg: monthsToGoal(totalThb, goal, dca, 0.08) };
    const actual = new Map();
    snaps.forEach((s) => actual.set(s.date.slice(0, 7), Number(s.total_thb)));
    if (totalThb != null) actual.set(monthNow, totalThb);
    const firstKey = [...actual.keys()].sort()[0] || monthNow;
    const horizon = Math.min(Math.max((eta.avg ?? eta.flat ?? 24) + 3, 6), 240);   // reach the goal on the 8% line, up to 20 years
    const labels = [], a = [], flat = [], avg = [];
    const mRate = Math.pow(1.08, 1 / 12) - 1;
    let vf = totalThb || 0, va = totalThb || 0;
    for (let k = firstKey; k <= addMonthKey(monthNow, horizon); k = addMonthKey(k, 1)) {
      labels.push(thMonth(k));
      a.push(actual.has(k) ? actual.get(k) : null);
      if (k < monthNow) { flat.push(null); avg.push(null); continue; }
      if (k > monthNow) { vf += dca; va = va * (1 + mRate) + dca; }
      flat.push(vf); avg.push(va);
    }
    const etaLabel = (n) => (n == null ? "–" : n === 0 ? "ถึงเป้าแล้ว" : thMonth(addMonthKey(monthNow, n)));
    const lastSnap = snaps[snaps.length - 1];

    return {
      name: settings.name, settings, asof: lastSnap?.date || null, fx, total, totalThb, cost,
      profit: holdingsValue - cost + div.totalNet, profitPct: cost ? (holdingsValue - cost + div.totalNet) / cost : null,
      div, divRows: divRows.slice(0, 24), holdingsValue, dayAbs: total - prevTotal, dayPct: prevTotal ? total / prevTotal - 1 : null,
      goal, dca, dcaTarget: settings.dca_target, progress: goal && totalThb ? Math.min(totalThb / goal, 1) : 0,
      remaining: totalThb == null ? null : Math.max(goal - totalThb, 0),
      eta, etaText: { flat: etaLabel(eta.flat), avg: etaLabel(eta.avg) }, advice, holdings, trades,
      estimated: holdings.some((h) => h.estimated), live: liveCount > 0,
      quoteTime: liveCount ? new Date(Math.max(...Object.values(live).map((q) => +q.time || 0))) : null,
      chart: { labels, actual: a, flat, avg, goal }, today: bangkokToday(),
      symbols: [...new Set([...holdings.map((h) => h.symbol), settings.dca_target])],
      plans, picks, scoreboard, etaLabel, thMonthFrom: (n) => (n == null ? "–" : thMonth(addMonthKey(monthNow, n))),
    };
  }

  // ---------------------------------------------------------------- write routes
  const post = poster(app, "/me");
  post("/me/trade", async (req, res, back) => {
    const side = req.body.side === "SELL" ? "SELL" : "BUY";
    const symbol = String(req.body.symbol || "").trim().toUpperCase();
    const qty = num(req.body.qty), price = num(req.body.price), fee = num(req.body.fee || 0, { allowZero: true });
    const date = /^\d{4}-\d{2}-\d{2}$/.test(req.body.date || "") ? req.body.date : bangkokToday();
    if (!SYMBOL_RE.test(symbol)) throw fail("ชื่อหุ้นไม่ถูกต้อง");
    if (qty == null || price == null || fee == null) throw fail("กรอกจำนวนหุ้นและราคาเป็นตัวเลขที่มากกว่า 0");
    await ensure();
    const settings = await getSettings();
    if (side === "BUY" && !settings.funds.includes(symbol) && (await tableExists("mine", "my_positions"))) {
      const st = (await pool.query(`SELECT status FROM mine.my_positions WHERE symbol=$1 ORDER BY date DESC LIMIT 1`, [symbol])).rows[0]?.status;
      if (st === "NOT_COMPLIANT") throw fail(`${symbol} ไม่ผ่านเกณฑ์ AAOIFI ระบบไม่บันทึกการซื้อ`);
    }
    const client = await pool.connect();
    try {
      await client.query("BEGIN");
      const cur = (await client.query(`SELECT qty, cost_usd FROM mine.my_holdings WHERE symbol=$1 FOR UPDATE`, [symbol])).rows[0];
      let r;
      try { r = applyTrade(cur ? { qty: cur.qty, cost: cur.cost_usd } : null, { side, qty, price, fee }); }
      catch (e) { throw fail(e.message); }
      if (r.qty === 0) await client.query(`DELETE FROM mine.my_holdings WHERE symbol=$1`, [symbol]);
      else await client.query(`INSERT INTO mine.my_holdings (symbol, qty, cost_usd, estimated) VALUES ($1,$2,$3,0)
        ON CONFLICT (symbol) DO UPDATE SET qty=EXCLUDED.qty, cost_usd=EXCLUDED.cost_usd`, [symbol, r.qty, r.cost]);
      await client.query(`INSERT INTO mine.my_trades (date, symbol, side, qty, price_usd, fee_usd, realized_usd, created_at)
        VALUES ($1,$2,$3,$4,$5,$6,$7,$8)`, [date, symbol, side, qty, price, fee, side === "SELL" ? r.realized : null, new Date().toISOString()]);
      if (!settings.seeded) await setMeta(client, "seeded", true);
      if (side === "BUY" && req.body.use_div === "1") await client.query(`UPDATE mine.my_dividends SET reinvested=1 WHERE reinvested=0`);
      await client.query("COMMIT");
      const qs = qty.toLocaleString("en-US", { maximumFractionDigits: 6 });
      back(res, side === "BUY" ? `บันทึกซื้อ ${symbol} ${qs} หุ้นแล้ว`
        : `บันทึกขาย ${symbol} ${qs} หุ้นแล้ว (${r.realized >= 0 ? "กำไร" : "ขาดทุน"} ${Math.abs(r.realized).toFixed(2)} USD)`);
    } catch (e) { await client.query("ROLLBACK"); throw e; } finally { client.release(); }
  });

  post("/me/holding", async (req, res, back) => {
    const symbol = String(req.body.symbol || "").trim().toUpperCase();
    const qty = num(req.body.qty, { allowZero: true }), cost = num(req.body.cost_usd, { allowZero: true });
    if (!SYMBOL_RE.test(symbol)) throw fail("ชื่อหุ้นไม่ถูกต้อง");
    if (qty == null || cost == null) throw fail("จำนวนหุ้นและต้นทุนต้องเป็นตัวเลข 0 ขึ้นไป");
    await ensure();
    if (qty === 0) await pool.query(`DELETE FROM mine.my_holdings WHERE symbol=$1`, [symbol]);
    else await pool.query(`INSERT INTO mine.my_holdings (symbol, qty, cost_usd, estimated) VALUES ($1,$2,$3,0)
      ON CONFLICT (symbol) DO UPDATE SET qty=EXCLUDED.qty, cost_usd=EXCLUDED.cost_usd, estimated=0`, [symbol, qty, cost]);
    await setMeta(pool, "seeded", true);
    back(res, qty === 0 ? `ลบ ${symbol} ออกจากพอร์ตแล้ว` : `แก้ยอด ${symbol} แล้ว`);
  });

  post("/me/dividend", async (req, res, back) => {
    const symbol = String(req.body.symbol || "").trim().toUpperCase();
    const net = num(req.body.net_usd), tax = num(req.body.tax_usd || 0, { allowZero: true });
    const date = /^\d{4}-\d{2}-\d{2}$/.test(req.body.date || "") ? req.body.date : bangkokToday();
    if (!SYMBOL_RE.test(symbol)) throw fail("ชื่อหุ้นไม่ถูกต้อง");
    if (net == null || tax == null) throw fail("กรอกยอดปันผลที่ได้รับเป็นตัวเลขที่มากกว่า 0");
    await ensure();
    const s = await getSettings();
    let rate = s.purify_rates[symbol] ?? null;                       // funds: rate published by the fund
    if (rate == null && !s.funds.includes(symbol) && (await tableExists("mine", "my_positions"))) {
      const r = (await pool.query(`SELECT impermissible_ratio FROM mine.my_positions WHERE symbol=$1 ORDER BY date DESC LIMIT 1`, [symbol])).rows[0];
      rate = r?.impermissible_ratio ?? null;                          // stocks: impermissible income share from the screen
    }
    await pool.query(`INSERT INTO mine.my_dividends (date, symbol, net_usd, tax_usd, purify_rate, created_at) VALUES ($1,$2,$3,$4,$5,$6)`,
      [date, symbol, net, tax, rate, new Date().toISOString()]);
    back(res, `บันทึกปันผล ${symbol} ${net.toFixed(2)} USD แล้ว`);
  });

  post("/me/dividend/:id/delete", async (req, res, back) => {
    const id = Number(req.params.id);
    if (!Number.isInteger(id)) throw fail("ไม่พบรายการ");
    await pool.query(`DELETE FROM mine.my_dividends WHERE id=$1`, [id]);
    back(res, "ลบรายการปันผลแล้ว");
  });

  post("/me/purified", async (req, res, back) => {
    await ensure();
    const r = await pool.query(`UPDATE mine.my_dividends SET purified=1 WHERE purified=0 AND purify_rate IS NOT NULL`);
    back(res, `บันทึกว่าบริจาคชำระล้างแล้ว (${r.rowCount} รายการ)`);
  });

  post("/me/purify-rate", async (req, res, back) => {
    const symbol = String(req.body.symbol || "").trim().toUpperCase();
    const pct = num(req.body.pct, { allowZero: true });
    if (!SYMBOL_RE.test(symbol) || pct == null || pct > 20) throw fail("ใส่สัดส่วนเป็น % เช่น 1.5 (ไม่เกิน 20%)");
    await ensure();
    const s = await getSettings();
    await setMeta(pool, "purify_rates", { ...s.purify_rates, [symbol]: pct / 100 });
    const r = await pool.query(`UPDATE mine.my_dividends SET purify_rate=$2 WHERE symbol=$1 AND purified=0`, [symbol, pct / 100]);
    back(res, `ตั้งสัดส่วนชำระล้าง ${symbol} = ${pct}% แล้ว (ปรับ ${r.rowCount} รายการที่ยังไม่บริจาค)`);
  });

  post("/me/plan", async (req, res, back) => {
    const dca = num(req.body.dca_thb, { allowZero: true });
    const sat = Number(req.body.satellite_pct);
    if (dca == null || ![0, 0.2].includes(sat)) throw fail("แผนไม่ถูกต้อง");
    await ensure();
    await setMeta(pool, "dca_thb", dca);
    await setMeta(pool, "satellite_pct", sat);
    back(res, `เปลี่ยนเป็นแผน DCA เดือนละ ${dca.toLocaleString("en-US")} บาท${sat ? " (ETF 80% + หุ้นเสริม 20%)" : " เข้า ETF ทั้งหมด"} แล้ว`);
  });

  post("/me/settings", async (req, res, back) => {
    const goal = num(req.body.goal_thb), dca = num(req.body.dca_thb, { allowZero: true });
    const target = String(req.body.dca_target || "").trim().toUpperCase();
    if (goal == null || dca == null) throw fail("เป้าหมายต้องมากกว่า 0 และเงิน DCA ต้องเป็น 0 ขึ้นไป");
    if (!SYMBOL_RE.test(target)) throw fail("ชื่อ ETF ไม่ถูกต้อง");
    await ensure();
    const s = await getSettings();
    if (!s.funds.includes(target)) throw fail(`${target} ไม่อยู่ในรายชื่อกองทุนฮะลาล (${s.funds.join(", ")})`);
    await setMeta(pool, "goal_thb", goal);
    await setMeta(pool, "dca_thb", dca);
    await setMeta(pool, "dca_target", target);
    back(res, "บันทึกการตั้งค่าแล้ว");
  });

  app.get("/me", async (req, res, next) => {
    try {
      const d = await minePortfolio();
      if (!d) return res.render("empty", { market: { key: "me", short: "จริง", name: "พอร์ตของฉัน" }, fmt, active: "me" });
      res.render("me", { d, fmt, active: "me", flash: flashFrom(req.query) });
    } catch (e) { next(e); }
  });

  return { minePortfolio, ensure, getSettings, setMeta };
}

module.exports = { register, applyTrade, makeAdvice, monthsToGoal, satellitePicks, dcaSplit, planOptions, twrOf, dividendSummary };
