@echo off
rem myAISky backend server launcher.  Extra uvicorn options may be appended:
rem   run.bat --port 8080
setlocal
cd /d "%~dp0"

set "PY=python"
if exist ".venv\Scripts\python.exe" set "PY=.venv\Scripts\python.exe"

"%PY%" -c "import fastapi, uvicorn, requests" >nul 2>&1
if errorlevel 1 (
    echo [ERROR] Python or required packages are missing. Run:
    echo     python -m venv .venv
    echo     .venv\Scripts\python -m pip install -r requirements.txt
    pause
    exit /b 1
)

if not exist ".env" echo [INFO] .env not found. Copy .env.example to .env to use the KMA API.
echo Dashboard: http://127.0.0.1:8000   (Ctrl+C to stop)

"%PY%" -m uvicorn backend.main:app --reload --reload-dir backend %*
if errorlevel 1 pause
