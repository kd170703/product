@echo off
setlocal
chcp 65001 >nul
pushd "%~dp0" || exit /b 1
set "MODE="
if /I "%~1"=="--backup" set "MODE=--backup"
if /I "%~1"=="--restore" set "MODE=--restore"
if /I "%~1"=="--password" set "MODE=--password"
where.exe py.exe >nul 2>&1
if errorlevel 1 goto :python
for %%V in (3.14 3.13 3.12) do (
    py -0 2>nul | findstr /L /C:"%%V" >nul
    if not errorlevel 1 (
        py -%%V -I -c "import sys; sys.exit(sys.maxsize < 2**32)" >nul 2>&1
        if not errorlevel 1 (
            py -%%V -I -B -X utf8 scripts\windows_local.py %MODE%
            goto :finish
        )
    )
)
:python
python -I -c "import sys; sys.exit(not (3,12) <= sys.version_info[:2] <= (3,14) or sys.maxsize < 2**32)" >nul 2>&1
if errorlevel 1 (
    echo Установите Python 3.14 для Windows x64 с поддержкой команд python и py.
    echo Подробнее в docs\install-windows.md
    popd
    pause
    exit /b 1
)
python -I -B -X utf8 scripts\windows_local.py %MODE%
:finish
set "RESULT=%ERRORLEVEL%"
popd
if not "%RESULT%"=="0" pause
if not "%MODE%"=="" if "%RESULT%"=="0" pause
exit /b %RESULT%
