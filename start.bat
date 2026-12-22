@echo off
rem Starts the Workfront Document Uploader web UI on http://127.0.0.1:%PORT%/
rem Usage: start.bat [port]      (default 8765)
setlocal
cd /d "%~dp0"

set "PORT=%~1"
if "%PORT%"=="" set "PORT=8765"

rem --- find Python 3 ---
set "PY="
where py >nul 2>&1 && set "PY=py -3"
if not defined PY (where python >nul 2>&1 && set "PY=python")
if not defined PY (
  echo Python 3 was not found. Install it from https://www.python.org/downloads/ and rerun.
  pause & exit /b 1
)

rem --- one-time virtual environment + dependencies ---
if not exist ".venv\Scripts\python.exe" (
  echo Creating virtual environment...
  %PY% -m venv .venv || (echo Could not create .venv & pause & exit /b 1)
)
".venv\Scripts\python.exe" -m pip install -q -r requirements.txt || (echo Dependency install failed & pause & exit /b 1)

rem --- config.json (holds API keys; git-ignored) ---
if not exist "config.json" (
  copy /y config.example.json config.json >nul
  echo.
  echo Created config.json from config.example.json.
  echo Edit it now: set the host and api_key for each environment, then rerun start.bat.
  start notepad config.json
  pause & exit /b 0
)

echo Starting on http://127.0.0.1:%PORT%/  (Ctrl+C to stop)
".venv\Scripts\python.exe" wf_web.py --port %PORT% --config config.json --results-dir results
if errorlevel 1 pause
endlocal
