@echo off
cd /d "%~dp0"
python -B start.py
if errorlevel 1 pause
