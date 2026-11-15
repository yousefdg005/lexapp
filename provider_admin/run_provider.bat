@echo off
chcp 65001 >nul
cd /d "%~dp0"
if exist "dist\ProviderAdmin.exe" (
    start "" "dist\ProviderAdmin.exe"
) else (
    py -3.14 provider_desktop.py
)
