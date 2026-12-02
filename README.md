# Halal Trader — Phase 2: AAOIFI Screener

ตัวคัดกรองหุ้นตาม AAOIFI Shariah Standard No. 21 ซึ่งเป็นด่านแรกของระบบเทรด AI
หุ้นที่ไม่ได้สถานะ `COMPLIANT` ห้ามเข้า universe ของโมเดลเด็ดขาด

## ติดตั้งและรัน
```bash
pip install yfinance pytest
python -m pytest -q                                          # เทสต์ 16 ข้อ
python aaoifi_screener.py --csv sample_companies.csv         # ข้อมูลตัวอย่าง (บริษัทสมมติ)
python aaoifi_screener.py --yf AAPL MSFT PTT.BK CPALL.BK     # ข้อมูลจริงจาก Yahoo (หุ้นไทยใส่ .BK)
python aaoifi_screener.py --yf AAPL --out results.csv --json results.json
```

## ตรรกะ
1. **คัดตามธุรกิจหลัก**: ตรงคีย์เวิร์ดต้องห้าม → `FAIL` / กลุ่มที่รายได้มักปนกัน (โรงแรม, สื่อ, REIT) → `REVIEW`
2. **อัตราส่วนการเงิน** (ใช้ market cap เป็นตัวหาร): หนี้ที่มีดอกเบี้ย < 30%, เงินสดและหลักทรัพย์ที่มีดอกเบี้ย < 30%, รายได้ต้องห้าม < 5%
3. **Fail-safe**: ข้อมูลขาดหรือไม่แน่ใจ → `NEEDS_REVIEW` (ถือเท่ากับห้ามซื้อ) ไม่มีทางได้ `COMPLIANT`
4. **เตือนเมื่อใกล้เส้น** (> 85% ของเกณฑ์) เพราะ market cap ขยับทุกวันตามราคา
5. **อัตราชำระล้าง (purification rate)** = รายได้ต้องห้าม ÷ รายได้รวม ใช้คำนวณส่วนของปันผลที่ต้องนำไปบริจาค

## ข้อจำกัดที่ต้องรู้
- ข้อมูลจาก yfinance: "Total Debt" อาจรวมหนี้สินตามสัญญาเช่า (ผลออกมาเข้มกว่าจริง ซึ่งปลอดภัยกว่า) ส่วนรายได้ต้องห้ามมีแค่ดอกเบี้ยรับ จึงติดธง `partial` ไว้
- คีย์เวิร์ดคัดธุรกิจยังหยาบ ใช้เป็นตัวกรองชั้นแรกเท่านั้น ควร cross-check กับ Musaffa, Zoya หรือ Halal Terminal ก่อนใช้จริง
- ผู้ตรวจที่เป็นมนุษย์ตัดสินหุ้นกลุ่ม REVIEW ได้ผ่านคอลัมน์ `manual_business_override` (และบันทึกลงตาราง `manual_reviews`)
- ไม่ใช่ฟัตวา ควรให้ผู้รู้ด้านชะรีอะฮ์รับรอง methodology

## ไฟล์
| ไฟล์ | หน้าที่ |
|---|---|
| `aaoifi_screener.py` | ตัวคัดกรอง + CLI + ตัวโหลดข้อมูลจาก CSV และ yfinance |
| `test_screener.py` | เทสต์ (เกณฑ์ขอบเขต, fail-safe, override, purification) |
| `sample_companies.csv` | ข้อมูลบริษัทสมมติ 9 ตัว ครอบคลุมทุกกรณี |
| `schema.sql` | PostgreSQL: ประวัติการคัดกรอง, view `latest_screening`, บันทึกการชำระล้าง |

## ขั้นต่อไป
- [ ] รันกับหุ้นจริง 20 ตัวแล้วเทียบกับ Musaffa/Zoya
- [ ] เขียนผลลง Postgres + cron re-screen ทุกไตรมาส (Railway)
- [ ] Phase 3: hard rules ฝั่ง order (cash account, ห้าม short/margin/derivatives)
- [ ] Phase 4: baseline strategy + backtest แบบ point-in-time
