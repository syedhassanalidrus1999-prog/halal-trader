// Halal Trader dashboard — paper-trading portfolios from Postgres (schemas "th" and "us"),
// valued with near-real-time quotes (falls back to the last cron prices).
// Env: DATABASE_URL (required), DASHBOARD_USER + DASHBOARD_PASSWORD (basic auth), PORT, LIVE_QUOTES=0 to disable Yahoo
const express = require("express");
const path = require("path");
const crypto = require("crypto");
const { Pool } = require("pg");
const quotes = require("./quotes");

const MARKETS = {
  th: { key: "th", name: "หุ้นไทย", short: "TH", currency: "THB", qtyDigits: 0, tz: "Asia/Bangkok",
        strategy: "Momentum 5 ตัว (12 เดือน) พร้อม buffer", index: "^SET.BK", indexName: "SET Index" },
  thdca: { key: "thdca", name: "หุ้นไทย DCA", short: "TH", currency: "THB", qtyDigits: 0, tz: "Asia/Bangkok",
        strategy: "Momentum 5 ตัว เริ่ม 100,000 บาท เติมเดือนละ 2,000 บาท", index: "^SET.BK", indexName: "SET Index", dca: true, dcaAmount: 2000 },
  us: { key: "us", name: "หุ้นสหรัฐฯ", short: "US", currency: "USD", qtyDigits: 2, tz: "America/New_York",
        strategy: "ถือหุ้นฮะลาลทุกตัวเท่ากัน พร้อม band 0.3%", index: "^GSPC", indexName: "S&P 500" },
  usdca: { key: "usdca", name: "หุ้นสหรัฐฯ DCA", short: "US", currency: "USD", qtyDigits: 2, tz: "America/New_York",
        strategy: "ถือหุ้นฮะลาลทุกตัวเท่ากัน เริ่ม 3,000 USD เติมเดือนละ 60 USD", index: "^GSPC", indexName: "S&P 500", dca: true, dcaAmount: 60 },
  etfdca: { key: "etfdca", name: "ETF ฮะลาล DCA", short: "ETF", currency: "USD", qtyDigits: 2, tz: "America/New_York",
        strategy: "DCA เข้า ETF ฮะลาลตัวเดียว เงินเท่าพอร์ตสหรัฐฯ DCA", index: "^GSPC", indexName: "S&P 500", dca: true, dcaAmount: 60, fund: true,
        compareWith: "usdca", benchLabel: "ระบบเลือกหุ้นเอง (US DCA)", benchShort: "ระบบ US DCA" },
};
const WATCH = [
  { symbol: "^SET.BK", name: "SET Index", note: "ดัชนีตลาดหุ้นไทย" },
  { symbol: "^GSPC", name: "S&P 500", note: "ดัชนีหุ้นใหญ่สหรัฐฯ" },
  { symbol: "THB=X", name: "USD/THB", note: "ค่าเงินบาทต่อดอลลาร์" },
];

const url = process.env.DATABASE_URL;
if (!url) {
  console.error("DATABASE_URL is not set");
  process.exit(1);
}
const pool = new Pool({
  connectionString: url,
  ssl: /localhost|127\.0\.0\.1|host=\/|\.railway\.internal/.test(url) ? false : { rejectUnauthorized: false },
});

const app = express();
app.set("view engine", "ejs");
app.set("views", path.join(__dirname, "views"));
app.use("/public", express.static(path.join(__dirname, "public")));
app.use("/fonts", express.static(path.join(path.dirname(require.resolve("@fontsource/ibm-plex-sans-thai/package.json")), "files"), { maxAge: "30d" }));
app.get("/vendor/chart.js", (req, res) =>
  res.sendFile(path.join(path.dirname(require.resolve("chart.js")), "chart.umd.min.js")));

// ---------------------------------------------------------------- basic auth (portfolio data is private)
const USER = process.env.DASHBOARD_USER;
const PASS = process.env.DASHBOARD_PASSWORD;
function safeEqual(a, b) {
  const x = Buffer.from(a || "");
  const y = Buffer.from(b || "");
  return x.length === y.length && crypto.timingSafeEqual(x, y);
}
app.get("/health", (req, res) => res.json({ ok: true }));
app.use((req, res, next) => {
  if (!USER || !PASS) return next();
  const [type, token] = (req.headers.authorization || "").split(" ");
  if (type === "Basic" && token) {
    const [u, ...rest] = Buffer.from(token, "base64").toString().split(":");
    if (safeEqual(u, USER) && safeEqual(rest.join(":"), PASS)) return next();
  }
  res.set("WWW-Authenticate", 'Basic realm="Halal Trader"').status(401).send("Authentication required");
});

// ---------------------------------------------------------------- helpers
async function schemaExists(m) {
  const r = await pool.query(
    "SELECT 1 FROM information_schema.tables WHERE table_schema=$1 AND table_name='meta'", [m]);
  return r.rowCount > 0;
}
async function tableExists(m, t) {
  const r = await pool.query(
    "SELECT 1 FROM information_schema.tables WHERE table_schema=$1 AND table_name=$2", [m, t]);
  return r.rowCount > 0;
}
async function meta(m) {
  const r = await pool.query(`SELECT key, value FROM "${m}".meta`);
  return Object.fromEntries(r.rows.map((x) => [x.key, JSON.parse(x.value)]));
}
function maxDrawdown(values) {
  let peak = -Infinity, dd = 0;
  for (const v of values) {
    peak = Math.max(peak, v);
    dd = Math.min(dd, v / peak - 1);
  }
  return dd;
}
// Average cost per share (fees included) from the trade history
function averageCosts(trades) {
  const pos = {};
  for (const t of trades) {
    const p = (pos[t.symbol] ||= { qty: 0, cost: 0 });
    if (t.side === "BUY") {
      p.qty += t.qty;
      p.cost += t.qty * t.price + t.fee;
    } else if (p.qty > 0) {
      const avg = p.cost / p.qty;
      p.cost -= avg * Math.min(t.qty, p.qty);
      p.qty -= t.qty;
    }
  }
  return Object.fromEntries(Object.entries(pos).map(([s, p]) => [s, p.qty > 1e-9 ? p.cost / p.qty : null]));
}
// Colour for a % change: red <- neutral -> green
function heatColor(pct, cap) {
  if (pct == null || Number.isNaN(pct)) return "#d6dae0";
  const t = Math.max(-1, Math.min(1, pct / cap));
  const neutral = [226, 230, 235], gain = [18, 161, 80], loss = [229, 72, 77];
  const to = t >= 0 ? gain : loss;
  const k = Math.pow(Math.abs(t), 0.7);
  return `rgb(${neutral.map((n, i) => Math.round(n + (to[i] - n) * k)).join(",")})`;
}
// Small inline SVG line for a list of numbers
function sparkline(values, w = 96, h = 28) {
  const v = values.filter((x) => x != null && Number.isFinite(x));
  if (v.length < 2) return "";
  const lo = Math.min(...v), hi = Math.max(...v), span = hi - lo || 1;
  const pts = v.map((x, i) => `${((i / (v.length - 1)) * (w - 2) + 1).toFixed(1)},${(h - 2 - ((x - lo) / span) * (h - 4)).toFixed(1)}`);
  const up = v[v.length - 1] >= v[0];
  return `<svg class="spark" width="${w}" height="${h}" viewBox="0 0 ${w} ${h}" aria-hidden="true"><polyline fill="none" stroke="${up ? "#12a150" : "#e5484d"}" stroke-width="1.6" stroke-linejoin="round" stroke-linecap="round" points="${pts.join(" ")}"/></svg>`;
}
const AVATAR = ["#0f7b5f", "#2f6fdb", "#c2410c", "#7c3aed", "#0e7490", "#b45309", "#be185d", "#4d7c0f"];
function avatarColor(sym) {
  let h = 0;
  for (const c of sym) h = (h * 31 + c.charCodeAt(0)) >>> 0;
  return AVATAR[h % AVATAR.length];
}
function alignIndex(dates, rows) {
  if (!rows.length) return dates.map(() => null);
  let j = 0, last = null;
  return dates.map((d) => {
    while (j < rows.length && rows[j].d <= d) last = rows[j++].c;
    return last;
  });
}
// Time-weighted value index: removes the effect of deposits, so returns measure the strategy, not the saving.
// rows: [{s, b, c}] where c = total money put in so far. Returns [{s, b}] starting at 1.
function timeWeighted(rows) {
  const out = [];
  rows.forEach((r, k) => {
    if (k === 0) return out.push({ s: 1, b: 1 });
    const p = rows[k - 1], dep = (r.c ?? p.c ?? 0) - (p.c ?? 0), o = out[k - 1];
    out.push({
      s: p.s > 0 ? o.s * ((r.s - dep) / p.s) : o.s,
      b: p.b > 0 ? o.b * ((r.b - dep) / p.b) : o.b,
    });
  });
  return out;
}
function addDays(iso, n) {
  const d = new Date(iso + "T00:00:00Z");
  d.setUTCDate(d.getUTCDate() + n);
  return d.toISOString().slice(0, 10);
}

// ---------------------------------------------------------------- portfolio model
async function portfolio(m, { withDetail = false } = {}) {
  if (!(await schemaExists(m))) return null;
  const mt = await meta(m);
  if (mt.cash === undefined) return null;
  const M = MARKETS[m];
  const init = mt.initial_cash;

  const hasContrib = (await pool.query(
    "SELECT 1 FROM information_schema.columns WHERE table_schema=$1 AND table_name='equity' AND column_name='contrib'", [m])).rowCount > 0;
  const eqRows = (await pool.query(
    `SELECT date, total, benchmark${hasContrib ? ", contrib" : ""} FROM "${m}".equity ORDER BY date`)).rows;
  const contrib = mt.contrib ?? init;
  const holdRows = (await pool.query(`SELECT book, symbol, qty FROM "${m}".holdings`)).rows;
  const strat = holdRows.filter((r) => r.book === "strategy");
  const bench = holdRows.filter((r) => r.book === "benchmark");
  const trades = (await pool.query(`SELECT date, symbol, side, qty, price, fee FROM "${m}".trades ORDER BY id`)).rows;

  const symbols = [...new Set(holdRows.map((r) => r.symbol))];
  const live = await quotes.getQuotes([...symbols, M.index]);
  const last = mt.last_prices || {};
  const prev = mt.prev_prices || {};
  const priceOf = (s) => (live[s]?.price ?? last[s] ?? null);
  const prevOf = (s) => (live[s]?.prevClose ?? prev[s] ?? null);

  // price history for sparklines (last 30 closes)
  const hist = {};
  if (await tableExists(m, "prices")) {
    const rows = (await pool.query(
      `SELECT symbol, date, close FROM (
         SELECT symbol, date, close, ROW_NUMBER() OVER (PARTITION BY symbol ORDER BY date DESC) rn
         FROM "${m}".prices WHERE symbol = ANY($1)) x WHERE rn <= 30 ORDER BY symbol, date`, [strat.map((r) => r.symbol)])).rows;
    rows.forEach((r) => (hist[r.symbol] ||= []).push(r.close));
  }

  const avg = averageCosts(trades);
  let invested = 0, prevInvested = 0;
  const holdings = strat.map((r) => {
    const price = priceOf(r.symbol);
    const pc = prevOf(r.symbol);
    const value = price == null ? null : r.qty * price;
    const dayPct = live[r.symbol]?.changePct ?? (price != null && pc ? price / pc - 1 : null);
    const cost = avg[r.symbol] != null ? avg[r.symbol] * r.qty : null;
    invested += value || 0;
    prevInvested += pc != null ? r.qty * pc : (value || 0);
    const series = [...(hist[r.symbol] || [])];
    if (live[r.symbol]?.price != null) series.push(live[r.symbol].price);
    return {
      symbol: r.symbol, label: r.symbol.replace(".BK", ""), name: live[r.symbol]?.name || null,
      avatar: avatarColor(r.symbol), qty: r.qty, price, avgCost: avg[r.symbol] ?? null, value,
      dayPct, dayChange: live[r.symbol]?.change ?? (price != null && pc != null ? price - pc : null),
      pnl: value != null && cost != null ? value - cost : null,
      pnlPct: price != null && avg[r.symbol] ? price / avg[r.symbol] - 1 : null,
      spark: sparkline(series), live: Boolean(live[r.symbol]),
    };
  });
  const total = mt.cash + invested;
  const dayCap = m === "us" ? 0.03 : 0.04;
  holdings.forEach((h) => {
    h.weight = h.value == null ? null : h.value / total;
    h.dayColor = heatColor(h.dayPct, dayCap);
    h.pnlColor = heatColor(h.pnlPct, 0.15);
    h.dayDark = Math.abs(h.dayPct || 0) / dayCap > 0.55;
    h.pnlDark = Math.abs(h.pnlPct || 0) / 0.15 > 0.55;
  });
  holdings.sort((a, b) => (b.value || 0) - (a.value || 0));
  const benchTotal = (mt.bench_cash ?? 0) + bench.reduce((a, r) => a + r.qty * (priceOf(r.symbol) ?? 0), 0);

  // time series: stored daily equity + today's live point, with the market index aligned by date
  const series = eqRows.map((r) => ({ d: r.date, s: r.total, b: r.benchmark, c: r.contrib ?? init }));
  const liveCount = holdings.filter((h) => h.live).length;
  const today = new Date().toLocaleDateString("sv-SE", { timeZone: M.tz });
  if (liveCount && (!series.length || series[series.length - 1].d < today)) series.push({ d: today, s: total, b: benchTotal, c: contrib, live: true });
  const from = series.length ? addDays(series[0].d, -7) : today;
  const idxRows = await quotes.getHistory(M.index, from);
  const idxVals = alignIndex(series.map((p) => p.d), idxRows);
  if (live[M.index]?.price != null && series.length && series[series.length - 1].live) idxVals[idxVals.length - 1] = live[M.index].price;
  series.forEach((p, i) => (p.i = idxVals[i]));
  const tw = timeWeighted(series);
  series.forEach((p, i) => { p.s = tw[i].s; p.b = tw[i].b; delete p.c; });
  const twLast = tw.length ? tw[tw.length - 1] : { s: total / contrib, b: benchTotal / contrib };

  const quoteTimes = Object.values(live).map((q) => q.time).filter(Boolean);
  const dayAbs = invested - prevInvested;
  const owed = (await pool.query(
    `SELECT COALESCE(SUM(purification_amount),0) AS v FROM "${m}".dividends WHERE book='strategy' AND donated=0`)).rows[0].v;

  const base = {
    ...M, meta: mt, init, total, benchTotal, contrib, profit: total - contrib,
    ret: twLast.s - 1, benchRet: twLast.b - 1,
    dayAbs, dayPct: prevInvested ? dayAbs / (mt.cash + prevInvested) : null, cash: mt.cash, invested,
    holdings, series, hasIndex: idxVals.some((x) => x != null), hasSpark: holdings.some((h) => h.spark),
    indexQuote: live[M.index] || null,
    maxdd: maxDrawdown(tw.map((x) => x.s)), benchMaxdd: maxDrawdown(tw.map((x) => x.b)),
    asof: eqRows.length ? eqRows[eqRows.length - 1].date : null,
    live: liveCount > 0, liveCount, quoteTime: quoteTimes.length ? new Date(Math.max(...quoteTimes)) : null,
    purification: Number(owed),
  };
  if (M.compareWith) {
    const other = await portfolio(M.compareWith);
    if (other) {
      const byDate = new Map(other.series.map((p) => [p.d, p.s]));
      let last = null;
      const aligned = series.map((p) => (byDate.has(p.d) ? (last = byDate.get(p.d)) : last));
      const base0 = aligned.find((x) => x != null);
      series.forEach((p, i) => (p.b = aligned[i] == null || !base0 ? null : aligned[i] / base0));
      const lastB = [...series].reverse().find((p) => p.b != null);
      base.benchRet = lastB ? lastB.b - 1 : other.ret;
      base.benchMaxdd = maxDrawdown(series.map((p) => p.b).filter((x) => x != null));
    } else {
      series.forEach((p) => (p.b = null));
      base.benchRet = null;
    }
  }
  base.lead = base.benchRet == null ? null : base.ret - base.benchRet;
  const movers = holdings.filter((h) => h.dayPct != null).sort((a, b) => b.dayPct - a.dayPct);
  base.gainers = movers.filter((h) => h.dayPct > 0).slice(0, 3);
  base.losers = movers.filter((h) => h.dayPct < 0).reverse().slice(0, 3);
  if (!withDetail) return base;

  const rejected = (await pool.query(
    `SELECT date, symbol, side, qty, reasons FROM "${m}".rejected ORDER BY id DESC LIMIT 20`)).rows;
  const dividends = (await pool.query(
    `SELECT date, symbol, qty, dps, net_amount, purification_rate, purification_amount, donated
     FROM "${m}".dividends WHERE book='strategy' ORDER BY date DESC LIMIT 50`)).rows;
  const lastScreen = (await pool.query(`SELECT MAX(date) AS d FROM "${m}".screenings`)).rows[0].d;
  const screening = { date: lastScreen, counts: {}, rows: [] };
  if (lastScreen) {
    screening.rows = (await pool.query(
      `SELECT symbol, status, debt_ratio, cash_ratio, impermissible_ratio, reasons
       FROM "${m}".screenings WHERE date=$1 ORDER BY status, symbol`, [lastScreen])).rows;
    screening.rows.forEach((r) => (screening.counts[r.status] = (screening.counts[r.status] || 0) + 1));
  }
  const deposits = (await tableExists(m, "deposits"))
    ? (await pool.query(`SELECT month, date, amount FROM "${m}".deposits ORDER BY month DESC LIMIT 12`)).rows : [];
  const rebalances = (await pool.query(
    `SELECT month, date, targets FROM "${m}".rebalances ORDER BY month DESC LIMIT 6`)).rows
    .map((r) => ({ ...r, targets: Object.keys(JSON.parse(r.targets || "{}")).length }));
  return { ...base, trades: trades.slice(-100).reverse(), rejected, dividends, screening, rebalances, deposits };
}

async function marketWatch() {
  const q = await quotes.getQuotes(WATCH.map((w) => w.symbol));
  const from = addDays(new Date().toISOString().slice(0, 10), -35);
  const out = [];
  for (const w of WATCH) {
    const rows = await quotes.getHistory(w.symbol, from);
    const vals = rows.map((r) => r.c);
    if (q[w.symbol]?.price != null) vals.push(q[w.symbol].price);
    if (!vals.length && !q[w.symbol]) continue;
    out.push({ ...w, quote: q[w.symbol] || null, spark: sparkline(vals, 220, 56), last: vals[vals.length - 1] ?? null });
  }
  return out;
}

// ---------------------------------------------------------------- formatting helpers for views
const fmt = {
  money: (v, d = 2) => (v == null ? "–" : Number(v).toLocaleString("en-US", { minimumFractionDigits: d, maximumFractionDigits: d })),
  signed: (v, d = 2) => (v == null ? "–" : `${v > 0 ? "+" : v < 0 ? "−" : ""}${Math.abs(Number(v)).toLocaleString("en-US", { minimumFractionDigits: d, maximumFractionDigits: d })}`),
  pct: (v, d = 2) => {
    if (v == null) return "–";
    const x = Math.abs(v * 100) < 0.5 * 10 ** -d ? 0 : v * 100;
    return `${x > 0 ? "+" : x < 0 ? "−" : ""}${Math.abs(x).toFixed(d)}%`;
  },
  pctAbs: (v, d = 2) => (v == null ? "–" : `${Math.abs(v * 100).toFixed(d)}%`),
  ratio: (v) => (v == null ? "–" : `${(v * 100).toFixed(1)}%`),
  cls: (v) => (v == null ? "" : v > 0.00005 ? "up" : v < -0.00005 ? "down" : ""),
  time: (d) => (d ? d.toLocaleTimeString("th-TH", { timeZone: "Asia/Bangkok", hour: "2-digit", minute: "2-digit" }) : ""),
  thDate: (s) => (s ? new Date(s + "T00:00:00Z").toLocaleDateString("th-TH", { day: "numeric", month: "short", year: "numeric", timeZone: "UTC" }) : "–"),
};

// ---------------------------------------------------------------- routes
app.get("/", async (req, res, next) => {
  try {
    const items = [];
    for (const m of Object.keys(MARKETS)) items.push((await portfolio(m)) || { ...MARKETS[m], empty: true });
    res.render("index", { items, watch: await marketWatch(), fmt, active: "home" });
  } catch (e) { next(e); }
});

app.get("/m/:market", async (req, res, next) => {
  const m = req.params.market;
  if (!MARKETS[m]) return res.status(404).send("Unknown market");
  try {
    const d = await portfolio(m, { withDetail: true });
    if (!d) return res.render("empty", { market: MARKETS[m], fmt, active: m });
    res.render("market", { d, fmt, active: m });
  } catch (e) { next(e); }
});

// ---------------------------------------------------------------- my real portfolio (schema "mine", written by my_portfolio.py)
function monthsToGoal(value, goal, monthly, yearly, cap = 600) {
  const m = Math.pow(1 + yearly, 1 / 12) - 1;
  let v = value, n = 0;
  while (v < goal) { if (n >= cap) return null; v = v * (1 + m) + monthly; n++; }
  return n;
}
function monthKey(iso) { return iso.slice(0, 7); }
function addMonthKey(key, n) {
  const [y, m] = key.split("-").map(Number);
  const d = new Date(Date.UTC(y, m - 1 + n, 1));
  return d.toISOString().slice(0, 7);
}
const TH_MONTH = ["ม.ค.", "ก.พ.", "มี.ค.", "เม.ย.", "พ.ค.", "มิ.ย.", "ก.ค.", "ส.ค.", "ก.ย.", "ต.ค.", "พ.ย.", "ธ.ค."];
function thMonth(key) { const [y, m] = key.split("-").map(Number); return `${TH_MONTH[m - 1]} ${String(y + 543).slice(2)}`; }

async function minePortfolio() {
  if (!(await tableExists("mine", "my_snapshots"))) return null;
  const snaps = (await pool.query(`SELECT date, total_usd, total_thb, fx, cost_usd, goal_thb FROM mine.my_snapshots ORDER BY date`)).rows;
  if (!snaps.length) return null;
  const last = snaps[snaps.length - 1];
  const pos = (await pool.query(`SELECT * FROM mine.my_positions WHERE date=$1 ORDER BY value_usd DESC`, [last.date])).rows;
  const adv = JSON.parse((await pool.query(`SELECT payload FROM mine.my_advice WHERE date=$1`, [last.date])).rows[0]?.payload || "{}");

  const live = await quotes.getQuotes([...pos.map((p) => p.symbol), "THB=X"]);
  const fx = live["THB=X"]?.price ?? last.fx;
  let total = 0, prevTotal = 0, liveCount = 0;
  const holdings = pos.map((p) => {
    const q = live[p.symbol];
    if (q?.price != null) liveCount++;
    const price = q?.price ?? p.price;
    const value = p.qty * price;
    const dayPct = q?.changePct ?? null;
    total += value;
    prevTotal += dayPct == null ? value : value / (1 + dayPct);
    return { ...p, price, value, dayPct, pnl: p.cost_usd ? value - p.cost_usd : null,
             pnlPct: p.cost_usd ? value / p.cost_usd - 1 : null, avatar: avatarColor(p.symbol) };
  });
  holdings.forEach((h) => (h.weight = total ? h.value / total : 0));
  const cost = holdings.reduce((a, h) => a + (h.cost_usd || 0), 0);
  const totalThb = total * fx;
  const goal = Number(last.goal_thb);
  const dca = Number(adv.dca_thb || 0);
  const eta = { flat: monthsToGoal(totalThb, goal, dca, 0), avg: monthsToGoal(totalThb, goal, dca, 0.08) };

  // chart: month-end actual values + projections from this month
  const nowKey = monthKey(new Date().toISOString());
  const actual = new Map();
  snaps.forEach((s) => actual.set(monthKey(s.date), Number(s.total_thb)));
  actual.set(nowKey, totalThb);
  const firstKey = [...actual.keys()].sort()[0];
  const horizon = Math.min(Math.max((eta.flat ?? 24) + 2, 6), 36);
  const labels = [], a = [], flat = [], avg = [];
  const mRate = Math.pow(1.08, 1 / 12) - 1;
  let vf = totalThb, va = totalThb;
  for (let k = firstKey, i = 0; k <= addMonthKey(nowKey, horizon); k = addMonthKey(k, 1), i++) {
    labels.push(thMonth(k));
    a.push(actual.has(k) ? actual.get(k) : null);
    if (k < nowKey) { flat.push(null); avg.push(null); continue; }
    if (k > nowKey) { vf += dca; va = va * (1 + mRate) + dca; }
    flat.push(vf); avg.push(va);
  }
  const etaLabel = (n) => (n == null ? "เกิน 50 ปี" : n === 0 ? "ถึงเป้าแล้ว" : thMonth(addMonthKey(nowKey, n)));

  return {
    name: adv.name || "พอร์ตของฉัน", asof: last.date, fx, total, totalThb, cost, profit: total - cost,
    profitPct: cost ? total / cost - 1 : null, dayAbs: total - prevTotal, dayPct: prevTotal ? total / prevTotal - 1 : null,
    goal, dca, dcaTarget: adv.dca_target, progress: goal ? Math.min(totalThb / goal, 1) : 0, remaining: Math.max(goal - totalThb, 0),
    eta, etaText: { flat: etaLabel(eta.flat), avg: etaLabel(eta.avg) }, advice: adv.advice || [],
    holdings, estimated: holdings.some((h) => h.qty_estimated), live: liveCount > 0,
    quoteTime: liveCount ? new Date(Math.max(...Object.values(live).map((q) => +q.time || 0))) : null,
    chart: { labels, actual: a, flat, avg, goal },
  };
}

app.get("/me", async (req, res, next) => {
  try {
    const d = await minePortfolio();
    if (!d) return res.render("empty", { market: { key: "me", short: "จริง", name: "พอร์ตของฉัน" }, fmt, active: "me" });
    res.render("me", { d, fmt, active: "me" });
  } catch (e) { next(e); }
});

app.use((err, req, res, next) => {
  console.error(err);
  res.status(500).send("Error: " + err.message);
});

if (require.main === module) {
  const port = process.env.PORT || 3000;
  app.listen(port, () => console.log(`Dashboard on http://localhost:${port}`));
}
module.exports = { app, averageCosts, heatColor, sparkline, alignIndex, timeWeighted, monthsToGoal };
