@echo off
rem Double-click: dashboard WITHOUT the board (demo mode)
cd /d "%~dp0"
py dashboard.py --demo
if errorlevel 1 pause
