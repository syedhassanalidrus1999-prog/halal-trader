@echo off
REM Daily US paper trading run — schedule with Windows Task Scheduler at 06:30, Tue-Sat (Bangkok time)
cd /d C:\halal-trader
.venv\Scripts\python.exe paper_trader.py run --market us >> paper_us_log.txt 2>&1
.venv\Scripts\python.exe paper_trader.py report --market us >> paper_us_log.txt 2>&1
