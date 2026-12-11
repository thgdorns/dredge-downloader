"""What the panel can do, as plain functions over Dredge's files.

Every action is something the console menu does too, expressed as the file
change behind it, so the panel never needs the lock for the data edits:

* add links   -> append to ``state/clip-inbox.txt`` (what a clipboard copy
                 writes; the running pass drains it, so ``queue.txt`` is never
                 rewritten by a second writer)
* pause       -> create/remove ``state/paused``
* retry failed-> move ``fail.txt`` lines into ``queue.txt``, only while paused or
                 stopped: a running pass rewrites the queue from memory and would
                 drop the lines (the race the lock exists for)
* retry one   -> the same move for a single line
* skip one    -> move a single queue/failed line into ``skip.txt`` (never retried)
* start/stop  -> the engine process itself: spawn ``start-dredge.cmd``, or pause
                 it, wait for the extractors, then kill it (the user asked for a
                 hard stop; Dredge's job object takes any child with it)

No UI toolkit is imported here.
"""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from ..config import Paths
from ..records import append_lines, read_lines, write_lines
from . import model

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_NEW_CONSOLE = getattr(subprocess, "CREATE_NEW_CONSOLE", 0)
# The engines Dredge spawns. While one runs, a lane is still writing.
_EXTRACTORS = {
    "yt-dlp.exe", "gallery-dl.exe", "megatools.exe", "megadl.exe", "mdrs.exe",
}
_LANE_QUIET_SECONDS = 15.0


class PanelError(RuntimeError):
    """An action the current state forbids (the message is shown to the user)."""


def _guard(paths: Paths) -> None:
    """Refuse a *removal* while a pass would rewrite the file from memory.

    Appends are fine (the pass adopts them); taking a line out is not, because
    the pass still holds the link and would put it back at the next rewrite.
    """
    if not paths.paused.exists() and model.running(paths):
        raise PanelError(
            "pause Dredge first: a running pass still holds this link in memory "
            "and would put it back when it rewrites queue.txt"
        )


def _take(path: Path, line: str) -> bool:
    """Remove one exact line from a record file; ``False`` when it is not there."""
    lines = read_lines(path)
    if line not in lines:
        return False
    lines.remove(line)
    write_lines(path, lines)
    return True


def add_links(paths: Paths, text: str) -> int:
    """Queue the http(s) lines of ``text`` through the clipboard inbox."""
    urls: list[str] = []
    for line in text.replace("\r\n", "\n").splitlines():
        url = line.strip()
        if url and url.lower().startswith(("http://", "https://")) and url not in urls:
            urls.append(url)
    return append_lines(paths.clip_inbox, urls)


def set_paused(paths: Paths, paused: bool) -> None:
    """Pause or resume.

    Pausing does not kill a running lane; it stops new lanes from starting. The
    rows of downloads that just finished stay in ``lane*.archive`` until the next
    pass folds them, which the console menu forces with a flush - the panel does
    not need to, because nothing is lost by waiting.
    """
    if paused:
        paths.paused.parent.mkdir(parents=True, exist_ok=True)
        paths.paused.touch()
        return
    with contextlib.suppress(OSError):
        paths.paused.unlink()


def retry_failed(paths: Paths) -> int:
    """Move every failed link back into the queue; returns how many moved.

    Safe while a pass runs: the engine adopts URLs written to ``queue.txt``
    mid-pass (``_catch_up_queue``), which is exactly what the console menu's
    retry does. Only removals have to wait for a pause.
    """
    lines = read_lines(paths.fail)
    if not lines:
        return 0
    append_lines(paths.queue, lines)
    write_lines(paths.fail, [])
    return len(lines)


def retry_skipped(paths: Paths) -> int:
    """Move every skipped link back into the queue (``skip.txt`` is never retried)."""
    lines = read_lines(paths.skip)
    if not lines:
        return 0
    append_lines(paths.queue, lines)
    write_lines(paths.skip, [])
    return len(lines)


def retry_line(paths: Paths, source: Path, line: str) -> bool:
    """Move a single line from ``source`` back into the queue.

    Works while a pass runs: appending is adopted, so the link downloads in this
    pass or the next without pausing anything.
    """
    if not _take(source, line):
        return False
    append_lines(paths.queue, [line])
    return True


def retry_one(paths: Paths, line: str) -> bool:
    """Move a single failed line back into the queue."""
    return retry_line(paths, paths.fail, line)


def delete_line(paths: Paths, source: Path, line: str) -> bool:
    """Drop a single line from a record file without recording it anywhere."""
    _guard(paths)
    return _take(source, line)


def skip_one(paths: Paths, line: str) -> bool:
    """Move a single queue or failed line into ``skip.txt`` (never retried)."""
    _guard(paths)
    if not (_take(paths.queue, line) or _take(paths.fail, line)):
        return False
    append_lines(paths.skip, [line])
    return True


def reports_page(paths: Paths) -> Path | None:
    """The downloads report written by ``dredge-report``, when it exists."""
    page = paths.root / "reports" / "downloads.html"
    return page if page.exists() else None


# -- the engine process ----------------------------------------------------


def _extractors_running() -> int:
    """How many of Dredge's child engines are alive (tasklist; 0 when unknown)."""
    if sys.platform != "win32":
        return 0
    try:
        done = subprocess.run(
            ["tasklist", "/FO", "CSV", "/NH"],
            capture_output=True, text=True, timeout=15,
            creationflags=_NO_WINDOW, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return 0
    count = 0
    for line in (done.stdout or "").splitlines():
        name = line.split('","')[0].strip('"').lower()
        if name in _EXTRACTORS:
            count += 1
    return count


def _lane_writing(paths: Paths, seconds: float = _LANE_QUIET_SECONDS) -> bool:
    """Whether a lane log changed recently (an engine we cannot see by name)."""
    cutoff = time.time() - seconds
    for slot in model.lane_slots(paths):
        try:
            if paths.lane_log(slot).stat().st_mtime >= cutoff:
                return True
        except OSError:
            continue
    return False


def _terminate(pid: str) -> None:
    """Kill the engine process (hard stop). Its job object kills any child left."""
    if sys.platform == "win32":
        subprocess.run(
            ["taskkill", "/PID", pid, "/F"],
            capture_output=True, text=True, timeout=30,
            creationflags=_NO_WINDOW, check=False,
        )
        return
    os.kill(int(pid), signal.SIGTERM)


def start_engine(paths: Paths, wait_seconds: float = 20.0) -> int:
    """Start Dredge the way the shortcut does; returns its pid."""
    if model.running(paths):
        raise PanelError("Dredge is already running")
    launcher = paths.root / "start-dredge.cmd"
    argv = (
        ["cmd.exe", "/c", str(launcher)] if launcher.exists()
        else ["dredge", "--root", str(paths.root)]
    )
    subprocess.Popen(
        argv, cwd=str(paths.root), creationflags=_NEW_CONSOLE, close_fds=True,
    )
    deadline = time.monotonic() + wait_seconds
    while time.monotonic() < deadline:
        if model.running(paths):
            return int(model.lock_pid(paths) or 0)
        time.sleep(0.5)
    raise PanelError("Dredge started but its lock never appeared - check its window")


def stop_engine(paths: Paths, timeout: float = 5.0, poll: float = 0.5) -> str:
    """Pause, give the extractors a few seconds, then kill the engine (hard stop).

    The pause first stops new lanes and lets a finishing lane flush its archive
    row; five seconds is the grace, not a guarantee. A kill mid-download is safe
    for the files (``.part`` stays and resumes) and for ``downloads.tsv`` (the
    fold replaces it atomically), which is why the panel offers this at all.

    A pause that was only the stopping mechanism is removed afterwards, so the
    next start downloads; a pause the user had set before closing is kept.
    """
    if not model.running(paths):
        return "not running"
    was_paused = paths.paused.exists()
    set_paused(paths, True)
    deadline = time.monotonic() + timeout
    timed_out = True
    while time.monotonic() < deadline:
        if _extractors_running() == 0 and not _lane_writing(paths):
            timed_out = False
            break
        time.sleep(poll)
    pid = model.lock_pid(paths)
    if not pid:
        return "not running"
    _terminate(pid)
    if not was_paused:
        set_paused(paths, False)
    if timed_out:
        return "stopped after the timeout (an engine was still running)"
    return "stopped"
