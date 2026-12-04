@echo off
cd /d "%~dp0"
python -B start.py stop
if errorlevel 1 pause
