@echo off
setlocal
"%~dp0app\runtime\python.exe" -B -m apps.desktop.first_setup
set "setupResult=%errorlevel%"
pause
exit /b %setupResult%
