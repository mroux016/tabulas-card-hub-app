@echo off
setlocal enableextensions
set "APP_SANDBOX_DIR=%~dp0"
if "%APP_SANDBOX_DIR:~-1%"=="\" set "APP_SANDBOX_DIR=%APP_SANDBOX_DIR:~0,-1%"

set "CARDS_BASE_DIR=C:\Tabulas Card Hub"
set "TABULAS_SET_LIBRARY_DIR=D:\Tabulas Set Library"
set "TABULAS_ARCHIVE_DIR=F:\Tabulas Archive"
set "APP_MODE=sandbox"
set "TABULAS_CODE_ENV=dev"
set "TABULAS_DEV_SANDBOX=1"
set "TABULAS_APP_DIR=%APP_SANDBOX_DIR%"
set "PYTHONIOENCODING=utf-8"
set "PYTHONUTF8=1"

set "PY_EXE=C:\Users\micha\tabulas_env\Scripts\python.exe"
if not exist "%PY_EXE%" set "PY_EXE=%CARDS_BASE_DIR%\.venv\Scripts\python.exe"
if not exist "%PY_EXE%" set "PY_EXE=python"

echo ================================================================================
echo   Tabulas Card Hub — DEV / SANDBOX MODE (App_Sandbox)
echo   Code Env : dev (%APP_SANDBOX_DIR%)
echo   Data Mode: sandbox (Read-Only Prod Reference Assets + Sandbox_Data Writes)
echo ================================================================================

cd /d "%APP_SANDBOX_DIR%"
"%PY_EXE%" "%APP_SANDBOX_DIR%\launch_tabulas_hub.py" --dev-sandbox %*
endlocal
