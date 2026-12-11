"""What the panel can do, as plain functions over Dredge's files.

Every action is something the console menu does too, expressed as the file
change behind it, so the panel never needs the lock or a second instance:

* add links   -> append to ``state/clip-inbox.txt`` (what a clipboard copy
                 writes; the running pass drains it, so ``queue.txt`` is never
                 rewritten by a second writer)
* pause       -> create/remove ``state/paused``
* retry failed-> move ``fail.txt`` lines into ``queue.txt``, only while paused or
                 stopped: a running pass rewrites the queue from memory and would
                 drop the lines (the race the lock exists for)

No UI toolkit is imported here.
"""

from __future__ import annotations

import contextlib
from pathlib import Path

from ..config import Paths
from ..records import append_lines, read_lines, write_lines
from . import model


class PanelError(RuntimeError):
    """An action the current state forbids (the message is shown to the user)."""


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
    """Move every failed link back into the queue; returns how many moved."""
    if not paths.paused.exists() and model.running(paths):
        raise PanelError(
            "pause Dredge before retrying: a running pass rewrites queue.txt "
            "from memory and the moved lines would be lost"
        )
    lines = read_lines(paths.fail)
    if not lines:
        return 0
    append_lines(paths.queue, lines)
    write_lines(paths.fail, [])
    return len(lines)


def retry_skipped(paths: Paths) -> int:
    """Move every skipped link back into the queue (``skip.txt`` is never retried)."""
    if not paths.paused.exists() and model.running(paths):
        raise PanelError(
            "pause Dredge before retrying: a running pass rewrites queue.txt "
            "from memory and the moved lines would be lost"
        )
    lines = read_lines(paths.skip)
    if not lines:
        return 0
    append_lines(paths.queue, lines)
    write_lines(paths.skip, [])
    return len(lines)


def reports_page(paths: Paths) -> Path | None:
    """The downloads report written by ``dredge-report``, when it exists."""
    page = paths.root / "reports" / "downloads.html"
    return page if page.exists() else None
