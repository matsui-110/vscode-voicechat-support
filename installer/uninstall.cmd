@echo off
rem vscode-voice-chat uninstaller (double-click). The folder to delete must not be the current directory.
rem Used both at the top of the zip (_files\setup) and in the install folder (setup).
chcp 65001 >nul
cd /d "%TEMP%"
set "PS1=%~dp0setup\uninstall.ps1"
if exist "%~dp0_files\setup\uninstall.ps1" set "PS1=%~dp0_files\setup\uninstall.ps1"
rem One line: this file is deleted while it runs, so cmd must not read more of it afterwards.
powershell -NoProfile -ExecutionPolicy Bypass -File "%PS1%" %* & echo. & pause
