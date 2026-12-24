@echo off
rem 5 borsa fiyat farki (RISEx, Lighter, QFEX, Hyperliquid, TxFlow) - yalnizca PAPER. Public fiyat okur, emir gondermez.
rem Ctrl+C ile durur; tekrar baslatinca kaldigi yerden devam eder.
setlocal
chcp 65001 >nul
set PYTHONIOENCODING=utf-8
cd /d "%~dp0"
set "PY=%~dp0.venv\Scripts\python.exe"
if not exist "%PY%" set "PY=python"
"%PY%" cross_gap.py run %*
pause
