@echo off
cd /d "%~dp0"
wscript.exe "%~dp0launch-hidden.vbs" start gateway
exit /b 0
