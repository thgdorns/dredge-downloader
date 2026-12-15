@echo off
rem Open the Dredge web panel from a fresh copy: first run creates .venv,
rem installs the base + UI dependencies, copies the example configs, then
rem serves http://127.0.0.1:8765 and opens the browser.
setlocal
cd /d "%~dp0"
title Dredge panel
set "PY=py -3"
where py >nul 2>nul || set "PY=python"

if not exist ".venv\Scripts\python.exe" (
    echo Preparing the Dredge panel ^(first run^)...
    %PY% -m venv .venv || goto :error
    ".venv\Scripts\python.exe" -m pip install --disable-pip-version-check --no-input -e ".[ui]" || goto :error
)
".venv\Scripts\python.exe" -c "import nicegui" >nul 2>nul || ".venv\Scripts\python.exe" -m pip install --disable-pip-version-check --no-input -e ".[ui]" || goto :error
".venv\Scripts\python.exe" -c "from pathlib import Path; import shutil; [shutil.copyfile(p, p.with_name(p.name.replace('.example', ''))) for p in Path('config').glob('*.example*') if not p.with_name(p.name.replace('.example', '')).exists()]"
if errorlevel 1 goto :error

".venv\Scripts\python.exe" -m dredge.panel.app --root "%~dp0." %*
goto :end

:error
echo Failed to prepare the Dredge web panel. Check that Python 3.11+ and network access are available.
pause

:end
