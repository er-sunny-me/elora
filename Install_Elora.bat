@echo off
title Elora AI - One-Click Installer
cd /d "%~dp0"
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\install.ps1"
if errorlevel 1 (
    echo.
    echo [Elora Setup] Installation failed. Press any key to close...
    pause >nul
    exit /b 1
)
