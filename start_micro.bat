@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo Starting GoldBot micro-scalper (M1 impulse, tiny SL/TP)...
py -3.13 run_micro.py --loop %*
echo.
echo Micro-scalper stopped.
pause
