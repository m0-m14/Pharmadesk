@echo off
setlocal
chcp 65001 >nul
set "ROOT=%~dp0.."
cd /d "%ROOT%"
set "PYTHON=%ROOT%\.venv\Scripts\python.exe"
if not exist "%PYTHON%" (
    echo Missing project virtual environment: %PYTHON%
    echo Create it first with: py -3.12 -m venv "%ROOT%\.venv"
    pause
    exit /b 1
)
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
"%PYTHON%" "%ROOT%\owner-tools\license_manager_gui.py" %*
if errorlevel 1 (
    echo.
    echo License manager exited with an error.
    pause
)
endlocal
