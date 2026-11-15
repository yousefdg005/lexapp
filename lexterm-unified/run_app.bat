@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo ===================================================
echo   LexTerm Unified — First-Time Setup ^& Launcher
echo ===================================================
echo.

set "PY_CMD=python"
py -3.14 --version >nul 2>&1
if %errorlevel%==0 (
    set "PY_CMD=py -3.14"
)

echo [1/2] Checking and installing required libraries using %PY_CMD%...
%PY_CMD% -m pip install -r requirements.txt
if %errorlevel% neq 0 (
    echo [ERROR] Failed to install dependencies. Please verify Python and internet connection.
    pause
    exit /b 1
)

echo.
echo [2/2] Launching LexTerm Desktop Application...
%PY_CMD% desktop_app.py
if %errorlevel% neq 0 (
    echo [ERROR] LexTerm exited with an error.
    pause
)
