@echo off
rem vscode-voice-chat installer (double-click). Calls _files\setup\install.ps1 without changing the PowerShell policy of the PC.
chcp 65001 >nul
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0_files\setup\install.ps1" %*
set RC=%ERRORLEVEL%
echo.
pause
exit /b %RC%
