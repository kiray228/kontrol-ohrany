@echo off
rem First-time setup: Python check, virtual environment, libraries, .env, database.
rem Messages in Russian are printed by scripts\manage.py (Cyrillic breaks inside .cmd files).
chcp 65001 >nul
cd /d "%~dp0"
if exist .venv\Scripts\python.exe goto :install
set "PY="
python scripts\pyver.py >nul 2>&1
if not errorlevel 1 set "PY=python"
if defined PY goto :mkvenv
py -3 scripts\pyver.py >nul 2>&1
if not errorlevel 1 set "PY=py -3"
if not defined PY goto :nopython
:mkvenv
echo Creating virtual environment...
%PY% -m venv .venv || goto :error
:install
echo Installing libraries (about 1 minute, internet connection required)...
.venv\Scripts\python.exe -m pip install --disable-pip-version-check -r requirements.txt || goto :error
.venv\Scripts\python.exe -m scripts.manage setup || goto :error
pause
exit /b 0

:nopython
echo.
echo Python 3.11 or newer was not found.
echo Install it from https://www.python.org/downloads/
echo (tick "Add python.exe to PATH" in the installer), then run setup.cmd again.
pause
exit /b 1

:error
echo.
echo ERROR: setup failed, see messages above.
pause
exit /b 1
