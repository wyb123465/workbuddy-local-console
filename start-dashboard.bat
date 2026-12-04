@echo off
cd /d "%~dp0"
wscript.exe "%~dp0launch-hidden.vbs" start dashboard open
exit /b 0
