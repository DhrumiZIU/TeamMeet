@echo off
setlocal enabledelayedexpansion
cd /d "%~dp0"
chcp 65001 >nul 2>&1
set PYTHONUTF8=1
set HF_HUB_DISABLE_SYMLINKS=1
set HF_HUB_DISABLE_SYMLINKS_WARNING=1

if exist "venv\Scripts\python.exe" (
    "venv\Scripts\python.exe" run_local.py %*
) else (
    python run_local.py %*
)
endlocal
