@echo off
setlocal
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0instalar.ps1"
set "EXIT_CODE=%ERRORLEVEL%"
if not "%EXIT_CODE%"=="0" (
    echo.
    echo Installation exited with errors ^(code %EXIT_CODE%^).
    pause
)
exit /b %EXIT_CODE%
