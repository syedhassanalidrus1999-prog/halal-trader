// /notify: connect Telegram, choose which alerts to receive, send a test. The alerts themselves are sent by
// notifier.py during the morning cron run. The bot token stays in env TELEGRAM_BOT_TOKEN and is never shown.

const { num, fail, poster, flashFrom } = require("./forms");

const EVENTS = [
  ["shariah", "หุ้นหลุดเกณฑ์ชะรีอะฮ์", "แจ้งทันทีเมื่อหุ้นที่ถือไม่ผ่านเกณฑ์ AAOIFI หรือต้องตรวจเพิ่ม"],
  ["cron", "ระบบรันไม่สำเร็จ", "ถ้าการรันตอนเช้าล้มเหลว จะได้รู้ว่าข้อมูลไม่อัปเดต"],
  ["dca", "เตือน DCA สิ้นเดือน", "4 วันสุดท้ายของเดือน และเตือนซ้ำวันที่ 10 ถ้ายังไม่ได้บันทึกว่าซื้อ"],
  ["milestone", "ถึงหลักไมล์ของเป้า", "10%, 25%, 50%, 75% และถึงเป้า"],
  ["gold", "ราคาทองผ่านระดับที่ตั้ง", "รวมจุดเท่าทุนของคุณให้อัตโนมัติ"],
  ["zakat", "ใกล้ครบรอบซะกาตทอง", "เตือนล่วงหน้า 7 วัน (ต้องใส่วันเริ่มนับด้านล่าง)"],
  ["weekly", "สรุปรายสัปดาห์", "เช้าวันเสาร์: หุ้น ทอง ความคืบหน้า และสิ่งที่ต้องทำ"],
  ["picker", "ระบบเลือกหุ้นชนะ ETF", "แจ้งเมื่อแผน \"หุ้นที่ระบบเลือกให้\" เปิดใช้ได้"],
];

function register(app, { pool, fmt, tableExists, meta, fetchImpl }) {
  const token = () => process.env.TELEGRAM_BOT_TOKEN || "";
  const http = (...a) => (fetchImpl || globalThis.fetch)(...a);

  async function tg(method, body) {
    if (!token()) throw fail("ยังไม่ได้ตั้งค่า TELEGRAM_BOT_TOKEN ใน Railway Variables ของ dashboard");
    let r;
    try {
      r = await http(`https://api.telegram.org/bot${token()}/${method}`, {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body || {}),
        signal: AbortSignal.timeout(10000),
      });
    } catch (e) { throw fail("ติดต่อ Telegram ไม่ได้ ลองใหม่อีกครั้ง"); }
    const j = await r.json().catch(() => ({}));
    if (!j.ok) throw fail(`Telegram ตอบกลับว่า: ${j.description || r.status}`);
    return j.result;
  }

  async function ensure() {
    await pool.query(`CREATE SCHEMA IF NOT EXISTS mine`);
    await pool.query(`CREATE TABLE IF NOT EXISTS mine.meta (key TEXT PRIMARY KEY, value TEXT)`);
    await pool.query(`CREATE TABLE IF NOT EXISTS mine.my_notifications (key TEXT PRIMARY KEY, sent_at TEXT)`);
  }
  async function getNotify() {
    const m = (await tableExists("mine", "meta")) ? await meta("mine") : {};
    const n = m.notify || {};
    const enabled = Object.fromEntries(EVENTS.map(([k]) => [k, n.enabled?.[k] ?? true]));
    return { enabled, gold_levels: n.gold_levels || [65000, 70000, 75000], zakat_start: n.zakat_start || null,
             chat_id: n.chat_id || process.env.TELEGRAM_CHAT_ID || null, chat_name: n.chat_name || null };
  }
  async function saveNotify(n) {
    await ensure();
    await pool.query(`INSERT INTO mine.meta (key, value) VALUES ('notify', $1) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value`,
      [JSON.stringify(n)]);
  }

  const post = poster(app, "/notify");

  post("/notify/connect", async (req, res, back) => {
    const ups = await tg("getUpdates", { limit: 50 });
    const chats = ups.map((u) => (u.message || u.my_chat_member || {}).chat).filter((c) => c && c.type === "private");
    const chat = chats[chats.length - 1];
    if (!chat) throw fail("ยังไม่เจอข้อความ ลองเปิดบอทใน Telegram แล้วกด Start หรือพิมพ์อะไรก็ได้ 1 ข้อความ แล้วกดเชื่อมต่ออีกครั้ง");
    const n = await getNotify();
    n.chat_id = String(chat.id);
    n.chat_name = [chat.first_name, chat.last_name].filter(Boolean).join(" ") || chat.username || null;
    await saveNotify(n);
    await tg("sendMessage", { chat_id: n.chat_id, text: "✅ เชื่อมต่อ Halal Trader สำเร็จ ต่อจากนี้จะได้รับแจ้งเตือนที่นี่" });
    back(res, `เชื่อมต่อกับ ${n.chat_name || "Telegram"} แล้ว`);
  });

  post("/notify/test", async (req, res, back) => {
    const n = await getNotify();
    if (!n.chat_id) throw fail("ยังไม่ได้เชื่อมต่อ กด \"เชื่อมต่อ\" ก่อน");
    await tg("sendMessage", { chat_id: n.chat_id, parse_mode: "HTML",
      text: "🔔 <b>ทดสอบแจ้งเตือน</b>\nถ้าเห็นข้อความนี้ ระบบส่งแจ้งเตือนได้แล้ว" });
    back(res, "ส่งข้อความทดสอบแล้ว ดูใน Telegram");
  });

  post("/notify/settings", async (req, res, back) => {
    const n = await getNotify();
    n.enabled = Object.fromEntries(EVENTS.map(([k]) => [k, req.body[`on_${k}`] === "1"]));
    const levels = String(req.body.gold_levels || "").replace(/(\d),(?=\d{3}\b)/g, "$1").split(/[\s,;]+/).filter(Boolean).map((x) => num(x, { min: 1000 }));
    if (levels.some((x) => x == null)) throw fail("ระดับราคาทองต้องเป็นตัวเลข เช่น 65000, 70000");
    n.gold_levels = [...new Set(levels)].sort((a, b) => a - b).slice(0, 10);
    const z = String(req.body.zakat_start || "");
    n.zakat_start = /^\d{4}-\d{2}-\d{2}$/.test(z) ? z : null;
    await saveNotify(n);
    back(res, "บันทึกการตั้งค่าแจ้งเตือนแล้ว");
  });

  post("/notify/disconnect", async (req, res, back) => {
    const n = await getNotify();
    n.chat_id = null; n.chat_name = null;
    await saveNotify(n);
    back(res, "ยกเลิกการเชื่อมต่อแล้ว");
  });

  app.get("/notify", async (req, res, next) => {
    try {
      const n = await getNotify();
      const recent = (await tableExists("mine", "my_notifications"))
        ? (await pool.query(`SELECT key, sent_at FROM mine.my_notifications WHERE sent_at <> 'baseline' ORDER BY sent_at DESC LIMIT 15`)).rows : [];
      res.render("notify", { n, events: EVENTS, recent, hasToken: !!token(), fmt, active: "notify", flash: flashFrom(req.query) });
    } catch (e) { next(e); }
  });
}

module.exports = { register, EVENTS };
