@echo off
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
    echo Creating Python virtual environment...
    python -m venv .venv
    .venv\Scripts\python.exe -m pip install --upgrade pip
    .venv\Scripts\python.exe -m pip install -r requirements.txt
)
if not exist "web\dist\index.html" (
    echo Building Rose Web UI...
    pushd web
    if not exist "node_modules" call npm install
    call npm run build
    popd
)
".venv\Scripts\python.exe" app.py %*
