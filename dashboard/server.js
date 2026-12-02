// Halal Trader dashboard — reads the paper-trading portfolios from Postgres (schemas "th" and "us").
// Env: DATABASE_URL (required), DASHBOARD_USER + DASHBOARD_PASSWORD (basic auth), PORT
const express = require("express");
const path = require("path");
const crypto = require("crypto");
const { Pool } = require("pg");

const MARKETS = {
  th: { name: "หุ้นไทย", flag: "🇹🇭", currency: "THB", strategy: "Momentum top 5 (12 เดือน) + buffer", qtyDigits: 0 },
  us: { name: "หุ้นสหรัฐฯ", flag: "🇺🇸", currency: "USD", strategy: "Equal weight ทุกตัว + band 0.3%", qtyDigits: 2 },
};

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
  if (!USER || !PASS) return next(); // local dev without auth
  const [type, token] = (req.headers.authorization || "").split(" ");
  if (type === "Basic" && token) {
    const [u, ...rest] = Buffer.from(token, "base64").toString().split(":");
    if (safeEqual(u, USER) && safeEqual(rest.join(":"), PASS)) return next();
  }
  res.set("WWW-Authenticate", 'Basic realm="Halal Trader"').status(401).send("Authentication required");
});

// ---------------------------------------------------------------- data access
async function schemaExists(m) {
  const r = await pool.query(
    "SELECT 1 FROM information_schema.tables WHERE table_schema=$1 AND table_name='meta'", [m]);
  return r.rowCount > 0;
}

async function meta(m) {
  const r = await pool.query(`SELECT key, value FROM "${m}".meta`);
  return Object.fromEntries(r.rows.map((x) => [x.key, JSON.parse(x.value)]));
}

async function equity(m) {
  const r = await pool.query(`SELECT date, cash, total, benchmark FROM "${m}".equity ORDER BY date`);
  return r.rows;
}

function maxDrawdown(values) {
  let peak = -Infinity, dd = 0;
  for (const v of values) {
    peak = Math.max(peak, v);
    dd = Math.min(dd, v / peak - 1);
  }
  return dd;
}

async function summary(m) {
  if (!(await schemaExists(m))) return null;
  const mt = await meta(m);
  if (mt.cash === undefined) return null;
  const eq = await equity(m);
  const last = eq[eq.length - 1];
  const init = mt.initial_cash;
  const owed = await pool.query(
    `SELECT COALESCE(SUM(purification_amount),0) AS v FROM "${m}".dividends WHERE book='strategy' AND donated=0`);
  const counts = await pool.query(
    `SELECT (SELECT COUNT(*) FROM "${m}".trades) AS trades, (SELECT COUNT(*) FROM "${m}".rejected) AS rejected,
            (SELECT COUNT(*) FROM "${m}".holdings WHERE book='strategy') AS holdings`);
  return {
    key: m, ...MARKETS[m], meta: mt, init,
    asof: last ? last.date : null,
    total: last ? last.total : init,
    benchmark: last ? last.benchmark : init,
    ret: last ? last.total / init - 1 : 0,
    benchRet: last ? last.benchmark / init - 1 : 0,
    maxdd: maxDrawdown(eq.map((r) => r.total)),
    benchMaxdd: maxDrawdown(eq.map((r) => r.benchmark)),
    days: eq.length,
    purification: Number(owed.rows[0].v),
    ...Object.fromEntries(Object.entries(counts.rows[0]).map(([k, v]) => [k, Number(v)])),
    chart: eq.map((r) => ({ d: r.date, s: r.total / init - 1, b: r.benchmark / init - 1 })),
    lastRun: mt.last_run || null,
  };
}

async function detail(m) {
  const s = await summary(m);
  if (!s) return null;
  const prices = s.meta.last_prices || {};
  const h = await pool.query(`SELECT symbol, qty FROM "${m}".holdings WHERE book='strategy' ORDER BY symbol`);
  const holdings = h.rows.map((r) => {
    const price = prices[r.symbol] ?? null;
    return { symbol: r.symbol, qty: r.qty, price, value: price == null ? null : r.qty * price };
  });
  const invested = holdings.reduce((a, x) => a + (x.value || 0), 0);
  holdings.forEach((x) => (x.weight = x.value == null ? null : x.value / s.total));
  holdings.sort((a, b) => (b.value || 0) - (a.value || 0));

  const trades = (await pool.query(
    `SELECT date, symbol, side, qty, price, fee FROM "${m}".trades ORDER BY id DESC LIMIT 100`)).rows;
  const rejected = (await pool.query(
    `SELECT date, symbol, side, qty, reasons FROM "${m}".rejected ORDER BY id DESC LIMIT 20`)).rows;
  const dividends = (await pool.query(
    `SELECT date, symbol, qty, dps, net_amount, purification_rate, purification_amount, donated
     FROM "${m}".dividends WHERE book='strategy' ORDER BY date DESC LIMIT 50`)).rows;
  const lastScreen = (await pool.query(`SELECT MAX(date) AS d FROM "${m}".screenings`)).rows[0].d;
  let screening = { date: lastScreen, counts: {}, rows: [] };
  if (lastScreen) {
    const rows = (await pool.query(
      `SELECT symbol, status, debt_ratio, cash_ratio, impermissible_ratio, reasons
       FROM "${m}".screenings WHERE date=$1 ORDER BY status, symbol`, [lastScreen])).rows;
    screening.rows = rows;
    rows.forEach((r) => (screening.counts[r.status] = (screening.counts[r.status] || 0) + 1));
  }
  const reb = (await pool.query(
    `SELECT month, date, targets FROM "${m}".rebalances ORDER BY month DESC LIMIT 12`)).rows
    .map((r) => ({ ...r, targets: Object.keys(JSON.parse(r.targets || "{}")).length }));
  return { ...s, holdings, cash: s.meta.cash, invested, trades, rejected, dividends, screening, rebalances: reb };
}

// ---------------------------------------------------------------- formatting helpers for views
const fmt = {
  money: (v, d = 2) => (v == null ? "–" : Number(v).toLocaleString("en-US", { minimumFractionDigits: d, maximumFractionDigits: d })),
  pct: (v, d = 2) => {
    if (v == null) return "–";
    const x = Math.abs(v * 100) < 0.5 * 10 ** -d ? 0 : v * 100;   // no "+0.00%" / "-0.00%"
    return `${x > 0 ? "+" : ""}${x.toFixed(d)}%`;
  },
  ratio: (v) => (v == null ? "–" : `${(v * 100).toFixed(1)}%`),
  cls: (v) => (v > 0.00005 ? "pos" : v < -0.00005 ? "neg" : ""),
};

// ---------------------------------------------------------------- routes
app.get("/", async (req, res, next) => {
  try {
    const items = [];
    for (const m of Object.keys(MARKETS)) items.push((await summary(m)) || { key: m, ...MARKETS[m], empty: true });
    res.render("index", { items, fmt });
  } catch (e) { next(e); }
});

app.get("/m/:market", async (req, res, next) => {
  const m = req.params.market;
  if (!MARKETS[m]) return res.status(404).send("Unknown market");
  try {
    const d = await detail(m);
    if (!d) return res.render("empty", { market: { key: m, ...MARKETS[m] } });
    res.render("market", { d, fmt });
  } catch (e) { next(e); }
});

app.use((err, req, res, next) => {
  console.error(err);
  res.status(500).send("Error: " + err.message);
});

const port = process.env.PORT || 3000;
app.listen(port, () => console.log(`Dashboard on http://localhost:${port}`));
