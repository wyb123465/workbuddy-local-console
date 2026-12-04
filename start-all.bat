@echo off
cd /d "%~dp0"
wscript.exe "%~dp0launch-hidden.vbs" start all open
exit /b 0
