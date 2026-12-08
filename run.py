#!/usr/bin/env python3
"""Run Dredge straight from a checkout, installed or not.

``pip install .`` gives the ``dredge`` command (``dredge.exe`` on Windows). This
script is for a bare copy of the repository: it puts ``src/`` on the path and
calls the same entry point, so

    python run.py --root /path/to/dredge

works on Windows, macOS and Linux with nothing installed but Python 3.11+.

The runtime folder is ``--root`` if given, else ``DREDGE_ROOT``, else the
current directory; it is the one that holds ``config/``, ``data/`` and
``logs/``.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

from dredge.cli import main  # needs src/ on the path first

if __name__ == "__main__":
    raise SystemExit(main())
