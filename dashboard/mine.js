// "My real portfolio" (Postgres schema "mine"): one broker account split into sub-portfolios ("buckets"),
// e.g. "me" and "my child". Each bucket has its own holdings, trades, dividends, goal and monthly DCA.
// my_portfolio.py (cron) screens the holdings and saves daily snapshots. Nothing here places orders at a broker.

const { num, fail, poster, flashFrom } = require("./forms");

const DEFAULT_FUNDS = ["SPUS", "HLAL", "MNZL"];
const SYMBOL_RE = /^[A-Z0-9][A-Z0-9.\-]{0,14}$/;
const BUCKET_RE = /^[a-z0-9]{1,20}$/;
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

/** Sum holdings rows of several buckets into one row per symbol. */
function mergeHoldings(rows) {
  const m = new Map();
  for (const r of rows) {
    const x = m.get(r.symbol) || { symbol: r.symbol, qty: 0, cost_usd: 0, estimated: 0 };
    x.qty += r.qty; x.cost_usd += r.cost_usd || 0; x.estimated = Math.max(x.estimated, r.estimated || 0);
    m.set(r.symbol, x);
  }
  return [...m.values()];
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
  `CREATE TABLE IF NOT EXISTS mine.my_buckets (id TEXT PRIMARY KEY, name TEXT, goal_thb DOUBLE PRECISION, dca_thb DOUBLE PRECISION,
     dca_target TEXT, satellite_pct DOUBLE PRECISION DEFAULT 0, sort INTEGER DEFAULT 0, created_at TEXT)`,
  `CREATE TABLE IF NOT EXISTS mine.my_holdings (bucket TEXT NOT NULL DEFAULT 'me', symbol TEXT, qty DOUBLE PRECISION,
     cost_usd DOUBLE PRECISION, estimated INTEGER DEFAULT 0, PRIMARY KEY (bucket, symbol))`,
  `CREATE TABLE IF NOT EXISTS mine.my_dividends (id SERIAL PRIMARY KEY, date TEXT, symbol TEXT, net_usd DOUBLE PRECISION,
     tax_usd DOUBLE PRECISION, purify_rate DOUBLE PRECISION, reinvested INTEGER DEFAULT 0, purified INTEGER DEFAULT 0, created_at TEXT)`,
  `CREATE TABLE IF NOT EXISTS mine.my_trades (id SERIAL PRIMARY KEY, date TEXT, symbol TEXT, side TEXT, qty DOUBLE PRECISION,
     price_usd DOUBLE PRECISION, fee_usd DOUBLE PRECISION, realized_usd DOUBLE PRECISION, created_at TEXT)`,
  // older tables (one portfolio): add the bucket column; everything that existed belongs to "me"
  `ALTER TABLE mine.my_holdings ADD COLUMN IF NOT EXISTS bucket TEXT NOT NULL DEFAULT 'me'`,
  `ALTER TABLE mine.my_trades ADD COLUMN IF NOT EXISTS bucket TEXT NOT NULL DEFAULT 'me'`,
  `ALTER TABLE mine.my_dividends ADD COLUMN IF NOT EXISTS bucket TEXT NOT NULL DEFAULT 'me'`,
];

function register(app, { pool, quotes, fmt, avatarColor, tableExists, meta }) {
  let migrated = false;

  async function ensure(client = pool) {
    if (migrated && client === pool) return;
    for (const sql of DDL) await client.query(sql);
    // old primary key (symbol) -> (bucket, symbol)
    const pk = (await client.query(`SELECT a.attname FROM pg_index i JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = ANY(i.indkey)
      WHERE i.indrelid = 'mine.my_holdings'::regclass AND i.indisprimary`)).rows.map((r) => r.attname);
    if (pk.length === 1) {
      await client.query(`ALTER TABLE mine.my_holdings DROP CONSTRAINT IF EXISTS my_holdings_pkey`);
      await client.query(`ALTER TABLE mine.my_holdings ADD PRIMARY KEY (bucket, symbol)`);
    }
    // the first bucket ("me") takes the settings the single portfolio had
    const m = await meta("mine");
    await client.query(`INSERT INTO mine.my_buckets (id, name, goal_thb, dca_thb, dca_target, satellite_pct, sort, created_at)
      VALUES ('me', 'ของฉัน', $1, $2, $3, $4, 0, $5) ON CONFLICT (id) DO NOTHING`,
      [Number(m.goal_thb ?? 100000), Number(m.dca_thb ?? 0), (m.dca_target || "SPUS").toUpperCase(), Number(m.satellite_pct ?? 0),
       new Date().toISOString()]);
    if (client === pool) migrated = true;
  }

  /** Account-wide settings (shared by all buckets). */
  async function getAccount() {
    const m = (await tableExists("mine", "meta")) ? await meta("mine") : {};
    return {
      name: m.name || "พอร์ตของฉัน", seeded: !!m.seeded, max_weight_warn: Number(m.max_weight_warn ?? 0.35),
      funds: [...new Set((m.funds || DEFAULT_FUNDS).map((s) => s.toUpperCase()))], purify_rates: m.purify_rates || {},
    };
  }
  async function getBuckets() {
    return (await pool.query(`SELECT * FROM mine.my_buckets ORDER BY sort, created_at`)).rows.map((b) => ({
      ...b, goal_thb: Number(b.goal_thb), dca_thb: Number(b.dca_thb), satellite_pct: Number(b.satellite_pct || 0),
      dca_target: (b.dca_target || "SPUS").toUpperCase() }));
  }
  /** Settings used by the page for one bucket (or "all"). */
  function settingsFor(acc, b) {
    return { ...acc, goal_thb: b.goal_thb, dca_thb: b.dca_thb, dca_target: b.dca_target, satellite_pct: b.satellite_pct,
      funds: [...new Set([...acc.funds, b.dca_target])] };
  }
  async function setMeta(client, key, value) {
    await client.query(`INSERT INTO mine.meta (key, value) VALUES ($1, $2) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value`,
      [key, JSON.stringify(value)]);
  }

  /** First visit after upgrading from the JSON-file version: copy holdings from the latest cron snapshot into "me". */
  async function seedFromSnapshot() {
    if (!(await tableExists("mine", "my_snapshots"))) return;
    const acc = await getAccount();
    if (acc.seeded) return;
    const last = (await pool.query(`SELECT date, goal_thb FROM mine.my_snapshots ORDER BY date DESC LIMIT 1`)).rows[0];
    if (!last) return;
    const client = await pool.connect();
    try {
      await client.query("BEGIN");
      const pos = (await client.query(`SELECT * FROM mine.my_positions WHERE date=$1`, [last.date])).rows;
      for (const p of pos)
        await client.query(`INSERT INTO mine.my_holdings (bucket, symbol, qty, cost_usd, estimated) VALUES ('me',$1,$2,$3,$4)
          ON CONFLICT (bucket, symbol) DO NOTHING`, [p.symbol, p.qty, p.cost_usd, p.qty_estimated || 0]);
      const adv = JSON.parse((await client.query(`SELECT payload FROM mine.my_advice WHERE date=$1`, [last.date])).rows[0]?.payload || "{}");
      if (adv.name) await setMeta(client, "name", adv.name);
      await client.query(`UPDATE mine.my_buckets SET goal_thb=$1, dca_thb=$2, dca_target=$3 WHERE id='me'`,
        [Number(last.goal_thb), Number(adv.dca_thb || 0), adv.dca_target || "SPUS"]);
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

  /** Daily totals (THB) of one bucket for the chart. "me" also uses the history from before buckets existed. */
  async function historyFor(bucketId) {
    const snaps = (await tableExists("mine", "my_snapshots"))
      ? (await pool.query(`SELECT date, total_thb, fx FROM mine.my_snapshots ORDER BY date`)).rows : [];
    if (bucketId === "all") return snaps;
    const bs = (await tableExists("mine", "my_bucket_snapshots"))
      ? (await pool.query(`SELECT date, total_thb FROM mine.my_bucket_snapshots WHERE bucket=$1 ORDER BY date`, [bucketId])).rows : [];
    if (bucketId !== "me") return bs;
    const first = bs[0]?.date;
    return [...snaps.filter((s) => !first || s.date < first), ...bs];
  }

  /**
   * One bucket ("me", a child...) or the whole account ("all").
   * Returns everything the page needs, or null before the first data exists.
   */
  async function portfolioFor(bucketId = "me") {
    await ensure();
    await seedFromSnapshot();
    const acc = await getAccount();
    if (!acc.seeded) return null;
    const buckets = await getBuckets();
    const isAll = bucketId === "all";
    const bucket = isAll
      ? { id: "all", name: "ทั้งบัญชี", goal_thb: buckets.reduce((a, b) => a + b.goal_thb, 0),
          dca_thb: buckets.reduce((a, b) => a + b.dca_thb, 0), dca_target: buckets[0]?.dca_target || "SPUS", satellite_pct: 0 }
      : buckets.find((b) => b.id === bucketId);
    if (!bucket) return undefined;
    const settings = settingsFor(acc, bucket);

    const allRows = (await pool.query(`SELECT bucket, symbol, qty, cost_usd, estimated FROM mine.my_holdings WHERE qty > 1e-9 ORDER BY symbol`)).rows;
    const rows = isAll ? mergeHoldings(allRows) : allRows.filter((r) => r.bucket === bucketId);
    const lastPos = (await tableExists("mine", "my_positions")) ? Object.fromEntries((await pool.query(
      `SELECT DISTINCT ON (symbol) symbol, date, status, price, debt_ratio, reasons FROM mine.my_positions ORDER BY symbol, date DESC`)).rows
      .map((r) => [r.symbol, r])) : {};
    const snaps = await historyFor(bucketId);
    const allTrades = (await pool.query(`SELECT * FROM mine.my_trades ORDER BY date DESC, id DESC LIMIT 200`)).rows;
    const trades = (isAll ? allTrades : allTrades.filter((t) => t.bucket === bucketId)).slice(0, 30);
    const lastTradePrice = Object.fromEntries([...allTrades].reverse().map((t) => [t.symbol, t.price_usd]));

    const symbolsAll = [...new Set(allRows.map((r) => r.symbol))];
    const live = await quotes.getQuotes([...symbolsAll, "THB=X"]);
    const acctLast = (await tableExists("mine", "my_snapshots"))
      ? (await pool.query(`SELECT date, fx FROM mine.my_snapshots ORDER BY date DESC LIMIT 1`)).rows[0] : null;
    const lastFx = acctLast?.fx ?? null;
    const fx = live["THB=X"]?.price ?? lastFx ?? null;
    const priceOf = (s) => live[s]?.price ?? lastPos[s]?.price ?? lastTradePrice[s] ?? null;

    let total = 0, prevTotal = 0, liveCount = 0;
    const holdings = rows.map((r) => {
      const q = live[r.symbol];
      if (q?.price != null) liveCount++;
      const price = priceOf(r.symbol);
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

    const allDiv = (await pool.query(`SELECT * FROM mine.my_dividends ORDER BY date DESC, id DESC`)).rows;
    const divRows = isAll ? allDiv : allDiv.filter((r) => r.bucket === bucketId);
    const div = dividendSummary(divRows, bangkokToday().slice(0, 4));
    total += div.pending;                         // dividends not yet reinvested are cash in the portfolio
    const totalThb = fx ? total * fx : null;

    // per-bucket summary (tabs and the "all" view)
    const monthNow = bangkokToday().slice(0, 7);
    const boughtThisMonth = (bid, syms) => allTrades.filter((t) => t.bucket === bid && t.side === "BUY" && syms.includes(t.symbol)
      && String(t.date).slice(0, 7) === monthNow).reduce((a, t) => a + t.qty * t.price_usd + (t.fee_usd || 0), 0);
    const bucketCards = buckets.map((b) => {
      const v = allRows.filter((r) => r.bucket === b.id).reduce((a, r) => a + r.qty * (priceOf(r.symbol) || 0), 0)
        + dividendSummary(allDiv.filter((r) => r.bucket === b.id), 0).pending;
      const thb = fx ? v * fx : null;
      const bought = boughtThisMonth(b.id, [b.dca_target]);
      return { ...b, valueThb: thb, progress: b.goal_thb && thb ? Math.min(thb / b.goal_thb, 1) : 0,
        dcaDone: b.dca_thb > 0 && fx ? bought >= (b.dca_thb / fx) * 0.9 : null,
        eta: thb == null ? null : monthsToGoal(thb, b.goal_thb, b.dca_thb, 0.08) };
    });

    const picks = isAll ? [] : satellitePicks(holdings, settings);
    let advice;
    if (isAll) {
      advice = makeAdvice({ holdings, total: holdingsValue, settings: { ...settings, dca_thb: 0 }, fx, dcaBoughtUsd: 0 })
        .map((a) => ({ ...a, prefill: undefined }));
      for (const c of bucketCards) if (c.dca_thb > 0)
        advice.push(c.dcaDone ? { kind: "done", text: `${c.name}: DCA เดือนนี้ซื้อแล้ว ✓` }
          : { kind: "buy", text: `${c.name}: DCA เดือนนี้ ซื้อ ${c.dca_target} ${c.dca_thb.toLocaleString("en-US")} บาท`, href: `/me?b=${c.id}` });
    } else {
      const dcaSyms = [settings.dca_target, ...(settings.satellite_pct ? picks : [])];
      advice = makeAdvice({ holdings, total: holdingsValue, settings, fx, dcaBoughtUsd: boughtThisMonth(bucketId, dcaSyms), picks });
      if (div.pending >= 1) advice.unshift({ kind: "buy", symbol: settings.dca_target, prefill: { side: "BUY", symbol: settings.dca_target, useDiv: true },
        text: `เงินปันผลรอลงทุน ${div.pending.toFixed(2)} USD: ใช้ซื้อ ${settings.dca_target} รวมกับ DCA รอบนี้` });
    }
    if (div.purifyDue * (fx || 0) >= 1) advice.push({ kind: "info", text: `ชำระล้างปันผล: ควรบริจาคราว ${(div.purifyDue * fx).toFixed(0)} บาท (ดูส่วน "ปันผล")` });
    const plans = isAll || totalThb == null ? [] : planOptions({ valueThb: totalThb, goal: settings.goal_thb, dca: settings.dca_thb,
      satellite: settings.satellite_pct, picks, target: settings.dca_target });
    const scoreboard = isAll ? null : await pickerScoreboard();

    const goal = settings.goal_thb, dca = settings.dca_thb;
    const eta = totalThb == null ? { flat: null, avg: null }
      : { flat: monthsToGoal(totalThb, goal, dca, 0), avg: monthsToGoal(totalThb, goal, dca, 0.08) };
    const actual = new Map();
    snaps.forEach((s) => actual.set(String(s.date).slice(0, 7), Number(s.total_thb)));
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
    const bucketName = Object.fromEntries(buckets.map((b) => [b.id, b.name]));

    return {
      name: acc.name, bucket, buckets: bucketCards, bucketName, isAll, settings, asof: lastSnap?.date || acctLast?.date || null, fx, total, totalThb, cost,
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
  const bucketOf = (req) => (BUCKET_RE.test(String(req.body.bucket || "")) ? req.body.bucket : "me");
  const post = poster(app, (req) => `/me?b=${bucketOf(req)}`);
  async function requireBucket(req) {
    await ensure();
    const id = bucketOf(req);
    const b = (await getBuckets()).find((x) => x.id === id);
    if (!b) throw fail("ไม่พบพอร์ตย่อยนี้");
    return b;
  }

  post("/me/trade", async (req, res, back) => {
    const b = await requireBucket(req);
    const side = req.body.side === "SELL" ? "SELL" : "BUY";
    const symbol = String(req.body.symbol || "").trim().toUpperCase();
    const qty = num(req.body.qty), price = num(req.body.price), fee = num(req.body.fee || 0, { allowZero: true });
    const date = /^\d{4}-\d{2}-\d{2}$/.test(req.body.date || "") ? req.body.date : bangkokToday();
    if (!SYMBOL_RE.test(symbol)) throw fail("ชื่อหุ้นไม่ถูกต้อง");
    if (qty == null || price == null || fee == null) throw fail("กรอกจำนวนหุ้นและราคาเป็นตัวเลขที่มากกว่า 0");
    const acc = await getAccount();
    const funds = [...acc.funds, b.dca_target];
    if (side === "BUY" && !funds.includes(symbol) && (await tableExists("mine", "my_positions"))) {
      const st = (await pool.query(`SELECT status FROM mine.my_positions WHERE symbol=$1 ORDER BY date DESC LIMIT 1`, [symbol])).rows[0]?.status;
      if (st === "NOT_COMPLIANT") throw fail(`${symbol} ไม่ผ่านเกณฑ์ AAOIFI ระบบไม่บันทึกการซื้อ`);
    }
    const client = await pool.connect();
    try {
      await client.query("BEGIN");
      const cur = (await client.query(`SELECT qty, cost_usd FROM mine.my_holdings WHERE bucket=$1 AND symbol=$2 FOR UPDATE`, [b.id, symbol])).rows[0];
      let r;
      try { r = applyTrade(cur ? { qty: cur.qty, cost: cur.cost_usd } : null, { side, qty, price, fee }); }
      catch (e) { throw fail(`${b.name}: ${e.message}`); }
      if (r.qty === 0) await client.query(`DELETE FROM mine.my_holdings WHERE bucket=$1 AND symbol=$2`, [b.id, symbol]);
      else await client.query(`INSERT INTO mine.my_holdings (bucket, symbol, qty, cost_usd, estimated) VALUES ($1,$2,$3,$4,0)
        ON CONFLICT (bucket, symbol) DO UPDATE SET qty=EXCLUDED.qty, cost_usd=EXCLUDED.cost_usd`, [b.id, symbol, r.qty, r.cost]);
      await client.query(`INSERT INTO mine.my_trades (bucket, date, symbol, side, qty, price_usd, fee_usd, realized_usd, created_at)
        VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9)`, [b.id, date, symbol, side, qty, price, fee, side === "SELL" ? r.realized : null, new Date().toISOString()]);
      if (!acc.seeded) await setMeta(client, "seeded", true);
      if (side === "BUY" && req.body.use_div === "1")
        await client.query(`UPDATE mine.my_dividends SET reinvested=1 WHERE reinvested=0 AND bucket=$1`, [b.id]);
      await client.query("COMMIT");
      const qs = qty.toLocaleString("en-US", { maximumFractionDigits: 6 });
      back(res, side === "BUY" ? `${b.name}: บันทึกซื้อ ${symbol} ${qs} หุ้นแล้ว`
        : `${b.name}: บันทึกขาย ${symbol} ${qs} หุ้นแล้ว (${r.realized >= 0 ? "กำไร" : "ขาดทุน"} ${Math.abs(r.realized).toFixed(2)} USD)`);
    } catch (e) { await client.query("ROLLBACK"); throw e; } finally { client.release(); }
  });

  post("/me/holding", async (req, res, back) => {
    const b = await requireBucket(req);
    const symbol = String(req.body.symbol || "").trim().toUpperCase();
    const qty = num(req.body.qty, { allowZero: true }), cost = num(req.body.cost_usd, { allowZero: true });
    if (!SYMBOL_RE.test(symbol)) throw fail("ชื่อหุ้นไม่ถูกต้อง");
    if (qty == null || cost == null) throw fail("จำนวนหุ้นและต้นทุนต้องเป็นตัวเลข 0 ขึ้นไป");
    if (qty === 0) await pool.query(`DELETE FROM mine.my_holdings WHERE bucket=$1 AND symbol=$2`, [b.id, symbol]);
    else await pool.query(`INSERT INTO mine.my_holdings (bucket, symbol, qty, cost_usd, estimated) VALUES ($1,$2,$3,$4,0)
      ON CONFLICT (bucket, symbol) DO UPDATE SET qty=EXCLUDED.qty, cost_usd=EXCLUDED.cost_usd, estimated=0`, [b.id, symbol, qty, cost]);
    await setMeta(pool, "seeded", true);
    back(res, qty === 0 ? `ลบ ${symbol} ออกจาก${b.name}แล้ว` : `แก้ยอด ${symbol} แล้ว`);
  });

  post("/me/dividend", async (req, res, back) => {
    const b = await requireBucket(req);
    const symbol = String(req.body.symbol || "").trim().toUpperCase();
    const net = num(req.body.net_usd), tax = num(req.body.tax_usd || 0, { allowZero: true });
    const date = /^\d{4}-\d{2}-\d{2}$/.test(req.body.date || "") ? req.body.date : bangkokToday();
    if (!SYMBOL_RE.test(symbol)) throw fail("ชื่อหุ้นไม่ถูกต้อง");
    if (net == null || tax == null) throw fail("กรอกยอดปันผลที่ได้รับเป็นตัวเลขที่มากกว่า 0");
    const acc = await getAccount();
    let rate = acc.purify_rates[symbol] ?? null;                     // funds: rate published by the fund
    if (rate == null && !acc.funds.includes(symbol) && (await tableExists("mine", "my_positions"))) {
      const r = (await pool.query(`SELECT impermissible_ratio FROM mine.my_positions WHERE symbol=$1 ORDER BY date DESC LIMIT 1`, [symbol])).rows[0];
      rate = r?.impermissible_ratio ?? null;                          // stocks: impermissible income share from the screen
    }
    await pool.query(`INSERT INTO mine.my_dividends (bucket, date, symbol, net_usd, tax_usd, purify_rate, created_at) VALUES ($1,$2,$3,$4,$5,$6,$7)`,
      [b.id, date, symbol, net, tax, rate, new Date().toISOString()]);
    back(res, `${b.name}: บันทึกปันผล ${symbol} ${net.toFixed(2)} USD แล้ว`);
  });

  post("/me/dividend/:id/delete", async (req, res, back) => {
    const id = Number(req.params.id);
    if (!Number.isInteger(id)) throw fail("ไม่พบรายการ");
    await pool.query(`DELETE FROM mine.my_dividends WHERE id=$1`, [id]);
    back(res, "ลบรายการปันผลแล้ว");
  });

  post("/me/purified", async (req, res, back) => {
    const b = await requireBucket(req);
    const r = await pool.query(`UPDATE mine.my_dividends SET purified=1 WHERE purified=0 AND purify_rate IS NOT NULL AND bucket=$1`, [b.id]);
    back(res, `บันทึกว่าบริจาคชำระล้างแล้ว (${r.rowCount} รายการ)`);
  });

  post("/me/purify-rate", async (req, res, back) => {
    const symbol = String(req.body.symbol || "").trim().toUpperCase();
    const pct = num(req.body.pct, { allowZero: true });
    if (!SYMBOL_RE.test(symbol) || pct == null || pct > 20) throw fail("ใส่สัดส่วนเป็น % เช่น 1.5 (ไม่เกิน 20%)");
    await ensure();
    const acc = await getAccount();
    await setMeta(pool, "purify_rates", { ...acc.purify_rates, [symbol]: pct / 100 });
    const r = await pool.query(`UPDATE mine.my_dividends SET purify_rate=$2 WHERE symbol=$1 AND purified=0`, [symbol, pct / 100]);
    back(res, `ตั้งสัดส่วนชำระล้าง ${symbol} = ${pct}% แล้ว (ปรับ ${r.rowCount} รายการที่ยังไม่บริจาค)`);
  });

  post("/me/plan", async (req, res, back) => {
    const b = await requireBucket(req);
    const dca = num(req.body.dca_thb, { allowZero: true });
    const sat = Number(req.body.satellite_pct);
    if (dca == null || ![0, 0.2].includes(sat)) throw fail("แผนไม่ถูกต้อง");
    await pool.query(`UPDATE mine.my_buckets SET dca_thb=$2, satellite_pct=$3 WHERE id=$1`, [b.id, dca, sat]);
    back(res, `${b.name}: เปลี่ยนเป็นแผน DCA เดือนละ ${dca.toLocaleString("en-US")} บาท${sat ? " (ETF 80% + หุ้นเสริม 20%)" : " เข้า ETF ทั้งหมด"} แล้ว`);
  });

  post("/me/settings", async (req, res, back) => {
    const b = await requireBucket(req);
    const goal = num(req.body.goal_thb), dca = num(req.body.dca_thb, { allowZero: true });
    const target = String(req.body.dca_target || "").trim().toUpperCase();
    const name = String(req.body.name || "").trim().slice(0, 30) || b.name;
    if (goal == null || dca == null) throw fail("เป้าหมายต้องมากกว่า 0 และเงิน DCA ต้องเป็น 0 ขึ้นไป");
    const acc = await getAccount();
    if (!acc.funds.includes(target)) throw fail(`${target} ไม่อยู่ในรายชื่อกองทุนฮะลาล (${acc.funds.join(", ")})`);
    await pool.query(`UPDATE mine.my_buckets SET name=$2, goal_thb=$3, dca_thb=$4, dca_target=$5 WHERE id=$1`, [b.id, name, goal, dca, target]);
    back(res, `บันทึกการตั้งค่า${name}แล้ว`);
  });

  // new sub-portfolio
  const postNew = poster(app, "/me");
  postNew("/me/bucket/new", async (req, res) => {
    await ensure();
    const name = String(req.body.name || "").trim().slice(0, 30);
    const goal = num(req.body.goal_thb), dca = num(req.body.dca_thb || 0, { allowZero: true });
    if (!name) throw fail("ตั้งชื่อพอร์ตย่อยก่อน เช่น ลูก");
    if (goal == null || dca == null) throw fail("เป้าหมายต้องมากกว่า 0 และเงิน DCA ต้องเป็น 0 ขึ้นไป");
    const buckets = await getBuckets();
    if (buckets.length >= 8) throw fail("มีพอร์ตย่อยได้ไม่เกิน 8 พอร์ต");
    const id = "b" + Date.now().toString(36);
    await pool.query(`INSERT INTO mine.my_buckets (id, name, goal_thb, dca_thb, dca_target, satellite_pct, sort, created_at)
      VALUES ($1,$2,$3,$4,$5,0,$6,$7)`, [id, name, goal, dca, buckets[0]?.dca_target || "SPUS", buckets.length, new Date().toISOString()]);
    await setMeta(pool, "seeded", true);
    res.redirect(303, `/me?b=${id}&ok=${encodeURIComponent(`สร้าง${name}แล้ว บันทึกการซื้อครั้งแรกได้เลย`)}`);
  });

  post("/me/bucket/delete", async (req, res) => {
    const b = await requireBucket(req);
    if (b.id === "me") throw fail("ลบพอร์ตหลักไม่ได้");
    const used = (await pool.query(`SELECT (SELECT COUNT(*) FROM mine.my_holdings WHERE bucket=$1) + (SELECT COUNT(*) FROM mine.my_trades WHERE bucket=$1)
      + (SELECT COUNT(*) FROM mine.my_dividends WHERE bucket=$1) AS n`, [b.id])).rows[0].n;
    if (Number(used) > 0) throw fail("ลบได้เฉพาะพอร์ตย่อยที่ยังไม่มีรายการ");
    await pool.query(`DELETE FROM mine.my_buckets WHERE id=$1`, [b.id]);
    res.redirect(303, `/me?ok=${encodeURIComponent(`ลบ${b.name}แล้ว`)}`);
  });

  app.get("/me", async (req, res, next) => {
    try {
      const b = req.query.b === "all" || BUCKET_RE.test(String(req.query.b || "")) ? String(req.query.b) : "me";
      const d = await portfolioFor(b);
      if (d === undefined) return res.redirect(303, "/me");
      if (!d) return res.render("empty", { market: { key: "me", short: "จริง", name: "พอร์ตของฉัน" }, fmt, active: "me" });
      res.render("me", { d, fmt, active: "me", flash: flashFrom(req.query) });
    } catch (e) { next(e); }
  });

  return { minePortfolio: () => portfolioFor("all"), portfolioFor, ensure, getAccount, setMeta };
}

module.exports = { register, applyTrade, makeAdvice, monthsToGoal, satellitePicks, dcaSplit, planOptions, twrOf, dividendSummary, mergeHoldings };
