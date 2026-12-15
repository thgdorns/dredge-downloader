#!/bin/sh
# Open the Dredge web panel from a fresh copy: first run creates .venv,
# installs the base + UI dependencies, copies the example configs, then
# serves http://127.0.0.1:8765 and opens the browser.
set -eu
cd "$(dirname "$0")"
PY="${PYTHON:-python3}"

if [ ! -x .venv/bin/python ]; then
    echo "Preparing the Dredge panel (first run)..."
    "$PY" -m venv .venv
    .venv/bin/python -m pip install --disable-pip-version-check --no-input -e ".[ui]"
fi
.venv/bin/python -c "import nicegui" >/dev/null 2>&1 || .venv/bin/python -m pip install --disable-pip-version-check --no-input -e ".[ui]"
.venv/bin/python -c "from pathlib import Path; import shutil; [shutil.copyfile(p, p.with_name(p.name.replace('.example', ''))) for p in Path('config').glob('*.example*') if not p.with_name(p.name.replace('.example', '')).exists()]"
exec .venv/bin/python -m dredge.panel.app --root "$PWD" "$@"
