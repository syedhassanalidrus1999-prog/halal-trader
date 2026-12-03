// Market data from Yahoo Finance for the dashboard.
//   getQuotes(symbols)        near-real-time quotes (delayed ~15 min), cached 5 minutes
//   getHistory(symbol, from)  daily closes (for market indices), cached 1 hour
// If Yahoo is unreachable the dashboard falls back to prices saved by the cron runs.
// Disable all network calls with LIVE_QUOTES=0.
const QUOTE_MS = 5 * 60 * 1000;
const HISTORY_MS = 60 * 60 * 1000;
const TIMEOUT_MS = 6000;
const cache = new Map();   // symbol -> { at, q }
const hcache = new Map();  // symbol|from -> { at, rows }

let client = null;
function yf() {
  if (!client) {
    const YahooFinance = require("yahoo-finance2").default;
    client = new YahooFinance({ suppressNotices: ["yahooSurvey"] });
  }
  return client;
}
const defaultQuoteFetcher = (symbols) => yf().quote(symbols, {
  fields: ["symbol", "shortName", "longName", "regularMarketPrice", "regularMarketChange", "regularMarketChangePercent",
           "regularMarketPreviousClose", "regularMarketTime", "marketState"],
});
const defaultHistoryFetcher = (symbol, from) => yf().chart(symbol, { period1: from, interval: "1d" })
  .then((r) => (r.quotes || []).filter((q) => q.close != null).map((q) => ({ d: new Date(q.date).toISOString().slice(0, 10), c: q.close })));

function withTimeout(p, ms) {
  return Promise.race([p, new Promise((_, rej) => setTimeout(() => rej(new Error("timeout")), ms))]);
}
const off = () => process.env.LIVE_QUOTES === "0";

// -> { SYMBOL: { price, change, changePct, prevClose, time, name, state } }
async function getQuotes(symbols, fetcher) {
  if (off() || !symbols.length) return {};
  const now = Date.now();
  const out = {};
  const missing = [];
  for (const s of symbols) {
    const c = cache.get(s);
    if (c && now - c.at < QUOTE_MS) out[s] = c.q;
    else missing.push(s);
  }
  if (missing.length) {
    try {
      const fetch = fetcher || defaultQuoteFetcher;
      for (let i = 0; i < missing.length; i += 100) {
        const res = await withTimeout(fetch(missing.slice(i, i + 100)), TIMEOUT_MS);
        for (const r of [].concat(res || [])) {
          if (!r || r.regularMarketPrice == null) continue;
          const q = {
            price: r.regularMarketPrice,
            change: r.regularMarketChange ?? null,
            changePct: r.regularMarketChangePercent == null ? null : r.regularMarketChangePercent / 100,
            prevClose: r.regularMarketPreviousClose ?? null,
            time: r.regularMarketTime ? new Date(r.regularMarketTime) : null,
            name: r.shortName || r.longName || null,
            state: r.marketState || null,
          };
          cache.set(r.symbol, { at: now, q });
          out[r.symbol] = q;
        }
      }
    } catch (e) {
      console.warn("Live quotes unavailable, using last cron prices:", e.message);
    }
  }
  return out;
}

// -> [{ d: "YYYY-MM-DD", c: close }] or [] when unavailable
async function getHistory(symbol, from, fetcher) {
  if (off()) return [];
  const key = `${symbol}|${from}`;
  const c = hcache.get(key);
  if (c && Date.now() - c.at < HISTORY_MS) return c.rows;
  try {
    const rows = await withTimeout((fetcher || defaultHistoryFetcher)(symbol, from), TIMEOUT_MS);
    hcache.set(key, { at: Date.now(), rows });
    return rows;
  } catch (e) {
    console.warn(`History for ${symbol} unavailable:`, e.message);
    return [];
  }
}

module.exports = { getQuotes, getHistory, _cache: cache, _hcache: hcache };
