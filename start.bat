@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"

set "PYTHONUNBUFFERED=1"
set "PYTHONIOENCODING=utf-8"
set "PYTHON=%~dp0.venv312\Scripts\python.exe"

if not exist "%PYTHON%" (
    where python >nul 2>&1
    if errorlevel 1 (
        echo [ERROR] Python not found.
        echo Install Python 3.11+ or create the .venv312 environment first.
        pause
        exit /b 1
    )
    set "PYTHON=python"
)

if not exist ".env" (
    echo [ERROR] .env not found in %CD%
    echo Copy .env.example to .env and fill in the bot token and admin IDs.
    pause
    exit /b 1
)

if not exist "config.yaml" (
    if exist "config.example.yaml" (
        copy /y "config.example.yaml" "config.yaml" >nul
        echo [INFO] config.yaml created from config.example.yaml
    )
)

if not exist "logs" mkdir "logs"

echo Starting shortEditor bot...
echo Python: %PYTHON%
echo Working directory: %CD%
echo.

"%PYTHON%" -m shorteditor.bot
set "EXIT_CODE=%ERRORLEVEL%"

echo.
if not "%EXIT_CODE%"=="0" (
    echo [ERROR] Bot stopped with exit code %EXIT_CODE%.
    pause
) else (
    echo Bot stopped.
)

exit /b %EXIT_CODE%
