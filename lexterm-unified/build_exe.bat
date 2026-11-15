@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo ===================================================
echo   LexTerm Unified SaaS — Client App Builder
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
echo [2/2] Building LexTerm.exe standalone application...
if exist "master_bootstrap.json" (
    echo [INFO] Found master_bootstrap.json — bundling Master DB & AES bootstrap into LexTerm.exe...
    %PY_CMD% -m PyInstaller --noconfirm --onefile --windowed --name "LexTerm" --icon "logo.ico" --add-data "templates;templates" --add-data "static;static" --add-data "master_bootstrap.json;." --hidden-import "psycopg2" --hidden-import "openpyxl" --hidden-import "docx" --hidden-import "defusedxml" --hidden-import "cryptography" --collect-submodules "cryptography" desktop_app.py
) else (
    echo [INFO] No local master_bootstrap.json found — LexTerm.exe will read external master_bootstrap.json at runtime.
    %PY_CMD% -m PyInstaller --noconfirm --onefile --windowed --name "LexTerm" --icon "logo.ico" --add-data "templates;templates" --add-data "static;static" --hidden-import "psycopg2" --hidden-import "openpyxl" --hidden-import "docx" --hidden-import "defusedxml" --hidden-import "cryptography" --collect-submodules "cryptography" desktop_app.py
)

echo.
if exist "dist\LexTerm.exe" (
    echo ===================================================
    echo   DONE! Your client app is ready inside: dist\LexTerm.exe
    echo ===================================================
) else (
    echo [ERROR] Build failed! Check the messages above.
)
pause
