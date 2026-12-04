@echo off
chcp 65001 >nul
cd /d "%~dp0"
where python >nul 2>&1
if errorlevel 1 (
  echo ERROR: Python was not found in PATH.
  pause
  exit /b 1
)
python login_account.py --edition intl
set "LOGIN_RESULT=%errorlevel%"
pause
exit /b %LOGIN_RESULT%
