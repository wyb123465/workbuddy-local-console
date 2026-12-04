@echo off
cd /d "%~dp0"
wscript.exe "%~dp0launch-hidden.vbs" stop all
exit /b 0
