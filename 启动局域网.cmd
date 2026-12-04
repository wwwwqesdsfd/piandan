@echo off
cd /d "%~dp0"
python -B start.py --lan --pair
if errorlevel 1 pause
