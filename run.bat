@echo off
setlocal enabledelayedexpansion
cd /d "%~dp0"

echo ============================================================
echo   Local Studio // Media ^& Audio Downloader Launcher
echo ============================================================

where python >nul 2>&1
if errorlevel 1 (
    echo [ERROR] Python is not installed or not on PATH.
    echo Install Python 3.11+ from https://www.python.org/downloads/
    pause
    exit /b 1
)

if not exist "venv\Scripts\python.exe" (
    echo [1/3] Creating virtual environment...
    python -m venv venv
    if errorlevel 1 (
        echo [ERROR] Failed to create virtual environment.
        pause
        exit /b 1
    )
)

set "DEPS_STAMP=venv\.deps_installed"
set "NEED_INSTALL=0"

if not exist "%DEPS_STAMP%" (
    set "NEED_INSTALL=1"
) else (
    for /f %%i in ('powershell -NoProfile -Command "if ((Get-Item 'requirements.txt').LastWriteTime -gt (Get-Item '%DEPS_STAMP%').LastWriteTime) { 1 } else { 0 }"') do set "NEED_INSTALL=%%i"
)

if "%NEED_INSTALL%"=="1" (
    echo [2/3] Checking and installing dependencies...
    venv\Scripts\python.exe -m pip install --upgrade pip
    venv\Scripts\python.exe -m pip install -r requirements.txt
    if errorlevel 1 (
        echo [ERROR] Dependency installation failed.
        pause
        exit /b 1
    )
    type nul > "%DEPS_STAMP%"
) else (
    echo [2/3] Dependencies already verified. Skipping install.
)

if not exist "bin\ffmpeg.exe" (
    where ffmpeg >nul 2>&1
    if errorlevel 1 (
        echo [WARN] FFmpeg not found in bin\ or PATH. Audio/video post-processing may fail.
    )
)

echo [3/3] Starting Local Studio on http://127.0.0.1:8000 ...
start "" cmd /c "timeout /t 2 /nobreak >nul && start http://127.0.0.1:8000"
venv\Scripts\python.exe app.py

if errorlevel 1 (
    echo.
    echo [ERROR] Server exited with an error.
    pause
)
