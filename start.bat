@echo off
setlocal
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
  echo Creating local Python environment...
  py -3 -m venv .venv
  if errorlevel 1 goto :error
  echo Installing trace-mini dependencies...
  .venv\Scripts\python.exe -m pip install --disable-pip-version-check -r requirements.txt
  if errorlevel 1 goto :error
)

echo Starting trace-mini. Keep this window open while using it.
echo Open http://127.0.0.1:8080 in your browser. Press Ctrl+C here to stop.
.venv\Scripts\python.exe server.py
set "APP_EXIT=%ERRORLEVEL%"
if not "%APP_EXIT%"=="0" goto :error
exit /b 0

:error
echo.
echo trace-mini could not start. Check that Python 3.10+ is installed and available as "py -3".
pause
exit /b 1
