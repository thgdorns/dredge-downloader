"""Send files to the desktop's recycle bin / trash. Never delete outright.

The automatic sidecar scan removes files a download wrote, so a mistaken scan
must stay recoverable. Windows uses ``SHFileOperationW`` with
``FOF_ALLOWUNDO``; POSIX prefers ``gio trash`` or ``trash-put``. When neither
exists the files are left in place, just like the standalone URL scan does.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path


def _recycle_windows(paths: list[Path]) -> tuple[int, list[str]]:
    """SHFileOperation with FOF_ALLOWUNDO: the Recycle Bin, never a cold delete."""
    import ctypes
    from ctypes import wintypes

    class SHFILEOPSTRUCTW(ctypes.Structure):
        _fields_ = [
            ("hwnd", wintypes.HWND),
            ("wFunc", wintypes.UINT),
            ("pFrom", wintypes.LPCWSTR),
            ("pTo", wintypes.LPCWSTR),
            ("fFlags", ctypes.c_uint16),          # FILEOP_FLAGS is a WORD
            ("fAnyOperationsAborted", wintypes.BOOL),
            ("hNameMappings", ctypes.c_void_p),
            ("lpszProgressTitle", wintypes.LPCWSTR),
        ]

    FO_DELETE = 3
    FOF_SILENT = 0x0004
    FOF_NOCONFIRMATION = 0x0010
    FOF_ALLOWUNDO = 0x0040
    FOF_NOERRORUI = 0x0400
    flags = FOF_ALLOWUNDO | FOF_NOCONFIRMATION | FOF_SILENT | FOF_NOERRORUI

    done = 0
    failed: list[str] = []
    for start in range(0, len(paths), 200):
        chunk = paths[start:start + 200]
        listing = "\0".join(str(p) for p in chunk) + "\0\0"
        source = ctypes.create_unicode_buffer(listing)
        op = SHFILEOPSTRUCTW(
            None, FO_DELETE, ctypes.cast(source, wintypes.LPCWSTR), None,
            flags, False, None, None,
        )
        code = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
        if code == 0 and not op.fAnyOperationsAborted:
            done += len(chunk)
        else:
            failed.extend(str(p) for p in chunk)
    return done, failed


def _recycle_posix(paths: list[Path]) -> tuple[int, list[str]]:
    """``gio trash`` (GNOME/KDE) or ``trash-put``; nothing when neither exists."""
    tool = None
    for name in ("gio", "trash-put"):
        if shutil.which(name):
            tool = name
            break
    if tool is None:
        return 0, [str(p) for p in paths]

    done = 0
    failed: list[str] = []
    for path in paths:
        argv = (
            ["gio", "trash", "--", str(path)] if tool == "gio"
            else ["trash-put", "--", str(path)]
        )
        try:
            subprocess.run(argv, check=False, capture_output=True)
        except OSError:
            pass
        if path.exists():
            failed.append(str(path))
        else:
            done += 1
    return done, failed


def recycle(paths: list[Path]) -> tuple[int, list[str]]:
    """Send files to the recycle bin / trash; returns ``(done, failed)``."""
    if not paths:
        return 0, []
    if sys.platform == "win32":
        return _recycle_windows(paths)
    return _recycle_posix(paths)
