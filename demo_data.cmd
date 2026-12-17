@echo off
rem Replace all data with demo data (asks for confirmation).
chcp 65001 >nul
cd /d "%~dp0"
if not exist .venv\Scripts\python.exe call "%~dp0setup.cmd"
if not exist .venv\Scripts\python.exe exit /b 1
.venv\Scripts\python.exe -m scripts.manage demo
pause
