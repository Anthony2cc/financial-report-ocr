@echo off
setlocal
cd /d "%~dp0"
set "ENTRY=%~dp0app\start_web.py"
if not exist "%ENTRY%" set "ENTRY=%~dp0start_web.py"
if defined PYTHON_BIN (
  "%PYTHON_BIN%" "%ENTRY%" %*
) else (
  where py >nul 2>nul
  if errorlevel 1 (
    python "%ENTRY%" %*
  ) else (
    py -3 "%ENTRY%" %*
  )
)
exit /b %errorlevel%
