@echo off
rem Double-click: dashboard WITH the board (J83 cable plugged in)
cd /d "%~dp0"
py dashboard.py
if errorlevel 1 pause
