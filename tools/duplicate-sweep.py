#!/usr/bin/env python3
"""Delete duplicate downloads inside dredge's folders, on every drive.

Two things count as a duplicate, and both are sent to the recycle bin:

    1. an enumerated copy - ``skip = "enumerate"`` makes gallery-dl write
       ``photo.1.jpg`` instead of overwriting ``photo.jpg``, and a run that dies
       before it records what it saved leaves those numbered copies behind. The
       name must be ``<original>.<number><ext>`` (``photo.1.jpg``) or
       ``<original>.<number>`` (``photo.jpg.1``), ``<original><ext>`` must sit
       in the same folder, and both files must have exactly the same size;
    2. the same file name and the same byte size anywhere across the scanned
       folders - a link that was downloaded twice (another URL, another pass,
       or the fallback switching drive letters) keeps its name and size, so the
       copy that is not on the default destination goes.

The size check is the safety net: a file that differs in size is a different
download, not a copy, and is left alone. Nothing is ever deleted when an
enumerated copy's original is missing. ``--verify`` also compares SHA-256, which
catches the rare case of two different files that happen to have the same size.

Every destination in ``config/dredge.conf`` is scanned (the default one first,
so its copy is the one kept), together with the same folder on each fallback
drive that is mounted. ``--folder`` scans something else instead.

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


def _safe_console() -> None:
    """A filename the console codepage cannot encode must not kill the sweep.

    The library is full of Japanese folder names and the console here runs at
    cp437/cp1252, so printing a path used to raise ``UnicodeEncodeError`` and
    end the tool before it deleted anything. Replacing the character is better
    than losing the run; ``_display`` escapes it where the name matters.
    """
    for stream in (sys.stdout, sys.stderr):
        if stream is None:
            continue
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, OSError, ValueError):
            pass


def _display(path: Path | str) -> str:
    """``path`` as text the console can print: escapes what its codepage cannot."""
    text = str(path)
    encoding = (sys.stdout.encoding if sys.stdout else None) or "ascii"
    try:
        text.encode(encoding)
    except (UnicodeEncodeError, LookupError):
        return text.encode(encoding, "backslashreplace").decode(encoding, "replace")
    return text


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


def sweep_folders(root: Path) -> list[Path]:
    """Every download folder dredge uses: each destination, on each mounted drive.

    A named destination can sit on another drive than the default one, so all of
    them are included; each is also looked up under the same relative path on
    every fallback drive, because a fallback only swaps the drive letter. The
    default destination comes first, which makes its copy the one that is kept.
    """
    settings = apply_fallback(Settings.load(Paths(root)))
    names = [settings.default_dest] + [
        name for name in settings.destinations if name != settings.default_dest
    ]
    drives = drive_letters(",".join(settings.dest_fallback))
    candidates: list[Path] = []
    for name in names:
        base = Path(settings.destinations[name].path)
        candidates.append(base)
        try:
            tail = base.relative_to(base.anchor)
        except ValueError:      # a relative path: nothing to mirror
            continue
        for drive in drives:
            candidates.append(Path(drive + "\\") / tail)

    unique: list[Path] = []
    for candidate in candidates:
        if candidate.is_dir() and candidate not in unique:
            unique.append(candidate)
    # A folder nested in another one would have its files scanned twice.
    return [
        folder for folder in unique
        if not any(other != folder and other in folder.parents for other in unique)
    ]


def find_duplicates(
    folders: list[Path], *, verify: bool, numbered_only: bool = False
) -> tuple[list[tuple[Path, Path, int]], int]:
    """``([(copy, kept_copy, size)], scanned_files)`` for everything to delete.

    Enumerated copies are matched inside their own folder; the same-name and
    same-size sweep runs across all folders at once, so a second download that
    landed on another drive is caught too.
    """
    files: list[tuple[Path, int]] = []
    scanned = 0
    for folder in folders:
        for path in folder.rglob("*"):
            if not path.is_file():
                continue
            scanned += 1
            try:
                files.append((path, path.stat().st_size))
            except OSError:
                continue
    size_of = dict(files)
    doomed: dict[Path, tuple[Path, int]] = {}

    for path, size in files:
        original = original_of(path)
        if original is None:
            continue
        if size_of.get(original) != size:
            continue            # a different download, not a copy
        if verify and digest(path) != digest(original):
            print(f"  kept   {path}  (same size as {original.name}, different content)")
            continue
        doomed[path] = (original, size)

    groups: dict[tuple[str, int], list[Path]] = {}
    if not numbered_only:
        for path, size in files:
            if path in doomed:
                continue
            groups.setdefault((path.name, size), []).append(path)
        for (name, size), paths in groups.items():
            if len(paths) < 2:
                continue
            keep = paths[0]         # the default destination is scanned first
            keep_digest = digest(keep) if verify else ""
            for path in paths[1:]:
                if verify and digest(path) != keep_digest:
                    print(f"  kept   {path}  (same name and size as {keep}, different content)")
                    continue
                doomed[path] = (keep, size)

    found = [(path, keep, size) for path, (keep, size) in doomed.items()]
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
    _safe_console()
    parser = argparse.ArgumentParser(
        description="Find duplicate downloads in dredge's download folders - "
                    "<name>.N.<ext> copies, and the same name and size on another "
                    "drive - and delete them (recycle bin unless --permanent).",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__.split("Examples:", 1)[1] if "Examples:" in __doc__ else None,
    )
    parser.add_argument(
        "--root", default=str(ROOT),
        help="dredge root holding config/ (default: the folder above this script)",
    )
    parser.add_argument(
        "--folder", action="append", default=[], metavar="PATH",
        help="folder to scan instead of the configured destinations (repeatable)",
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
    parser.add_argument(
        "--numbered-only", action="store_true",
        help="only delete <name>.1.<ext> style copies; skip the same-name sweep "
             "across folders",
    )
    parser.add_argument(
        "--quiet", action="store_true",
        help="only print the summary, not every copy found",
    )
    args = parser.parse_args(argv)

    if args.folder:
        folders = [Path(folder) for folder in args.folder]
    else:
        folders = sweep_folders(Path(args.root))
    missing = [folder for folder in folders if not folder.is_dir()]
    for folder in missing:
        print(f"  missing folder: {_display(folder)}")
    folders = [folder for folder in folders if folder.is_dir()]
    if not folders:
        print("nothing to scan.")
        return 0

    if not args.quiet:
        print("scanning:")
        for folder in folders:
            print(f"  {_display(folder)}")
    found, scanned = find_duplicates(
        folders, verify=args.verify, numbered_only=args.numbered_only
    )

    total = sum(size for _, _, size in found)
    if not args.quiet:
        for path, keep, size in found:
            # Name the kept copy in full when it lives in another folder.
            where = keep.name if keep.parent == path.parent else keep
            print(f"  copy   {_display(path)}  ==  {_display(where)}  ({human_size(size)})")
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
            print(f"  could not delete {_display(path)}: {exc}")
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
