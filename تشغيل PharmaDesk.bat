@echo off
chcp 65001 >nul
setlocal EnableExtensions DisableDelayedExpansion
title PharmaDesk

rem Always run from the folder that contains this BAT file.
cd /d "%~dp0"
if errorlevel 1 goto :bad_folder

if not exist ".venv\Scripts\python.exe" goto :missing_venv
if not exist "scripts\dev.ps1" goto :missing_script

echo ==========================================
echo            PharmaDesk
echo ==========================================
echo.
echo جارٍ بدء تشغيل PharmaDesk...
echo.

rem The application holds the single-instance mutex (Local\PharmaDeskLauncher)
rem for its whole lifetime, so duplicate launches exit before opening data.
powershell.exe -NoProfile -ExecutionPolicy Bypass -File ".\scripts\dev.ps1" -m pharmadesk %*
set "LAUNCH_CODE=%ERRORLEVEL%"

if not "%LAUNCH_CODE%"=="0" goto :launch_failed

echo.
echo تم إغلاق PharmaDesk.
goto :finish

:launch_failed
echo.
echo [خطأ] تعذر تشغيل PharmaDesk. رمز الخروج: %LAUNCH_CODE%
echo راجع الرسائل أعلاه، أو ملف السجل:
echo .devdata\logs\pharmadesk.log
set "LAUNCH_CODE=1"
goto :finish

:missing_venv
echo.
echo [خطأ] لم يتم العثور على بيئة المشروع:
echo %~dp0.venv\Scripts\python.exe
echo أنشئ البيئة أولًا وفق تعليمات README.
set "LAUNCH_CODE=1"
goto :finish

:missing_script
echo.
echo [خطأ] لم يتم العثور على سكربت التشغيل:
echo %~dp0scripts\dev.ps1
set "LAUNCH_CODE=1"
goto :finish

:bad_folder
echo.
echo [خطأ] تعذر الانتقال إلى مجلد المشروع:
echo %~dp0
set "LAUNCH_CODE=1"
goto :finish

:finish
echo.
echo اضغط أي مفتاح لإغلاق هذه النافذة...
pause >nul
endlocal & exit /b %LAUNCH_CODE%
