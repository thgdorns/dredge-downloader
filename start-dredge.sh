#!/bin/sh
# Start Dredge from a fresh copy: first run creates .venv, installs
# dependencies, copies the example configs, then starts Dredge from this folder.
set -eu
cd "$(dirname "$0")"
PY="${PYTHON:-python3}"

if [ ! -x .venv/bin/python ]; then
    echo "Preparing Dredge (first run)..."
    "$PY" -m venv .venv
    .venv/bin/python -m pip install --disable-pip-version-check --no-input -e .
fi
.venv/bin/python -c "from pathlib import Path; import shutil; [shutil.copyfile(p, p.with_name(p.name.replace('.example', ''))) for p in Path('config').glob('*.example*') if not p.with_name(p.name.replace('.example', '')).exists()]"
exec .venv/bin/python -m dredge --root "$PWD" "$@"
