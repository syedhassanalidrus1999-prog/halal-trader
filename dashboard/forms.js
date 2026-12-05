// Small helpers shared by the pages that accept form posts (/me, /gold).
const express = require("express");

const urlencoded = express.urlencoded({ extended: false, limit: "10kb" });

/** Reject posts whose Origin/Referer is another site (basic CSRF guard on top of basic auth). */
function sameOrigin(req) {
  const src = req.get("origin") || req.get("referer");
  if (!src) return true;
  try { return new URL(src).host === req.get("host"); } catch { return false; }
}

/** Parse a user-typed number ("1,234.5"). Returns null when invalid. */
function num(v, { min = 0, allowZero = false } = {}) {
  const x = Number(String(v ?? "").replace(/,/g, "").trim());
  if (!Number.isFinite(x) || x < min || (!allowZero && x === 0)) return null;
  return x;
}

/** An error whose message is shown to the user as a red banner. */
const fail = (m) => Object.assign(new Error(m), { userMessage: m });

/** Register POST routes that redirect back to `page` with ?ok= / ?err= messages.
 *  `page` is a path, or a function (req) -> path that may already carry a query string. */
function poster(app, page) {
  function post(path, handler) {
    app.post(path, urlencoded, async (req, res, next) => {
      if (!sameOrigin(req)) return res.status(403).send("Forbidden");
      const target = typeof page === "function" ? page(req) : page;
      const sep = target.includes("?") ? "&" : "?";
      const back = (r, msg, ok = true) => r.redirect(303, `${target}${sep}${ok ? "ok" : "err"}=${encodeURIComponent(msg)}`);
      try { await handler(req, res, back); } catch (e) { if (e.userMessage) back(res, e.userMessage, false); else next(e); }
    });
  }
  return post;
}

function flashFrom(query) {
  if (query.ok) return { ok: true, text: String(query.ok) };
  if (query.err) return { ok: false, text: String(query.err) };
  return null;
}

module.exports = { sameOrigin, num, fail, poster, flashFrom };
