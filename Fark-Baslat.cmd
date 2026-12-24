@echo off
rem Variational swap/perp fiyat farki - yalnizca PAPER. Public fiyat okur, emir gondermez.
rem Ctrl+C ile durur; tekrar baslatinca kaldigi yerden devam eder.
setlocal
chcp 65001 >nul
set PYTHONIOENCODING=utf-8
cd /d "%~dp0"
set "PY=%~dp0.venv\Scripts\python.exe"
if not exist "%PY%" set "PY=python"
"%PY%" omni_gap.py run %*
pause
