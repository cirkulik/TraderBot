@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo Starting GoldBot tick recorder (data/ticks)...
py -3.13 run_tick_recorder.py --loop %*
echo.
echo Tick recorder stopped.
pause
