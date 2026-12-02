@echo off
REM Daily paper trading run — schedule with Windows Task Scheduler at 17:30, Mon-Fri
cd /d C:\halal-trader
.venv\Scripts\python.exe paper_trader.py run >> paper_log.txt 2>&1
.venv\Scripts\python.exe paper_trader.py report >> paper_log.txt 2>&1
