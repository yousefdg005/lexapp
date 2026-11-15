@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo ===================================================
echo   LexTerm Provider Admin — Windows App Builder
echo ===================================================
echo.

set "PY_CMD=python"
py -3.14 --version >nul 2>&1
if %errorlevel%==0 (
    set "PY_CMD=py -3.14"
)

echo [1/2] Installing required Python libraries using %PY_CMD%...
%PY_CMD% -m pip install -r requirements.txt
if %errorlevel% neq 0 (
    echo [ERROR] Failed to install required libraries.
    pause
    exit /b 1
)

echo.
echo [2/2] Building ProviderAdmin.exe standalone application...
if exist "master_bootstrap.json" (
    %PY_CMD% -m PyInstaller --noconfirm --onefile --windowed --name "ProviderAdmin" --icon "logo.ico" --add-data "templates;templates" --add-data "static;static" --add-data "master_bootstrap.json;." --hidden-import "psycopg2" --hidden-import "cryptography" --collect-submodules "cryptography" provider_desktop.py
) else (
    %PY_CMD% -m PyInstaller --noconfirm --onefile --windowed --name "ProviderAdmin" --icon "logo.ico" --add-data "templates;templates" --add-data "static;static" --hidden-import "psycopg2" --hidden-import "cryptography" --collect-submodules "cryptography" provider_desktop.py
)

echo.
if exist "dist\ProviderAdmin.exe" (
    echo ===================================================
    echo   DONE! Provider Admin ready: dist\ProviderAdmin.exe
    echo ===================================================
) else (
    echo [ERROR] Build failed! Check the messages above.
)
pause
