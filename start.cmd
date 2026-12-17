@echo off
rem Starts the web panel and the Telegram bot in separate windows.
rem Close a window to stop that part. The panel opens in Google Chrome.
chcp 65001 >nul
cd /d "%~dp0"
if not exist .venv\Scripts\python.exe call "%~dp0setup.cmd"
if not exist .venv\Scripts\python.exe exit /b 1
.venv\Scripts\python.exe -m scripts.manage check
set "CHECK=%errorlevel%"
start "OXPAHA web" cmd /k ".venv\Scripts\python.exe -m web"
if "%CHECK%"=="0" start "OXPAHA bot" cmd /k ".venv\Scripts\python.exe -m bot"
.venv\Scripts\python.exe -m scripts.manage open
if not "%CHECK%"=="0" pause
