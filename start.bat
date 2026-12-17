@echo off
setlocal enabledelayedexpansion

REM Always run from the folder containing this script
cd /d "%~dp0"

echo ==================================================
echo   Spotify to MP3 - One-Click Setup ^& Launcher
echo ==================================================
echo.

REM 1. Locate Python 3.11+
set "PY_CMD="
where py >nul 2>&1
if %errorlevel%==0 (
    py -3 --version >nul 2>&1
    if !errorlevel!==0 set "PY_CMD=py -3"
)
if not defined PY_CMD (
    where python >nul 2>&1
    if !errorlevel!==0 (
        python --version >nul 2>&1
        if !errorlevel!==0 set "PY_CMD=python"
    )
)
if not defined PY_CMD (
    echo [ERROR] Python 3.11+ was not found on your system.
    echo.
    echo Run this command in PowerShell to install Python, then re-open this launcher:
    echo     winget install --id Python.Python.3.12 -e
    echo.
    pause
    exit /b 1
)

REM 2. Check optional/required CLI tools and print exact install commands if missing
where ffmpeg >nul 2>&1
if not %errorlevel%==0 (
    echo [NOTICE] FFmpeg is not installed yet - required to convert downloads to MP3.
    echo          Run in PowerShell, then open a new terminal:
    echo              winget install --id Gyan.FFmpeg -e
    echo.
)

set "HAS_JS="
where deno >nul 2>&1 && set "HAS_JS=1"
where node >nul 2>&1 && set "HAS_JS=1"
where bun >nul 2>&1 && set "HAS_JS=1"
if not defined HAS_JS (
    echo [NOTICE] No JavaScript runtime - Deno or Node - detected, needed by yt-dlp for YouTube.
    echo          Run in PowerShell, then open a new terminal:
    echo              winget install --id DenoLand.Deno -e
    echo.
)

REM 3. Create virtual environment if missing
if not exist ".venv\Scripts\python.exe" (
    echo Creating local virtual environment in .venv...
    %PY_CMD% -m venv .venv
    if !errorlevel! neq 0 (
        echo [ERROR] Failed to create virtual environment.
        pause
        exit /b 1
    )
)

REM 4. Install app into .venv if CLI entrypoint is not installed yet
if not exist ".venv\Scripts\spotify-to-mp3.exe" (
    echo Installing Spotify to MP3 and dependencies - first-time setup...
    ".venv\Scripts\python.exe" -m pip install --upgrade pip
    ".venv\Scripts\python.exe" -m pip install -e .
    if !errorlevel! neq 0 (
        echo [ERROR] Installation failed. See the error output above.
        pause
        exit /b 1
    )
)

echo.
echo Launching Spotify to MP3 web app at http://127.0.0.1:8000 ...
echo Keep this window open while using the app. Press Ctrl+C to stop.
echo.
".venv\Scripts\spotify-to-mp3.exe" serve %*
if %errorlevel% neq 0 (
    echo.
    echo [ERROR] The app exited with an error.
    pause
)
