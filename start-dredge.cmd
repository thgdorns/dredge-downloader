@echo off
rem Double-click launcher for a fresh copy: first run creates .venv, installs
rem dependencies, copies the example configs, then starts Dredge from this folder.
setlocal
cd /d "%~dp0"
title Dredge
set "PY=py -3"
where py >nul 2>nul || set "PY=python"

if not exist ".venv\Scripts\python.exe" (
    echo Preparing Dredge ^(first run^)...
    %PY% -m venv .venv || goto :error
    ".venv\Scripts\python.exe" -m pip install --disable-pip-version-check --no-input -e . || goto :error
)
".venv\Scripts\python.exe" -c "from pathlib import Path; import shutil; [shutil.copyfile(p, p.with_name(p.name.replace('.example', ''))) for p in Path('config').glob('*.example*') if not p.with_name(p.name.replace('.example', '')).exists()]"
if errorlevel 1 goto :error

".venv\Scripts\python.exe" -m dredge --root "%~dp0." %*
goto :end

:error
echo Failed to prepare Dredge. Check that Python 3.11+ and network access are available.
pause

:end
if errorlevel 3 pause
