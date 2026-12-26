@echo off
setlocal
chcp 65001 >nul
pushd "%~dp0" || exit /b 1
set "MODE="
if /I "%~1"=="--backup" set "MODE=--backup"
if /I "%~1"=="--restore" set "MODE=--restore"
if /I "%~1"=="--password" set "MODE=--password"
py -3.12 -I -c "import sys; sys.exit(sys.maxsize < 2**32)" >nul 2>&1
if not errorlevel 1 (
    py -3.12 -I -B scripts\windows_local.py %MODE%
    goto :finish
)
python -I -c "import sys; sys.exit(sys.version_info[:2] != (3,12) or sys.maxsize < 2**32)" >nul 2>&1
if errorlevel 1 (
    echo Установите Python 3.12 для Windows x64 вместе с Python Launcher.
    echo Подробнее в docs\install-windows.md
    popd
    pause
    exit /b 1
)
python -I -B scripts\windows_local.py %MODE%
:finish
set "RESULT=%ERRORLEVEL%"
popd
if not "%RESULT%"=="0" pause
if not "%MODE%"=="" if "%RESULT%"=="0" pause
exit /b %RESULT%
