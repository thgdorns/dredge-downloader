"""The plain-text records: queue, fail, offline, skip.

All of them share one format: one URL per line, blank lines and ``#`` comments
ignored, a UTF-8 BOM tolerated (``.strip()`` does not remove U+FEFF).
"""

from __future__ import annotations

import contextlib
import os
import sys
import threading
from collections.abc import Callable, Iterable
from pathlib import Path

from .urls import Knowledge

_UTF8 = "utf-8"
_THREAD_LOCK = threading.RLock()


@contextlib.contextmanager
def _locked(path: Path):
    """Serialize writers to one record file across threads and processes.

    The lock is a sibling ``.lock`` file holding one byte. Both the engine's
    appends and the panel's removals take it, so a removal cannot rewrite the
    file between an append's read and write and lose that line. ``msvcrt``
    locks are per process, hence the thread lock around them.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = path.with_name(path.name + ".lock")
    with _THREAD_LOCK:
        handle = lock.open("a+b")
        try:
            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"\0")
                handle.flush()
            handle.seek(0)
            if sys.platform == "win32":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                handle.seek(0)
                if sys.platform == "win32":
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()


def read_lines(path: str | Path) -> list[str]:
    p = Path(path)
    if not p.exists():
        return []
    out: list[str] = []
    for line in p.read_text(encoding="utf-8-sig", errors="replace").splitlines():
        text = line.strip().lstrip("\ufeff").strip()
        if text and not text.startswith("#"):
            out.append(text)
    return out


def split_fields(line: str) -> tuple[str, str, str]:
    """``(url, destination, extra)`` from a tab-separated record line.

    A queue line has two fields; the clipboard's scanned links carry a third
    one, the referrer, which stops at the clipboard. Missing fields are ``""``
    and every field is stripped.
    """
    parts = line.split("\t")
    url = parts[0].strip()
    destination = parts[1].strip() if len(parts) > 1 else ""
    extra = parts[2].strip() if len(parts) > 2 else ""
    return url, destination, extra


def line_url(line: str) -> str:
    """The URL part of a record line, without destination/referrer columns."""
    return line.partition("\t")[0].strip()


def clipboard_queue_line(line: str) -> str:
    """The ``URL<TAB>destination`` form ``queue.txt`` accepts.

    The clipboard's third column (the referrer) is context for the person
    reviewing the list; a queued download only needs the URL and its folder.
    """
    url, destination, _ = split_fields(line)
    return f"{url}\t{destination}" if destination else url


def _write_unlocked(path: Path, text: str) -> None:
    """Write ``text`` to a sibling temp and replace; the caller holds the lock."""
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.write_text(text, encoding=_UTF8, newline="")
        os.replace(tmp, path)
    except OSError:
        path.write_text(text, encoding=_UTF8, newline="")
        with contextlib.suppress(OSError):
            tmp.unlink()


def write_lines(path: str | Path, lines: Iterable[str]) -> None:
    """Rewrite a record file as CRLF, UTF-8 without BOM (the legacy format).

    Written to a sibling ``.tmp`` and replaced, so a kill in the middle of a
    rewrite cannot leave a truncated queue. When the replace fails (an editor
    holding the file open without delete sharing), the old in-place write is the
    fallback. The writer lock serializes this with appends and removals.
    """
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    text = "".join(line + "\r\n" for line in lines)
    with _locked(p):
        _write_unlocked(p, text)


def append_lines(path: str | Path, lines: Iterable[str]) -> int:
    """Append non-blank lines; returns how many were written."""
    keep = [line for line in lines if line.strip()]
    if not keep:
        return 0
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with _locked(p), p.open("a", encoding=_UTF8, newline="") as fh:
        for line in keep:
            fh.write(line.strip() + "\r\n")
    return len(keep)


def append_unique_lines(path: str | Path, lines: Iterable[str]) -> int:
    """Append only lines the file does not already hold; returns the count.

    The read and the append happen under the writer lock, so two workers that
    finish at the same time cannot both add the same URL.
    """
    keep = list(dict.fromkeys(
        line.strip() for line in lines if line.strip()
    ))
    if not keep:
        return 0
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with _locked(p):
        existing = set(read_lines(p))
        fresh = [line for line in keep if line not in existing]
        if fresh:
            with p.open("a", encoding=_UTF8, newline="") as fh:
                for line in fresh:
                    fh.write(line + "\r\n")
    return len(fresh)


def append_unique_url_lines(path: str | Path, lines: Iterable[str]) -> int:
    """Append lines whose URL the file does not already hold; returns the count.

    Duplicate checks use the URL column only: the same link with a different
    folder or referrer is still one link.
    """
    keep: list[str] = []
    batch: set[str] = set()
    for line in lines:
        text = line.strip()
        url = line_url(text)
        if not url or url in batch:
            continue
        batch.add(url)
        keep.append(text)
    if not keep:
        return 0
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with _locked(p):
        existing = {line_url(line) for line in read_lines(p)}
        fresh = [line for line in keep if line_url(line) not in existing]
        if fresh:
            with p.open("a", encoding=_UTF8, newline="") as fh:
                for line in fresh:
                    fh.write(line + "\r\n")
    return len(fresh)


def remove_lines(path: str | Path, lines: Iterable[str]) -> bool:
    """Remove exact lines under the writer lock; ``False`` if none were there.

    Reads and rewrites while holding the same lock the engine's appends use, so
    a line appended concurrently is kept rather than overwritten.
    """
    p = Path(path)
    wanted = {line.strip() for line in lines if line.strip()}
    if not wanted:
        return False
    with _locked(p):
        if not p.exists():
            return False
        current = read_lines(p)
        kept = [line for line in current if line not in wanted]
        if len(kept) == len(current):
            return False
        _write_unlocked(p, "".join(line + "\r\n" for line in kept))
        return True


def replace_line(path: str | Path, old_line: str, new_line: str) -> bool:
    """Replace one exact line under the writer lock; ``False`` when absent.

    Reads and rewrites while holding the same lock the engine's appends use, so
    a line appended concurrently is kept rather than overwritten. Tabs are
    allowed in ``new_line`` (the destination/folder column); line breaks and an
    empty result are refused.
    """
    p = Path(path)
    old = old_line.strip()
    new = new_line.strip()
    if not old or not new or "\r" in new or "\n" in new:
        return False
    with _locked(p):
        if not p.exists():
            return False
        current = read_lines(p)
        try:
            index = current.index(old)
        except ValueError:
            return False
        if current[index] != new:
            current[index] = new
            _write_unlocked(p, "".join(line + "\r\n" for line in current))
        return True


def sort_lines(
    path: str | Path, *, key: Callable[[str], object] | None = None
) -> int:
    """Sort a record file in place under the writer lock.

    The read, sort and rewrite happen under one lock, so a line appended by
    clipboard capture while the sort runs waits for the lock and is kept.
    Returns the number of lines in the file after sorting.
    """
    p = Path(path)
    with _locked(p):
        if not p.exists():
            return 0
        current = read_lines(p)
        ordered = sorted(current, key=key)
        if ordered != current:
            _write_unlocked(p, "".join(line + "\r\n" for line in ordered))
        return len(ordered)


def load_set(path: str | Path) -> set[str]:
    return set(read_lines(path))


def line_keys(url: str, knowledge: Knowledge) -> set[str]:
    """Keys a URL is matched by: the line, its canonical form and its site id."""
    keys = {url}
    c = knowledge.canon(url)
    if not c:
        return keys
    keys.update(knowledge.keys(url))
    ident = knowledge.seen_id(c)
    if ident:
        keys.add(ident)
    return keys


def keyed_set(lines: Iterable[str], knowledge: Knowledge) -> set[str]:
    """Keys a URL is matched by: the line itself, its canonical form, its id.

    The legacy skip-set: a raw line matches itself, any URL shape of the same
    item matches the canonical form, and a site with an ``id=`` rule also matches
    every other URL shape that carries the same id.
    """
    keys: set[str] = set()
    for line in lines:
        text = line.strip().lstrip("\ufeff").strip()
        if not text or text.startswith("#"):
            continue
        # a queue line may carry a destination after a tab; it is not part of
        # what the item is
        url = text.partition("\t")[0].strip()
        if not url:
            continue
        keys.update(line_keys(url, knowledge))
    return keys
