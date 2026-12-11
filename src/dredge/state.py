"""Record sets and the small file operations the menu and the pass share.

The legacy script kept these as script-scope hashtables (``$seen``, ``$failed``,
``$skipAlways``). Here they live on :class:`~dredge.config.Runtime`, rebuilt by
:func:`update_archive_sets` / :func:`update_failed_set`.
"""

from __future__ import annotations

import contextlib
import os
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

from . import records
from .archive import load_sets
from .config import Paths, Runtime, save_setting
from .urls import Knowledge


def save_lanes(paths: Paths, value: int) -> None:
    """Write the menu's lane count back to config/dredge.conf."""
    save_setting(paths.settings, "max_downloads", str(value))


def archive_signature(path: str | Path) -> str:
    p = Path(path)
    try:
        stat = p.stat()
    except OSError:
        return ""
    return f"{stat.st_size}|{stat.st_mtime_ns}"


def update_archive_sets(runtime: Runtime, knowledge: Knowledge) -> None:
    runtime.seen, runtime.archived = load_sets(runtime.paths.archive, knowledge)
    runtime.arc_sig = archive_signature(runtime.paths.archive)
    runtime.arc_loaded = True


def update_failed_set(runtime: Runtime, knowledge: Knowledge) -> None:
    """Rebuild the known-bad sets from skip.txt, offline.txt and fail.txt."""
    paths = runtime.paths
    runtime.skip_always = records.keyed_set(records.read_lines(paths.skip), knowledge)
    failed: set[str] = set()
    for path in (paths.offline, paths.fail):
        failed |= records.keyed_set(records.read_lines(path), knowledge)
    runtime.failed = failed


def add_queue_lines(path: str | Path, urls: list[str]) -> int:
    return records.append_lines(path, urls)


def migrate_clipboard(paths: Paths) -> None:
    """Move a pre-2026-12-11 ``clip-inbox.txt`` into ``data/clipboard.txt``."""
    old = paths.state / "clip-inbox.txt"
    if not old.exists():
        return
    lines = records.read_lines(old)
    if lines:
        records.append_lines(paths.clipboard, lines)
    try:
        old.unlink()
    except OSError:
        pass


def open_in_editor(path: Path) -> None:
    """Open a file in the user's editor and wait until the editor closes.

    Notepad on Windows always exists and blocks until its window closes, which
    is exactly the "done editing" signal this flow needs; ``$EDITOR`` wins when
    it is set.
    """
    editor = os.environ.get("EDITOR")
    if sys.platform == "win32":
        argv = [editor] if editor else ["notepad.exe"]
    else:
        argv = [editor or "nano"]
    try:
        subprocess.run([*argv, str(path)], check=False)
    except OSError:
        if sys.platform == "win32":
            os.startfile(str(path))  # last resort: the association, no wait


def _ask(prompt: str) -> str:
    """``input()`` that returns "" on EOF, so a redirected run cannot crash."""
    try:
        return input(prompt)
    except EOFError:
        return ""


def edit_clipboard(
    paths: Paths,
    *,
    opener: Callable[[Path], None] | None = None,
    ask: Callable[[str], str] | None = None,
    out: Callable[[str], None] = print,
) -> int:
    """Open ``data/clipboard.txt``, then offer what it holds to the queue.

    Copied links are staged, not queued: editing the file is how a URL gets its
    subfolder (``URL<TAB>folder``), and answering "y" at the prompt is the only
    thing that moves the lines into ``queue.txt``. Returns how many moved.
    """
    migrate_clipboard(paths)
    paths.clipboard.parent.mkdir(parents=True, exist_ok=True)
    paths.clipboard.touch(exist_ok=True)
    opener = opener or open_in_editor
    ask = ask or _ask
    out(f"opening {paths.clipboard} - edit, save and close the editor to continue.")
    opener(paths.clipboard)
    lines = records.read_lines(paths.clipboard)
    if not lines:
        out("clipboard.txt is empty - nothing queued.")
        return 0
    answer = ask(f"Add {len(lines)} link(s) from clipboard.txt to queue.txt? [y/N] ")
    if answer.strip().lower() not in ("y", "yes"):
        out("left in clipboard.txt.")
        return 0
    records.append_lines(paths.queue, lines)
    records.write_lines(paths.clipboard, [])
    out(f"{len(lines)} link(s) moved to queue.txt.")
    return len(lines)


def write_clipboard_notice(paths: Paths, text: str) -> None:
    """Record the last ignored copy so the panel can show it (one short line)."""
    target = paths.clipboard_notice
    tmp = target.with_name(target.name + ".tmp")
    body = text.strip() + "\n"
    try:
        tmp.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(body, encoding="utf-8")
        os.replace(tmp, target)
    except OSError:
        # The panel was reading the notice; replace can lose that race. A plain
        # write is not atomic, but a short line is better than no message.
        with contextlib.suppress(OSError):
            tmp.unlink()
        with contextlib.suppress(OSError):
            target.write_text(body, encoding="utf-8")


def read_clipboard_notice(paths: Paths) -> tuple[int, str]:
    """The last notice and its mtime; ``(0, "")`` when there is none."""
    try:
        stamp = paths.clipboard_notice.stat().st_mtime_ns
        text = paths.clipboard_notice.read_text(encoding="utf-8").strip()
    except OSError:
        return 0, ""
    return stamp, text


def take_clipboard(path: str | Path) -> list[str]:
    """Take the clipboard file atomically (probe mode's explicit drain)."""
    p = Path(path)
    if not p.exists():
        return []
    taken = p.with_suffix(p.suffix + ".taken")
    try:
        p.replace(taken)
    except OSError:
        return []
    try:
        return records.read_lines(taken)
    finally:
        try:
            taken.unlink()
        except OSError:
            pass


def wait_for_change(
    queue: Path,
    inbox: Path | None,
    seconds: float = 0.25,
    sleep=None,
) -> None:
    """Idle wait: return only when the queue changes or a capture is waiting.

    There is no timeout: the caller prints its "waiting" line once and this
    sleeps (``seconds`` per tick) until there is something to do, so an idle
    dredge does not repeat the message every few seconds. ``sleep`` is a
    callable that waits one tick (the menu-aware sleeper in the CLI), so the
    menu key still works.
    """
    sleeper = sleep or time.sleep
    try:
        signature = queue.stat().st_mtime_ns
    except OSError:
        signature = 0
    while True:
        if inbox is not None and inbox.exists():
            return
        try:
            if queue.stat().st_mtime_ns != signature:
                return
        except OSError:
            pass
        sleeper(seconds)
