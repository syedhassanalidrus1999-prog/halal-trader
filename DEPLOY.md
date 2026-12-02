# ย้าย Halal Trader ขึ้น Railway

เมื่อทำครบ ระบบจะรันเองทุกวันโดยไม่ต้องเปิดคอม และดูผลได้จากมือถือผ่าน dashboard

```
GitHub repo (halal-trader)
  ├─ Postgres ............ เก็บข้อมูลทั้ง 2 พอร์ต (schema "th" และ "us")
  ├─ paper-th (cron) ..... python paper_trader.py run               ทุกวันจันทร์–ศุกร์ 19:00 น.
  ├─ paper-us (cron) ..... python paper_trader.py run --market us   ทุกวันอังคาร–เสาร์ 06:30 น.
  └─ dashboard (web) ..... Node/Express/EJS (โฟลเดอร์ dashboard/)
```

## 1. Push ขึ้น GitHub
```powershell
cd C:\halal-trader
git init
git add .
git commit -m "Halal trader: screener, backtests, paper trading, dashboard"
git branch -M main
git remote add origin https://github.com/<บัญชีของคุณ>/halal-trader.git
git push -u origin main
```
`.gitignore` กันไฟล์ `.db`, `.venv`, กราฟ และผล CSV ไว้แล้ว ข้อมูลพอร์ตจะไม่หลุดขึ้น GitHub
แนะนำให้ตั้ง repo เป็น **Private**

## 2. สร้างโปรเจกต์บน Railway
1. **New Project → Deploy PostgreSQL**
2. ในโปรเจกต์เดียวกัน กด **+ New → GitHub Repo → halal-trader** แล้วทำซ้ำอีก 2 ครั้ง จะได้ 3 service จาก repo เดียวกัน
3. ตั้งค่าแต่ละ service ตามตารางด้านล่าง (Settings ของแต่ละ service)

| Service | Root Directory | Start Command | Cron Schedule (UTC) | Variables |
|---|---|---|---|---|
| `paper-th` | `/` | `python paper_trader.py run` | `0 12 * * 1-5` | `DATABASE_URL=${{Postgres.DATABASE_URL}}` |
| `paper-us` | `/` | `python paper_trader.py run --market us` | `30 23 * * 1-5` | `DATABASE_URL=${{Postgres.DATABASE_URL}}` |
| `dashboard` | `/dashboard` | `npm start` | (ไม่ต้องตั้ง) | `DATABASE_URL=${{Postgres.DATABASE_URL}}`, `DASHBOARD_USER`, `DASHBOARD_PASSWORD` |

**เรื่องเวลา:** Railway ใช้เวลา UTC ซึ่งช้ากว่าไทย 7 ชั่วโมง
- `0 12 * * 1-5` = **19:00 น. เวลาไทย จันทร์–ศุกร์** ตั้งเผื่อไว้ เพราะข้อมูลหุ้นไทยจาก Yahoo บางวันมาช้า
- `30 23 * * 1-5` = **06:30 น. เวลาไทย อังคาร–เสาร์** (หลังตลาดสหรัฐฯ ปิด)

**Dashboard:** ไปที่ Settings → Networking → **Generate Domain** แล้วตั้ง `DASHBOARD_USER` / `DASHBOARD_PASSWORD` เสมอ เพราะเป็นข้อมูลพอร์ตส่วนตัว

## 3. ย้ายข้อมูลพอร์ตเดิมจากเครื่องขึ้น Postgres
ใน Railway ให้คลิก service **Postgres → Variables** แล้ว copy ค่า `DATABASE_PUBLIC_URL`
จากนั้นที่เครื่องของคุณ (ใน `C:\halal-trader`):
```powershell
.venv\Scripts\python.exe -m pip install "psycopg[binary]"
$env:DATABASE_URL = "postgresql://...ค่าที่ copy มา..."
.venv\Scripts\python.exe migrate_to_postgres.py --market us
.venv\Scripts\python.exe paper_trader.py init --cash 1000000
Remove-Item Env:DATABASE_URL
```
- **พอร์ตสหรัฐฯ:** ย้ายประวัติเดิม (`paper_us.db`) ขึ้นไปทั้งหมด
- **พอร์ตไทย:** เริ่มใหม่บน Postgres เลย (ตามที่คุยกันไว้ว่าจะเริ่มพอร์ตไทยใหม่) cron คืนนี้จะซื้อรอบแรกให้เอง
- **ถ้าอยากย้ายพอร์ตไทยเดิมด้วย:** ให้ใช้ `migrate_to_postgres.py` (ไม่ใส่ `--market`) แทน `init`

## 4. ตรวจสอบ
- **เปิด URL ของ dashboard** ต้องเห็นทั้ง 2 พอร์ต
- **ทดสอบ cron:** ที่ service `paper-us` กด **Deploy / Run now** แล้วดู log ต้องขึ้น `=== Paper trading [US] ... ===`
- **ปิด Task Scheduler บนเครื่อง** (Halal Paper TH / US) เพื่อไม่ให้รันซ้ำซ้อนกับ Railway

## 5. หลังจากนี้
- **แก้โค้ด:** `git push` แล้ว Railway จะ deploy ใหม่ให้เอง
- **ดูผลจากเครื่อง:** ตั้ง `$env:DATABASE_URL` แล้วรันได้ทั้ง `status`, `report`
- **ระวัง:** ถ้ารัน `run` ที่เครื่องตอนตั้ง `DATABASE_URL` ไว้ จะเขียนลง Postgres จริง
- **ค่าใช้จ่าย Railway:** cron รันวันละ 2 ครั้ง ครั้งละไม่กี่นาที บวก dashboard และ Postgres ขนาดเล็ก ควรอยู่ในแพ็กเกจเริ่มต้น (ตรวจราคาล่าสุดในหน้า Usage)

## ข้อจำกัด
- **Cron คลาดเวลาได้ไม่กี่นาที:** ระบบไม่ได้ขึ้นกับเวลาที่แน่นอน และรันซ้ำได้ปลอดภัย (idempotent)
- **Yahoo Finance เป็นแหล่งข้อมูลฟรี:** บางวันอาจมาช้าหรือขาด ถ้าวันไหนข้อมูลไม่มา ระบบจะบันทึกวันล่าสุดที่มีข้อมูล แล้วรอบถัดไปจะตามทันเอง
