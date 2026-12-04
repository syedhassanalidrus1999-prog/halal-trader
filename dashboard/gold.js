// "My gold" page (Postgres schema "mine"): lots bought through a gold-savings app, break-even, scenarios,
// share of total assets and zakat. Read-only towards any broker or gold shop.
//
// Price: Thai 96.5% gold-bar buy-back price per baht-weight, estimated from world gold (GC=F, USD/oz) x THB=X,
// then calibrated with the last price the user typed from their app (gold_calib.factor).

const { num, fail, poster, flashFrom } = require("./forms");

const BAHT_GRAM = 15.244;      // 1 baht-weight of gold bar, grams
const PURITY = 0.965;          // Thai standard
const OZ_GRAM = 31.1035;
const NISAB_GRAM = 85;         // pure gold
const ZAKAT_RATE = 0.025;
const SEED = require("./gold_seed.json");

// ---------------------------------------------------------------- pure helpers (unit-tested)
/** Thai buy-back price per baht-weight from world spot (USD/oz) and USD/THB, before calibration. */
function rawThaiPrice(spotUsdOz, usdThb) {
  return spotUsdOz * usdThb * BAHT_GRAM * PURITY / OZ_GRAM;
}

function summarize(lots, price) {
  const rows = lots.map((l) => {
    const value = l.weight_baht * price;
    return { ...l, avg: l.cost_thb / l.weight_baht, value, pnl: value - l.cost_thb, pnlPct: value / l.cost_thb - 1 };
  });
  const weight = rows.reduce((a, r) => a + r.weight_baht, 0);
  const cost = rows.reduce((a, r) => a + r.cost_thb, 0);
  const value = weight * price;
  const breakeven = weight ? cost / weight : null;
  return {
    rows, weight, grams: weight * BAHT_GRAM, cost, value, pnl: value - cost, pnlPct: cost ? value / cost - 1 : null,
    breakeven, needPct: breakeven && price ? breakeven / price - 1 : null,
  };
}

/** Price levels between now and break-even (steps of 5,000), plus break-even itself. */
function scenarios(sum, price) {
  if (!sum.weight || !sum.breakeven) return [];
  const pts = [price];
  for (let p = Math.ceil(price / 5000) * 5000; p < sum.breakeven - 500 && pts.length < 6; p += 5000) if (p > price + 500) pts.push(p);
  pts.push(sum.breakeven, Math.ceil((sum.breakeven + 2500) / 5000) * 5000);
  return pts.map((p) => ({ price: p, value: sum.weight * p, pnl: sum.weight * p - sum.cost,
    now: p === price, even: p === sum.breakeven, needPct: p / price - 1 }));
}

function zakat(sum) {
  const pureGrams = sum.grams * PURITY;
  const due = pureGrams >= NISAB_GRAM;
  return { pureGrams, due, amount: due ? sum.value * ZAKAT_RATE : 0, nisabGrams: NISAB_GRAM };
}

function allocation(goldThb, stocksThb, otherThb) {
  const known = otherThb != null;
  const total = goldThb + (stocksThb || 0) + (otherThb || 0);
  const pct = total ? goldThb / total : null;
  const level = pct == null ? null : pct <= 0.2 ? "ok" : pct <= 0.5 ? "high" : "very";
  return { gold: goldThb, stocks: stocksThb || 0, other: otherThb || 0, total, pct, level, known };
}

/** Align gold history with FX history (forward-filling FX) into a Thai price series. */
function thaiHistory(goldRows, fxRows, factor) {
  const fx = new Map(fxRows.map((r) => [r.d, r.c]));
  const fxDates = fxRows.map((r) => r.d).sort();
  let j = 0, lastFx = null;
  const out = [];
  for (const r of [...goldRows].sort((a, b) => (a.d < b.d ? -1 : 1))) {
    while (j < fxDates.length && fxDates[j] <= r.d) lastFx = fx.get(fxDates[j++]);
    if (lastFx != null) out.push({ d: r.d, p: rawThaiPrice(r.c, lastFx) * factor });
  }
  return out;
}

// ---------------------------------------------------------------- routes
function register(app, { pool, quotes, fmt, tableExists, meta, mine }) {
  const DDL = [
    `CREATE SCHEMA IF NOT EXISTS mine`,
    `CREATE TABLE IF NOT EXISTS mine.meta (key TEXT PRIMARY KEY, value TEXT)`,
    `CREATE TABLE IF NOT EXISTS mine.gold_lots (id SERIAL PRIMARY KEY, label TEXT, weight_baht DOUBLE PRECISION,
       cost_thb DOUBLE PRECISION, bought_on TEXT, created_at TEXT)`,
  ];
  async function ensure() { for (const sql of DDL) await pool.query(sql); }
  async function setMeta(key, value) {
    await pool.query(`INSERT INTO mine.meta (key, value) VALUES ($1, $2) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value`,
      [key, JSON.stringify(value)]);
  }
  const today = () => new Date(Date.now() + 7 * 3600e3).toISOString().slice(0, 10);

  async function seedOnce() {
    await ensure();
    const m = await meta("mine");
    if (m.gold_seeded) return;
    for (const l of SEED.lots)
      await pool.query(`INSERT INTO mine.gold_lots (label, weight_baht, cost_thb, bought_on, created_at) VALUES ($1,$2,$3,$4,$5)`,
        [l.label, l.weight_baht, l.cost_thb, l.bought_on || null, new Date().toISOString()]);
    if (SEED.calib) await setMeta("gold_calib", { ...SEED.calib, factor: null });
    await setMeta("gold_seeded", true);
  }

  async function livePrice(calib) {
    const live = await quotes.getQuotes(["GC=F", "THB=X"]);
    const spot = live["GC=F"]?.price, fx = live["THB=X"]?.price;
    if (spot == null || fx == null) return { raw: null, live };
    return { raw: rawThaiPrice(spot, fx), live, spot, fx };
  }

  async function goldPage() {
    await seedOnce();
    const m = await meta("mine");
    let calib = m.gold_calib || null;
    const { raw, live, spot, fx } = await livePrice(calib);
    if (calib && calib.factor == null && raw) {            // first time: tie the estimate to the app price
      calib = { ...calib, factor: calib.price / raw };
      await setMeta("gold_calib", calib);
    }
    const factor = calib?.factor ?? 1;
    const price = raw ? raw * factor : calib?.price ?? null;
    const source = raw ? "auto" : calib ? "manual" : "none";

    const lots = (await pool.query(`SELECT id, label, weight_baht, cost_thb, bought_on FROM mine.gold_lots ORDER BY id`)).rows;
    const sum = price ? summarize(lots, price) : null;

    const from = new Date(Date.now() - 400 * 864e5).toISOString().slice(0, 10);
    const [gh, fh] = await Promise.all([quotes.getHistory("GC=F", from), quotes.getHistory("THB=X", from)]);
    const hist = thaiHistory(gh, fh, factor);

    let stocksThb = null;
    try { const p = mine && (await mine.minePortfolio()); stocksThb = p?.totalThb ?? null; } catch (e) { stocksThb = null; }
    const other = m.other_assets_thb == null ? null : Number(m.other_assets_thb);
    const dayPct = live["GC=F"]?.changePct != null && live["THB=X"]?.changePct != null
      ? (1 + live["GC=F"].changePct) * (1 + live["THB=X"].changePct) - 1 : null;

    return {
      price, source, calib, spot, fx, dayPct, lots, sum,
      scen: sum ? scenarios(sum, price) : [], zakat: sum ? zakat(sum) : null,
      alloc: sum ? allocation(sum.value, stocksThb, other) : null,
      hist, quoteTime: live["GC=F"]?.time || null, today: today(), BAHT_GRAM,
    };
  }

  const post = poster(app, "/gold");
  function lotInput(body) {
    const unit = body.unit === "gram" ? "gram" : "baht";
    const w = num(body.weight, { allowZero: true });
    const cost = num(body.cost_thb, { allowZero: true });
    if (w == null || cost == null) throw fail("กรอกน้ำหนักและราคารวมเป็นตัวเลข");
    const label = String(body.label || "").trim().slice(0, 40);
    const bought_on = /^\d{4}-\d{2}-\d{2}$/.test(body.bought_on || "") ? body.bought_on : null;
    return { weight_baht: unit === "gram" ? w / BAHT_GRAM : w, cost_thb: cost, label, bought_on };
  }

  post("/gold/lot", async (req, res, back) => {
    const l = lotInput(req.body);
    if (!l.weight_baht || !l.cost_thb) throw fail("น้ำหนักและราคารวมต้องมากกว่า 0");
    await ensure();
    const n = Number((await pool.query(`SELECT COUNT(*) AS n FROM mine.gold_lots`)).rows[0].n);
    await pool.query(`INSERT INTO mine.gold_lots (label, weight_baht, cost_thb, bought_on, created_at) VALUES ($1,$2,$3,$4,$5)`,
      [l.label || `ไม้ที่ ${n + 1}`, l.weight_baht, l.cost_thb, l.bought_on, new Date().toISOString()]);
    back(res, "เพิ่มไม้ทองแล้ว");
  });

  post("/gold/lot/:id", async (req, res, back) => {
    const id = Number(req.params.id);
    if (!Number.isInteger(id)) throw fail("ไม่พบรายการ");
    const l = lotInput(req.body);
    if (l.weight_baht === 0) {
      await pool.query(`DELETE FROM mine.gold_lots WHERE id=$1`, [id]);
      return back(res, "ลบไม้ทองแล้ว");
    }
    if (!l.cost_thb) throw fail("ราคารวมต้องมากกว่า 0");
    const r = await pool.query(`UPDATE mine.gold_lots SET label=COALESCE(NULLIF($2,''), label), weight_baht=$3, cost_thb=$4,
      bought_on=$5 WHERE id=$1`, [id, l.label, l.weight_baht, l.cost_thb, l.bought_on]);
    if (!r.rowCount) throw fail("ไม่พบรายการ");
    back(res, "แก้ไม้ทองแล้ว");
  });

  post("/gold/price", async (req, res, back) => {
    const price = num(req.body.price, { min: 1000 });
    if (price == null) throw fail("ราคาต่อบาททองไม่ถูกต้อง");
    await ensure();
    const { raw } = await livePrice();
    const m = await meta("mine");
    const factor = raw ? price / raw : m.gold_calib?.factor ?? null;
    if (factor != null && (factor < 0.8 || factor > 1.25)) throw fail("ราคาที่กรอกต่างจากราคาตลาดมากผิดปกติ ตรวจตัวเลขอีกครั้ง");
    await setMeta("gold_calib", { price, at: today(), factor });
    back(res, "อัปเดตราคาจากแอปแล้ว ระบบจะใช้ปรับราคาประมาณให้ตรงกับแอป");
  });

  post("/gold/other", async (req, res, back) => {
    const v = num(req.body.other_thb, { allowZero: true });
    if (v == null) throw fail("กรอกเป็นตัวเลข 0 ขึ้นไป");
    await ensure();
    await setMeta("other_assets_thb", v);
    back(res, "บันทึกทรัพย์สินอื่นแล้ว");
  });

  app.get("/gold", async (req, res, next) => {
    try { res.render("gold", { g: await goldPage(), fmt, active: "gold", flash: flashFrom(req.query) }); } catch (e) { next(e); }
  });
}

module.exports = { register, rawThaiPrice, summarize, scenarios, zakat, allocation, thaiHistory, BAHT_GRAM };
