#!/usr/bin/env python3
"""Delete the enumerated copies gallery-dl leaves behind, inside dredge's folders.

``skip = "enumerate"`` makes gallery-dl write ``photo.1.jpg`` instead of
overwriting ``photo.jpg``, and a run that dies before it records what it saved
leaves those numbered copies next to the originals. This finds them and sends
them to the recycle bin.

A file counts as an enumerated duplicate only when all of these hold:

    1. its name is ``<original>.<number><ext>`` (``photo.1.jpg``) or
       ``<original>.<number>`` (``photo.jpg.1``)
    2. ``<original><ext>`` sits in the same folder
    3. both files have exactly the same size

The size check is the safety net: a numbered file that differs in size is a
different download, not a copy, and is left alone. Nothing is ever deleted when
its original is missing. ``--verify`` also compares SHA-256, which catches the
rare case of two different files that happen to have the same size.

Only dredge's own download folders are scanned: the default destination from
``config/dredge.conf`` and its folder on each fallback drive that is mounted.
``--folder`` scans something else instead.

The delete is undoable: ``send2trash`` when it is installed, otherwise the
Windows shell's recycle-bin delete (no extra package needed). On a platform
without either, the file is deleted for good - ``--permanent`` asks for that
everywhere.

Examples:
    py tools\\duplicate-sweep.py              # list what it would delete
    py tools\\duplicate-sweep.py --apply      # delete them (recycle bin)
    py tools\\duplicate-sweep.py --apply --verify
    py tools\\duplicate-sweep.py --folder G:\\downloads\\bluethebone
"""

from __future__ import annotations

import argparse
import ctypes
import hashlib
import re
import sys
from pathlib import Path

from dredge.config import Paths, Settings
from dredge.destinations import apply_fallback, drive_letters

ROOT = Path(__file__).resolve().parent.parent

# ``<original>.<number><ext>``: the counter gallery-dl puts before the extension
# (``photo.1.jpg``), and the shape that appends it after (``photo.jpg.1``).
_ENUMERATED = re.compile(r"^(?P<base>.+?)\.(?P<count>\d+)(?P<ext>\.[^.]+)?$")


def human_size(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TB"


def original_of(path: Path) -> Path | None:
    """The file an enumerated copy was made from, ``None`` when it is not one."""
    match = _ENUMERATED.match(path.name)
    if match is None:
        return None
    base = match.group("base")
    if not base or base.startswith("."):
        return None                 # a hidden name is not an enumerated copy
    return path.with_name(base + (match.group("ext") or ""))


def digest(path: Path) -> str:
    sha = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            sha.update(chunk)
    return sha.hexdigest()


def default_folders(root: Path) -> list[Path]:
    """The default destination and its folder on each fallback drive that exists."""
    settings = apply_fallback(Settings.load(Paths(root)))
    base = Path(settings.destinations[settings.default_dest].path)
    tail = base.relative_to(base.anchor)
    found = [base]
    for drive in drive_letters(",".join(settings.dest_fallback)):
        found.append(Path(drive + "\\") / tail)
    unique: list[Path] = []
    for candidate in found:
        if candidate.is_dir() and candidate not in unique:
            unique.append(candidate)
    return unique


def find_duplicates(
    folders: list[Path], *, verify: bool
) -> tuple[list[tuple[Path, Path, int]], int]:
    """``([(copy, original, size)], scanned_files)`` for every enumerated copy."""
    found: list[tuple[Path, Path, int]] = []
    scanned = 0
    for folder in folders:
        for path in folder.rglob("*"):
            if not path.is_file():
                continue
            scanned += 1
            original = original_of(path)
            if original is None or not original.is_file():
                continue
            size = path.stat().st_size
            if original.stat().st_size != size:
                continue            # a different download, not a copy
            if verify and digest(path) != digest(original):
                print(f"  kept   {path}  (same size as {original.name}, different content)")
                continue
            found.append((path, original, size))
    return found, scanned


def _windows_recycle(path: Path) -> bool:
    """Send ``path`` to the recycle bin through the shell (undoable, no package)."""

    class SHFILEOPSTRUCTW(ctypes.Structure):
        _fields_ = [
            ("hwnd", ctypes.c_void_p),
            ("wFunc", ctypes.c_uint),
            ("pFrom", ctypes.c_wchar_p),
            ("pTo", ctypes.c_wchar_p),
            ("fFlags", ctypes.c_uint16),
            ("fAnyOperationsAborted", ctypes.c_int),
            ("hNameMappings", ctypes.c_void_p),
            ("lpszProgressTitle", ctypes.c_wchar_p),
        ]

    FO_DELETE = 3
    FOF_SILENT = 0x0004
    FOF_NOCONFIRMATION = 0x0010
    FOF_ALLOWUNDO = 0x0040
    FOF_NOERRORUI = 0x0400
    operation = SHFILEOPSTRUCTW()
    operation.wFunc = FO_DELETE
    operation.pFrom = str(path) + "\0\0"        # double-null terminated list
    operation.fFlags = FOF_ALLOWUNDO | FOF_NOCONFIRMATION | FOF_SILENT | FOF_NOERRORUI
    try:
        result = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(operation))
    except OSError:
        return False
    return result == 0 and not operation.fAnyOperationsAborted


def delete(path: Path, *, permanent: bool) -> str:
    """Delete one file; returns how it went, for the summary."""
    if permanent:
        path.unlink()
        return "permanently"
    try:
        from send2trash import send2trash
    except ImportError:
        pass
    else:
        send2trash(str(path))
        return "to the recycle bin"
    if sys.platform == "win32" and _windows_recycle(path):
        return "to the recycle bin"
    path.unlink()
    return "permanently (no recycle bin on this platform)"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Find <name>.N.<ext> copies in dredge's download folders and "
                    "delete them (recycle bin unless --permanent).",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__.split("Examples:", 1)[1] if "Examples:" in __doc__ else None,
    )
    parser.add_argument(
        "--root", default=str(ROOT),
        help="dredge root holding config/ (default: the folder above this script)",
    )
    parser.add_argument(
        "--folder", action="append", default=[], metavar="PATH",
        help="folder to scan instead of the default destination (repeatable)",
    )
    parser.add_argument(
        "--apply", action="store_true",
        help="delete the duplicates; without it they are only listed",
    )
    parser.add_argument(
        "--permanent", action="store_true",
        help="delete for good instead of moving to the recycle bin",
    )
    parser.add_argument(
        "--verify", action="store_true",
        help="compare SHA-256 before deleting (slower; catches a same-size file "
             "that is not a copy)",
    )
    args = parser.parse_args(argv)

    if args.folder:
        folders = [Path(folder) for folder in args.folder]
    else:
        folders = default_folders(Path(args.root))
    missing = [folder for folder in folders if not folder.is_dir()]
    for folder in missing:
        print(f"  missing folder: {folder}")
    folders = [folder for folder in folders if folder.is_dir()]
    if not folders:
        print("nothing to scan.")
        return 0

    print("scanning:")
    for folder in folders:
        print(f"  {folder}")
    found, scanned = find_duplicates(folders, verify=args.verify)

    total = sum(size for _, _, size in found)
    for path, original, size in found:
        print(f"  copy   {path}  ==  {original.name}  ({human_size(size)})")
    print(
        f"{scanned} file(s) scanned in {len(folders)} folder(s) - "
        f"{len(found)} duplicate(s), {human_size(total)}."
    )
    if not found:
        return 0
    if not args.apply:
        print("nothing deleted (add --apply to delete them).")
        return 0

    failed = 0
    how: dict[str, int] = {}
    for path, _, _ in found:
        try:
            outcome = delete(path, permanent=args.permanent)
        except OSError as exc:
            failed += 1
            print(f"  could not delete {path}: {exc}")
            continue
        how[outcome] = how.get(outcome, 0) + 1
    for outcome, count in sorted(how.items()):
        print(f"deleted {count} file(s) {outcome}.")
    if failed:
        print(f"{failed} file(s) could not be deleted.")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
