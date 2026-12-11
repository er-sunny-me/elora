@echo off
setlocal EnableDelayedExpansion
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
    echo Creating Python virtual environment...
    rem Dependencies ship wheels for Python 3.10-3.12 only; prefer a
    rem compatible interpreter over a too-new default "python".
    set "ROSE_PY=python"
    py -3.10 --version >nul 2>&1 && set "ROSE_PY=py -3.10"
    py -3.11 --version >nul 2>&1 && set "ROSE_PY=py -3.11"
    py -3.12 --version >nul 2>&1 && set "ROSE_PY=py -3.12"
    !ROSE_PY! -m venv .venv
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
