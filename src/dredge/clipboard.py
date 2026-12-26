"""Watch the system clipboard for URLs - no daemon and no CopyQ.

On Windows the clipboard sequence number is polled (a cheap integer) and the
text is read only when it changes. Elsewhere the text is read and compared.
Only web URLs are returned, and bare domain/path links such as
``mega.nz/folder/...`` are stored with ``https://``, so passwords or random
clipboard text never reach the queue.

pyperclip uses the native Windows API; on Linux it needs xclip, xsel or
wl-clipboard installed.
"""

from __future__ import annotations

import contextlib
import ctypes
import hashlib
import re
import sys
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

from .records import append_lines, line_url, read_lines

URL_RE = re.compile(
    r"https?://[^\s<>\"']+"
    r"|(?<![\w@./-])(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+"
    r"[A-Za-z]{2,63}(?::\d+)?[/?#][^\s<>\"']*",
    re.IGNORECASE,
)
_SCHEME = re.compile(r"https?://", re.IGNORECASE)
_TRAILING = ").,;!?'\""


def extract_urls(text: str) -> list[str]:
    """All distinct URLs in a clipboard text, in order.

    Bare domain/path links (``mega.nz/folder/...``) are recognized and stored
    with ``https://``. A URL may be followed by tabs and a destination
    (``URL<TAB>folder or absolute path``); that suffix is kept, because it
    tells dredge where the files go. An empty destination before a third
    column is preserved too, so ``URL<TAB><TAB>path`` keeps ``path`` in the
    clipboard's referrer column. Any other text after the URL is ignored.
    """
    out: list[str] = []
    seen: set[str] = set()
    for line in (text or "").splitlines():
        for match in URL_RE.finditer(line):
            url = match.group(0).rstrip(_TRAILING)
            if not url:
                continue
            if not _SCHEME.match(url):
                url = "https://" + url
            if url in seen:
                continue
            rest = line[match.end():]
            spec = ""
            if rest.startswith("\t"):
                # Keep further tab-separated columns, including an empty
                # destination before a third (referrer) column.
                spec = rest[1:].rstrip().lstrip(" ")
            item = f"{url}\t{spec}" if spec else url
            seen.add(url)
            out.append(item)
    return out


def _sequence_number() -> int | None:
    if sys.platform != "win32":
        return None
    try:
        return int(ctypes.windll.user32.GetClipboardSequenceNumber())
    except Exception:  # noqa: BLE001 - platform clipboard APIs fail in many ways
        return None


def available() -> bool:
    """True when a clipboard backend can be imported."""
    try:
        import pyperclip  # noqa: F401 - availability probe
    except ImportError:
        return False
    return True


def _paste() -> str:
    try:
        import pyperclip
    except ImportError:
        return ""

    try:
        return pyperclip.paste() or ""
    except Exception:  # noqa: BLE001 - never let a closed clipboard kill the watcher
        return ""


@dataclass
class ClipboardWatcher:
    interval: float = 0.25
    # One copy can reach the clipboard more than once: the plain-text and the
    # rich-text flavour carry the same URL with different padding, so the text
    # hash differs and the URL arrives twice. Within this window a URL is the
    # same copy, not a second one.
    dedupe_seconds: float = 5.0
    _last_seq: int | None = None
    _last_hash: str = ""
    _recent: dict[str, float] = field(default_factory=dict)

    def poll(self) -> list[str]:
        """URLs copied since the previous poll (empty when nothing changed)."""
        seq = _sequence_number()
        if seq is not None:
            if seq == self._last_seq:
                return []
            self._last_seq = seq
        text = _paste()
        digest = hashlib.sha1(text.encode("utf-8", "replace")).hexdigest()
        if digest == self._last_hash:
            return []
        self._last_hash = digest
        now = time.monotonic()
        fresh: list[str] = []
        for item in extract_urls(text):
            url = item.split("\t", 1)[0]
            seen = self._recent.get(url)
            if seen is not None and now - seen < self.dedupe_seconds:
                continue
            self._recent[url] = now
            fresh.append(item)
        if len(self._recent) > 64:
            self._recent = {
                url: at for url, at in self._recent.items()
                if now - at < self.dedupe_seconds
            }
        return fresh

    def watch(self) -> Iterator[str]:
        while True:
            yield from self.poll()
            time.sleep(self.interval)


class Capture:
    """Background clipboard watcher: copies URLs into ``clipboard.txt``.

    There is one writer (this thread, append-only), so the panel can read the
    file at any time. Queuing is a separate, explicit step: the panel's Queue
    button moves a line into ``queue.txt``; nothing is downloaded because it was
    copied. ``on_added`` hears the URLs that were just written, for the console
    line that says a copy was staged. ``on_duplicate`` hears a URL the file
    already holds, so a copy that was deliberately ignored can be named instead
    of disappearing without a word.
    """

    def __init__(
        self, inbox: str | Path, interval: float = 0.25,
        on_added=None, on_duplicate=None,
        enabled: Callable[[], bool] | None = None,
    ) -> None:
        self.inbox = Path(inbox)
        self.interval = interval
        self.on_added = on_added
        self.on_duplicate = on_duplicate
        # Optional live switch: while it returns False the watcher idles
        # without reading the clipboard, so the panel can toggle monitoring
        # without restarting Dredge.
        self.enabled = enabled
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        try:
            self.inbox.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            return
        self._thread = threading.Thread(target=self._run, daemon=True, name="clipboard")
        self._thread.start()

    def _run(self) -> None:
        watcher = ClipboardWatcher(interval=self.interval)
        while not self._stop.is_set():
            if self.enabled is not None and not self.enabled():
                self._stop.wait(self.interval)
                continue
            try:
                urls = watcher.poll()
            except Exception:  # noqa: BLE001 - a clipboard fault must not kill capture
                urls = []
            if urls:
                # One copy can update the clipboard more than once, and the same
                # link may be copied again later: clipboard.txt keeps one line
                # per link, like queue.txt.
                known = {line_url(line) for line in read_lines(self.inbox)}
                unique: list[str] = []
                batch_urls: set[str] = set()
                for item in urls:
                    url = line_url(item)
                    if url and url not in batch_urls:
                        batch_urls.add(url)
                        unique.append(item)
                fresh = [item for item in unique if line_url(item) not in known]
                duplicates = [item for item in unique if line_url(item) in known]
                if fresh:
                    try:
                        append_lines(self.inbox, fresh)
                    except OSError:
                        pass
                    else:
                        if self.on_added:
                            with contextlib.suppress(Exception):
                                # a reporter fault must not stop the copy itself
                                self.on_added(fresh)
                if duplicates and self.on_duplicate:
                    with contextlib.suppress(Exception):
                        self.on_duplicate(duplicates)
            self._stop.wait(self.interval)

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2)
