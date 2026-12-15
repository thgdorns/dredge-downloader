"""What the panel can do, as plain functions over Dredge's files.

Every action is something the console menu does too, expressed as the file
change behind it, so the panel never needs the lock for the data edits:

* add links   -> append to ``data/clipboard.txt`` (a copied URL lands there too;
                 nothing downloads until the Clipboard tab's Queue button moves
                 the line into ``queue.txt``)
* pause       -> create/remove ``state/paused``
* retry failed-> move ``fail.txt`` lines into ``queue.txt``, only while paused or
                 stopped: a running pass rewrites the queue from memory and would
                 drop the lines (the race the lock exists for)
* retry one   -> the same move for a single line
* skip one    -> move a single queue/failed line into ``later.txt`` (parked)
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
import tempfile
import time
from pathlib import Path

from ..archive import load_sets
from ..config import Paths
from ..records import (
    append_lines,
    clipboard_queue_line,
    read_lines,
    remove_lines,
    write_lines,
)
from ..urls import Knowledge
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
    """Refuse a queue removal while a pass dispatches from its memory.

    Appends are fine (the pass adopts them); taking a queued line out is not,
    because the pass still holds the link in its pending list and would start it
    anyway, then rewrite the queue. Record files (fail/skip/offline) do not have
    that problem: the engine only appends to them, and the writer lock keeps the
    removal and an append from losing each other.
    """
    if not paths.paused.exists() and model.running(paths):
        raise PanelError(
            "pause Dredge first: a running pass still holds this queued link in "
            "memory and would start it anyway"
        )


def _take(path: Path, line: str) -> bool:
    """Remove one exact line from a record file; ``False`` when it is not there."""
    return remove_lines(path, [line])


def add_links(paths: Paths, text: str) -> int:
    """Stage the http(s) lines of ``text`` in the clipboard file, without repeats."""
    existing = set(read_lines(paths.clipboard))
    urls: list[str] = []
    for line in text.replace("\r\n", "\n").splitlines():
        url = line.strip()
        if (
            url
            and url.lower().startswith(("http://", "https://"))
            and url not in existing
            and url not in urls
        ):
            urls.append(url)
    return append_lines(paths.clipboard, urls)


def queue_clipboard(paths: Paths, line: str) -> str:
    """Move one staged line into ``queue.txt``.

    A scanned line's third column (the referrer) is dropped here: queue.txt
    carries only ``URL<TAB>folder``. Returns ``"queued"``, ``"already queued"``
    (queue.txt already holds the queued form, so nothing is moved) or
    ``"missing"`` (it left the clipboard file). Appending is adopted by a
    running pass, so this works without pausing.
    """
    target = clipboard_queue_line(line)
    if target in read_lines(paths.queue):
        return "already queued"
    if not _take(paths.clipboard, line):
        return "missing"
    append_lines(paths.queue, [target])
    return "queued"


def delete_clipboard(paths: Paths, line: str) -> bool:
    """Drop one staged line without queueing it."""
    return _take(paths.clipboard, line)


def queue_all_clipboard(paths: Paths) -> tuple[int, int]:
    """Move every staged line into ``queue.txt``; returns ``(moved, skipped)``.

    A line already in queue.txt, or a second copy of one earlier in the
    clipboard file, is skipped instead of appended again: queue.txt keeps one
    line per queued link, and the engine would drop the duplicate later anyway.
    Two scanned lines that differ only by referrer become one queue line.
    """
    lines = read_lines(paths.clipboard)
    if not lines:
        return 0, 0
    known = set(read_lines(paths.queue))
    moved: list[str] = []
    skipped = 0
    for line in lines:
        target = clipboard_queue_line(line)
        if target in known:
            skipped += 1
            continue
        known.add(target)
        moved.append(target)
    if moved:
        append_lines(paths.queue, moved)
    remove_lines(paths.clipboard, lines)
    return len(moved), skipped


def delete_all_clipboard(paths: Paths) -> int:
    """Clear the clipboard file without queueing anything."""
    lines = read_lines(paths.clipboard)
    if not lines:
        return 0
    remove_lines(paths.clipboard, lines)
    return len(lines)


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
    remove_lines(paths.fail, lines)
    return len(lines)


def retry_skipped(paths: Paths) -> int:
    """Move skipped links back into the queue; partial posts stay parked.

    A URL already recorded in downloads.tsv is an incomplete/partial post (its
    later.txt line is the marker): queued for retry with skip=true, kept in
    later.txt until the retry completes. Unrecorded parked links leave later.txt
    as before.
    """
    lines = read_lines(paths.skip)
    if not lines:
        return 0
    try:
        knowledge = Knowledge.load(paths.config)
        seen, _archived = load_sets(paths.archive, knowledge)
    except OSError:
        knowledge = None
        seen = set()
    keep: list[str] = []
    if knowledge is not None:
        for line in lines:
            url = line.partition("\t")[0].strip()
            keys = knowledge.keys(url)
            ident = knowledge.seen_id(keys[0]) if keys else ""
            if (
                url in seen
                or any(key in seen for key in keys)
                or bool(ident and ident in seen)
            ):
                keep.append(line)
    append_lines(paths.queue, lines)
    kept = set(keep)
    remove_lines(paths.skip, [line for line in lines if line not in kept])
    return len(lines)


def skip_all_failed(paths: Paths) -> int:
    """Move every failed link into ``later.txt`` (parked); returns the count.

    A link already in later.txt is not appended again. Removing the moved lines
    (not clearing the file) keeps a failure the engine appends concurrently.
    """
    lines = read_lines(paths.fail)
    if not lines:
        return 0
    known = set(read_lines(paths.skip))
    fresh = [line for line in lines if line not in known]
    if fresh:
        append_lines(paths.skip, fresh)
    remove_lines(paths.fail, lines)
    return len(lines)


def delete_all_failed(paths: Paths) -> int:
    """Clear fail.txt without recording the links; returns the count."""
    lines = read_lines(paths.fail)
    if not lines:
        return 0
    write_lines(paths.fail, [])
    return len(lines)


def delete_all_skipped(paths: Paths) -> int:
    """Clear later.txt without queueing anything; returns the count."""
    lines = read_lines(paths.skip)
    if not lines:
        return 0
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
    """Drop a single line from a record file without recording it anywhere.

    Only a queued link needs the pause guard; fail/skip/offline are append-only
    for the engine and the writer lock makes the removal safe live.
    """
    if source == paths.queue:
        _guard(paths)
    return _take(source, line)


def skip_one(paths: Paths, line: str) -> bool:
    """Move a single queue or failed line into ``later.txt`` (parked).

    A queued link is the one case the pass dispatches from memory, so it keeps
    the pause guard; a failed line can be skipped live.
    """
    if line in read_lines(paths.queue):
        _guard(paths)
    if not (_take(paths.queue, line) or _take(paths.fail, line)):
        return False
    append_lines(paths.skip, [line])
    return True


def reports_page(paths: Paths) -> Path | None:
    """The downloads report written by ``dredge-report``, when it exists."""
    page = paths.root / "reports" / "downloads.html"
    return page if page.exists() else None


# -- dead MEGA links -------------------------------------------------------


def _mega_probe(tool: str, url: str, timeout: float) -> str:
    """``offline`` / ``alive`` / ``unknown`` for one MEGA link.

    A live link starts writing ``.megatmp.<id>`` at once, so a timeout with that
    file present means alive. A dead one answers immediately: MEGA returns
    ``EBLOCKED`` for a removed or blocked file (measured: links that download
    from the same IP are unaffected), and ``ENOENT`` for a name that is gone.
    """
    with tempfile.TemporaryDirectory() as tmp:
        try:
            done = subprocess.run(
                [tool, "dl", "--path", tmp, "--no-ask-password", "--ignore-config-file",
                 "--no-progress", "--limit-speed", "32", url],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=timeout, creationflags=_NO_WINDOW, check=False,
            )
        except (subprocess.TimeoutExpired, OSError):
            try:
                started = any(Path(tmp).iterdir())
            except OSError:
                started = False
            return "alive" if started else "unknown"
        text = f"{done.stderr or ''}\n{done.stdout or ''}".lower()
        if "eblocked" in text or "enoent" in text or "not found" in text:
            return "offline"
        return "alive" if done.returncode == 0 else "unknown"


def probe_mega_offline(
    paths: Paths, tool: str, timeout: float = 20.0,
) -> tuple[int, int]:
    """Move failed mega.nz links that MEGA says are dead into ``offline.txt``.

    Returns ``(checked, moved)``. Only the failed list is touched: a link that
    still downloads is left for a retry.
    """
    lines = read_lines(paths.fail)
    mega = [line for line in lines if "mega.nz/" in line]
    dead: list[str] = []
    for line in mega:
        url = line.partition("\t")[0].strip()
        if _mega_probe(tool, url, timeout) == "offline":
            dead.append(line)
    if dead:
        keep = [line for line in lines if line not in dead]
        append_lines(paths.offline, dead)
        write_lines(paths.fail, keep)
    return len(mega), len(dead)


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
