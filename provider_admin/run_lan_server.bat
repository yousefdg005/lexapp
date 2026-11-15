@echo off
chcp 65001 >nul
cd /d "%~dp0"
set HOST=0.0.0.0
if "%PORT%"=="" set PORT=7870

echo ========================================================
echo   LexTerm Provider Admin Server (LAN + Mobile Mode)
echo ========================================================
for /f "tokens=2 delims=:" %%a in ('ipconfig ^| findstr /i "IPv4"') do (
    for /f "tokens=1" %%b in ("%%a") do (
        echo   Android App URL: http://%%b:%PORT%
    )
)
echo   Local URL:       http://127.0.0.1:%PORT%
echo ========================================================
python provider_app.py
pause
