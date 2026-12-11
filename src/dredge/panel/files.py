"""basename -> path over the destination roots, for the panel's file links.

The run log names a file but not the folder it landed in (the layout adds a
creator folder, and a queue line can carry its own folder), so the panel keeps
an index of what is actually on disk. It is built in a background thread at
startup and refreshed periodically; a lookup for a name that is not there is
simply left as text.
"""

from __future__ import annotations

import threading
from pathlib import Path


class NameIndex:
    """Case-insensitive basename index over one or more roots."""

    def __init__(self, roots: list[Path]) -> None:
        self._roots = [root for root in roots if root.exists()]
        self._map: dict[str, Path] = {}
        self._lock = threading.Lock()

    def rebuild(self) -> int:
        found: dict[str, Path] = {}
        for root in self._roots:
            for path in root.rglob("*"):
                if path.is_file():
                    found.setdefault(path.name.lower(), path)
        with self._lock:
            self._map = found
        return len(found)

    def find(self, name: str) -> Path | None:
        key = name.strip().lower()
        if not key:
            return None
        with self._lock:
            return self._map.get(key)

    def __len__(self) -> int:
        with self._lock:
            return len(self._map)
