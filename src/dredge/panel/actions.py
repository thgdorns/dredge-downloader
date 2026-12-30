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
* mark done   -> move a single queue/fail/later/offline line into
                 ``downloads.tsv`` as a user-completed manual download
* start/stop  -> the engine process itself: spawn ``start-dredge.cmd``, or pause
                 it, wait for the extractors, then kill it (the user asked for a
                 hard stop; Dredge's job object takes any child with it)
* restart panel -> spawn a detached helper that waits for this panel process to
                 exit, then starts a replacement server and reopens the page

No UI toolkit is imported here.
"""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

from ..archive import Row, record_manual_row
from ..clipboard import extract_urls
from ..config import Paths, Settings
from ..engines import Engines
from ..expand import expand_line
from ..plan import prefilter_duplicates, split_line
from ..records import (
    _locked,
    _write_unlocked,
    append_lines,
    clipboard_queue_line,
    keyed_set,
    line_keys,
    line_url,
    read_lines,
    remove_lines,
    replace_line,
    sort_lines,
    split_fields,
    write_lines,
)
from ..state import (
    clipboard_probe_on,
    records_check_on,
    strict_generic_on,
)
from ..support import KnownLinks, Support, archive_seen
from ..urls import Knowledge
from . import model

# Duplicate checks can load the whole downloads.tsv. A single queued line runs
# one check at a time; "queue all" holds the same lock for its one batch so two
# checks never run together.
_CHECK_LOCK = threading.RLock()

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_NEW_CONSOLE = getattr(subprocess, "CREATE_NEW_CONSOLE", 0)
# The engines Dredge spawns. While one runs, a lane is still writing.
_EXTRACTORS = {
    "yt-dlp.exe", "gallery-dl.exe", "megatools.exe", "megadl.exe", "mdrs.exe",
}
_LANE_QUIET_SECONDS = 15.0
_DONE_NOTE = "Marked as done by the user"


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


def _probe_expand(
    paths: Paths, knowledge: Knowledge, line: str,
    engines: Engines | None, cache: dict | None,
) -> list[str]:
    """Rows for one clipboard line while Probe mode is on; ``[]`` if none."""
    if engines is None:
        return []
    try:
        return expand_line(paths, knowledge, engines, line, cache=cache)
    except Exception:  # noqa: BLE001 - a failed probe queues the original line
        return []


def _apply_expansions(
    path: Path, expansions: list[tuple[str, list[str]]],
) -> int:
    """Replace expanded container lines with their result rows in the clipboard.

    Existing lines whose URL appears in an expansion are updated in place (a
    second probe of the same folder refreshes their folder/referrer columns).
    Returns how many result rows were written.
    """
    if not expansions:
        return 0
    origins: dict[str, list[str]] = {}
    for original, rows in expansions:
        bucket = origins.setdefault(original, [])
        bucket.extend(rows)
    new_urls = {
        line_url(row)
        for rows in origins.values()
        for row in rows
        if line_url(row)
    }
    with _locked(path):
        if not path.exists():
            return 0
        current = read_lines(path)
        out: list[str] = []
        written: set[str] = set()
        count = 0
        for line in current:
            if line in origins:
                for row in origins[line]:
                    url = line_url(row)
                    if url and url not in written:
                        written.add(url)
                        out.append(row)
                        count += 1
                continue
            url = line_url(line)
            if url in new_urls:
                continue
            out.append(line)
        existing = {line_url(line) for line in out}
        for rows in origins.values():
            for row in rows:
                url = line_url(row)
                if url and url not in existing:
                    existing.add(url)
                    out.append(row)
                    count += 1
        _write_unlocked(path, "".join(line + "\r\n" for line in out))
        return count


def add_links(paths: Paths, text: str) -> int:
    """Stage the web links of ``text`` in the clipboard file, without repeats.

    Bare domain/path links are normalized to ``https://`` by ``extract_urls``.
    """
    existing = {line_url(line) for line in read_lines(paths.clipboard)}
    urls: list[str] = []
    seen = set(existing)
    for item in extract_urls(text):
        url = line_url(item)
        if url and url not in seen:
            seen.add(url)
            urls.append(item)
    return append_lines(paths.clipboard, urls)


def queue_clipboard(paths: Paths, line: str) -> str:
    """Move one staged line into ``queue.txt``.

    A scanned line's third column (the referrer) is dropped here: queue.txt
    carries only ``URL<TAB>folder``. While Probe mode is on, a container URL
    is expanded first and its result rows replace the line in clipboard.txt;
    the container itself is not queued (returns ``"expanded"``). Otherwise:
    returns ``"queued"``, ``"already queued"`` (canonical URL already in
    queue.txt), ``"already downloaded"`` (in downloads.tsv), ``"known failed"``
    (in fail.txt or offline.txt), ``"parked"`` (in later.txt), ``"unsupported"``
    (strict mode filtered the host; the line stays in clipboard.txt) or
    ``"missing"`` (it left the clipboard file). Duplicate checks only run while
    the records check toggle is on; a duplicate is dropped from clipboard.txt
    just like queue-all does. Appending is adopted by a running pass, so this
    works without pausing. Duplicate checks are serialized: only one single-line
    check runs at a time.
    """
    with _CHECK_LOCK:
        target = clipboard_queue_line(line)
        url = line_url(line)
        knowledge = Knowledge.load(paths.config)
        if line not in read_lines(paths.clipboard):
            return "missing"
        if clipboard_probe_on(paths):
            engines = Engines.discover(Settings.load(paths))
            rows = _probe_expand(paths, knowledge, line, engines, None)
            if rows:
                _apply_expansions(paths.clipboard, [(line, rows)])
                return "expanded"
        if records_check_on(paths):
            status = KnownLinks.load(
                paths, knowledge, include_archive=True
            ).status(url)
            if status:
                _take(paths.clipboard, line)
                return status
        if strict_generic_on(paths) and not Support.load(paths, knowledge).supports(url):
            return "unsupported"
        if not _take(paths.clipboard, line):
            return "missing"
        append_lines(paths.queue, [target])
        return "queued"


def delete_clipboard(paths: Paths, line: str) -> bool:
    """Drop one staged line without queueing it."""
    return _take(paths.clipboard, line)


def queue_all_clipboard(paths: Paths) -> tuple[int, int, int]:
    """Queue staged lines; returns ``(moved, skipped, expanded)``.

    Duplicate copies inside clipboard.txt are always collapsed, and two scanned
    lines that differ only by referrer become one queue line. When the records
    check toggle is on, canonical URL duplicates against queue/fail/offline/
    later/downloads.tsv are skipped too. Strict mode filters unsupported hosts
    out of the batch; those lines stay in clipboard.txt, while the other
    processed lines are removed. While Probe mode is on, container URLs are
    expanded instead and their result rows replace them in clipboard.txt (not
    queued); existing rows for those same child URLs are refreshed, not queued.
    The whole batch holds the check lock so it runs as one check instead of one
    per line.
    """
    with _CHECK_LOCK:
        lines = read_lines(paths.clipboard)
        if not lines:
            return 0, 0, 0
        knowledge = Knowledge.load(paths.config)
        probe_on = clipboard_probe_on(paths)
        engines = (
            Engines.discover(Settings.load(paths)) if probe_on else None
        )
        cache: dict = {}
        expansions: list[tuple[str, list[str]]] = []
        expanded_originals: set[str] = set()
        expanded_urls: set[str] = set()
        if probe_on:
            for line in lines:
                rows = _probe_expand(paths, knowledge, line, engines, cache)
                if rows:
                    expansions.append((line, rows))
                    expanded_originals.add(line)
                    expanded_urls.update(line_url(row) for row in rows if row)
        check_records = records_check_on(paths)
        known = (
            KnownLinks.load(paths, knowledge, include_archive=True)
            if check_records else None
        )
        support = Support.load(paths, knowledge) if strict_generic_on(paths) else None
        moved: list[str] = []
        kept: list[str] = []
        skipped = 0
        batch_keys: set[str] = set()
        for line in lines:
            if line in expanded_originals or line_url(line) in expanded_urls:
                continue
            target = clipboard_queue_line(line)
            url = line_url(line)
            keys = line_keys(url, knowledge)
            if keys & batch_keys:
                skipped += 1
                continue
            if known is not None and keys & (
                known.queued | known.failed | known.parked | known.downloaded
            ):
                skipped += 1
                continue
            if support is not None and not support.supports(url):
                skipped += 1
                kept.append(line)
                continue
            batch_keys.update(keys)
            moved.append(target)
        if moved:
            append_lines(paths.queue, moved)
        kept_set = set(kept)
        remove_lines(
            paths.clipboard,
            [
                line for line in lines
                if line not in kept_set
                and line not in expanded_originals
                and line_url(line) not in expanded_urls
            ],
        )
        if expansions:
            _apply_expansions(paths.clipboard, expansions)
        return len(moved), skipped, len(expansions)


def queue_clipboard_batch(paths: Paths, selected: list[str]) -> tuple[int, int, int]:
    """Queue only the selected clipboard lines, in one batch check.

    Unselected clipboard rows stay untouched. Duplicate copies inside the batch
    are collapsed, and when the records check toggle is on the batch checks
    queue/fail/offline/later/downloads.tsv once for all selected lines. Strict
    mode leaves unsupported lines in clipboard.txt. Probe mode expands selected
    container lines into clipboard.txt instead of queueing them. Returns
    ``(moved, skipped, expanded)``.
    """
    with _CHECK_LOCK:
        current = read_lines(paths.clipboard)
        if not current or not selected:
            return 0, 0, 0
        present = set(current)
        lines = [line for line in selected if line in present]
        if not lines:
            return 0, 0, 0
        knowledge = Knowledge.load(paths.config)
        probe_on = clipboard_probe_on(paths)
        engines = (
            Engines.discover(Settings.load(paths)) if probe_on else None
        )
        cache: dict = {}
        expansions: list[tuple[str, list[str]]] = []
        expanded_originals: set[str] = set()
        expanded_urls: set[str] = set()
        if probe_on:
            for line in lines:
                rows = _probe_expand(paths, knowledge, line, engines, cache)
                if rows:
                    expansions.append((line, rows))
                    expanded_originals.add(line)
                    expanded_urls.update(line_url(row) for row in rows if row)
        check_records = records_check_on(paths)
        known = (
            KnownLinks.load(paths, knowledge, include_archive=True)
            if check_records else None
        )
        support = Support.load(paths, knowledge) if strict_generic_on(paths) else None
        moved: list[str] = []
        remove: list[str] = []
        skipped = 0
        batch_keys: set[str] = set()
        for line in lines:
            if line in expanded_originals or line_url(line) in expanded_urls:
                continue
            target = clipboard_queue_line(line)
            url = line_url(line)
            keys = line_keys(url, knowledge)
            if keys & batch_keys:
                skipped += 1
                remove.append(line)
                continue
            if known is not None and keys & (
                known.queued | known.failed | known.parked | known.downloaded
            ):
                skipped += 1
                remove.append(line)
                continue
            if support is not None and not support.supports(url):
                skipped += 1
                continue
            batch_keys.update(keys)
            moved.append(target)
            remove.append(line)
        if moved:
            append_lines(paths.queue, moved)
        if remove:
            remove_lines(paths.clipboard, remove)
        if expansions:
            _apply_expansions(paths.clipboard, expansions)
        return len(moved), skipped, len(expansions)


def remove_duplicates(paths: Paths) -> int:
    """Remove duplicate and already-recorded lines from ``queue.txt``.

    Checks the whole queue against queue.txt itself (canonical/mirror/site-id
    duplicates collapse to the first line, a later destination upgrades a plain
    copy), later.txt, offline.txt, fail.txt and downloads.tsv. Partial retries -
    recorded plus parked in later.txt (fantia/pawchive posts) or failed/offline
    - and expandable creator links stay, matching the pass planner. Returns how
    many lines were removed.
    """
    _guard(paths)
    with _CHECK_LOCK:
        lines = read_lines(paths.queue)
        if not lines:
            return 0
        knowledge = Knowledge.load(paths.config)
        kept, _within = prefilter_duplicates(lines, knowledge)
        seen = archive_seen(paths, knowledge)
        retryable = keyed_set(
            read_lines(paths.fail) + read_lines(paths.offline) + read_lines(paths.skip),
            knowledge,
        )
        final: list[str] = []
        for line in kept:
            url, _spec = split_line(line)
            if not url or url.startswith("#") or not url.lower().startswith(
                ("http://", "https://")
            ):
                final.append(line)
                continue
            keys = knowledge.keys(url)
            if not keys:
                final.append(line)
                continue
            match_keys = line_keys(url, knowledge)
            recorded = bool(match_keys & seen)
            parked_or_failed = bool(match_keys & retryable)
            if not recorded and not parked_or_failed:
                final.append(line)
                continue
            if recorded:
                expandable = knowledge.expandable(url)
                # A recorded post still parked/failed is a partial retry, not a
                # duplicate: keep it so the planner can fetch the missing files.
                if expandable or parked_or_failed:
                    final.append(line)
        removed = len(lines) - len(final)
        if removed:
            write_lines(paths.queue, final)
        return removed


def sort_clipboard(paths: Paths) -> int:
    """Sort ``clipboard.txt`` alphabetically without losing concurrent adds."""
    with _CHECK_LOCK:
        return sort_lines(
            paths.clipboard,
            key=lambda line: (
                line.partition("\t")[0].casefold(),
                line.casefold(),
            ),
        )


def delete_all_clipboard(paths: Paths) -> int:
    """Clear the clipboard file without queueing anything.

    Takes the same lock as the clipboard queue checks: a line being checked is
    still in clipboard.txt until its check finishes, so clearing the file
    concurrently would remove that line and make queue_clipboard report it
    "missing" after the check. Waiting here lets the in-flight line queue (or
    be skipped) first, then removes only what is still waiting.
    """
    with _CHECK_LOCK:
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
        seen = archive_seen(paths, knowledge)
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
    pass or the next without pausing anything. A skipped link already recorded
    in downloads.tsv is a partial post: its later.txt line stays as the marker
    while the retry runs, matching retry_skipped.
    """
    if source == paths.skip:
        if line not in read_lines(source):
            return False
        keep_marker = False
        try:
            knowledge = Knowledge.load(paths.config)
            seen = archive_seen(paths, knowledge)
        except OSError:
            knowledge = None
            seen = set()
        if knowledge is not None:
            url = line_url(line)
            keys = knowledge.keys(url)
            ident = knowledge.seen_id(keys[0]) if keys else ""
            keep_marker = (
                url in seen
                or any(key in seen for key in keys)
                or bool(ident and ident in seen)
            )
        if keep_marker:
            append_lines(paths.queue, [line])
            return True
    if not _take(source, line):
        return False
    append_lines(paths.queue, [line])
    return True


def retry_one(paths: Paths, line: str) -> bool:
    """Move a single failed line back into the queue."""
    return retry_line(paths, paths.fail, line)


def redownload(paths: Paths, url: str, folder: str = "") -> bool:
    """Queue a History URL again without touching its ``downloads.tsv`` row."""
    link = url.strip()
    if not link:
        return False
    if "://" not in link:
        link = "https://" + link
    spec = folder.strip()
    line = f"{link}\t{spec}" if spec else link
    try:
        return append_lines(paths.queue, [line]) > 0
    except OSError as exc:
        raise PanelError(
            f"could not write queue.txt ({exc.strerror or exc})"
        ) from exc


def edit_line(paths: Paths, source: Path, old_line: str, new_line: str) -> bool:
    """Replace one record line in place; ``True`` when it was there.

    Only a queued line needs the pause guard, exactly like deleting one: a
    running pass rewrites queue.txt from memory and would drop the edit. The
    panel wraps this in its auto-pause helper. Clipboard/fail/skip edits are
    locked record writes; the engine only appends to those files, so they are
    safe live. A line is one http(s) URL optionally followed by tab-separated
    columns (destination/author and, for clipboard lines, the referrer).
    """
    if source == paths.queue:
        _guard(paths)
    if "\r" in new_line or "\n" in new_line:
        raise PanelError("edit one line only (no line breaks)")
    new = new_line.strip()
    if not new:
        raise PanelError("the line cannot be empty")
    url = line_url(new)
    if url.startswith("#") or not url.lower().startswith(("http://", "https://")):
        raise PanelError("the line must start with an http(s) URL")
    return replace_line(source, old_line, new)


def delete_line(paths: Paths, source: Path, line: str) -> bool:
    """Drop a single line from a record file without recording it anywhere.

    Only a queued link needs the pause guard; fail/skip/offline are append-only
    for the engine and the writer lock makes the removal safe live.
    """
    if source == paths.queue:
        _guard(paths)
    return _take(source, line)


def mark_done(paths: Paths, source: Path, line: str) -> bool:
    """Move one queue/fail/later/offline line into ``downloads.tsv``.

    The user downloaded this link by hand in the browser, so the archive row
    keeps its timestamp, destination/author folder and the note. Only a queued
    link needs the pause guard; the record files can be edited live.
    """
    if source == paths.queue:
        _guard(paths)
    target = line.strip()
    if target not in read_lines(source):
        return False
    url, destination, _extra = split_fields(target)
    if not url:
        return False
    try:
        knowledge = Knowledge.load(paths.config)
        row = Row(
            timestamp=time.strftime("%Y-%m-%d %H:%M:%S"),
            url=knowledge.archive_url(url) or url,
            names=(),
            sizes=(),
            folder=destination,
            note=_DONE_NOTE,
        )
        record_manual_row(paths.archive, row)
    except OSError as exc:
        raise PanelError(
            f"could not write downloads.tsv ({exc.strerror or exc})"
        ) from exc
    return _take(source, target)


def cancel_lane(paths: Paths, slot: str | int | None, url: str) -> bool:
    """Ask a running pass to kill the engine owned by one active lane."""
    try:
        number = int(slot)
    except (TypeError, ValueError):
        return False
    if number < 1 or not url:
        return False
    try:
        paths.state.mkdir(parents=True, exist_ok=True)
        (paths.state / f"cancel-lane-{number}").write_text(url, encoding="utf-8")
        return True
    except OSError:
        return False


def delete_queued_url(paths: Paths, url: str, line: str = "") -> bool:
    """Drop queue lines for ``url`` without pausing a running pass.

    The Lanes delete action cancels the active lane first; the pass removes
    the line from its remaining list when the cancelled lane settles. This
    also removes it from queue.txt immediately, so a paused/frozen pass can
    never leave the URL queued. Matching is by URL column or the exact row.
    """
    target = url.strip()
    exact = line.strip()
    if not target and not exact:
        return False
    matches = [
        item for item in read_lines(paths.queue)
        if (exact and item == exact) or (target and line_url(item) == target)
    ]
    if not matches:
        return False
    return remove_lines(paths.queue, matches)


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

    Uses ``megatools dl --list`` (1.12.1+): it resolves the public link
    without downloading anything. A dead link answers immediately:
    ``EBLOCKED`` for a removed/blocked file, ``ENOENT`` for a missing folder,
    or the missing-size error megatools 1.12.3 prints when MEGA's object-form
    ETOOMANY (-6) rejects the file. A live link lists its file name(s) and
    exits 0.
    """
    try:
        done = subprocess.run(
            [tool, "dl", "--list", "--no-ask-password", "--ignore-config-file", url],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=timeout, creationflags=_NO_WINDOW, check=False,
        )
    except (subprocess.TimeoutExpired, OSError):
        return "unknown"
    text = f"{done.stderr or ''}\n{done.stdout or ''}".lower()
    if "multiple toplevel nodes" in text:
        return "offline"
    if (
        "malformed attributes" in text
        or "wrong key" in text
        or "invalid key" in text
    ):
        return "unknown"
    if (
        "eblocked" in text
        or "enoent" in text
        or "not found" in text
        or "can't determine file size" in text
        or "api call 'f' failed: unexpected response" in text
    ):
        return "offline"
    return "alive" if done.returncode == 0 else "unknown"


def probe_mega_offline(
    paths: Paths, tool: str, timeout: float = 20.0,
) -> tuple[int, int]:
    """Move failed mega.nz links that MEGA says are dead into ``offline.txt``.

    Returns ``(checked, moved)``. Only the failed list is touched: a link that
    still resolves is left for a retry. The fail list is re-read under its
    writer lock before rewriting so a pass appending a new failure while the
    probes run cannot lose that row.
    """
    lines = read_lines(paths.fail)
    mega = [line for line in lines if "mega.nz/" in line]
    dead: list[str] = []
    for line in mega:
        url = line.partition("\t")[0].strip()
        if _mega_probe(tool, url, timeout) == "offline":
            dead.append(line)
    if dead:
        dead_set = set(dead)
        with _locked(paths.fail):
            current = read_lines(paths.fail)
            keep = [line for line in current if line not in dead_set]
            _write_unlocked(paths.fail, "".join(line + "\r\n" for line in keep))
        append_lines(paths.offline, dead)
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


def _console_env() -> dict[str, str]:
    """The panel's environment without the flags that turn off console colour.

    The panel is often launched from an automated shell that exports
    NO_COLOR=1 / TERM=dumb; passing that on makes Dredge start colourless with
    no live lane board, even though it now has its own console window.
    """
    env = dict(os.environ)
    env.pop("NO_COLOR", None)
    if env.get("TERM", "").strip().lower() in ("", "dumb"):
        env["TERM"] = "xterm-256color"
    return env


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
        env=_console_env(),
    )
    deadline = time.monotonic() + wait_seconds
    while time.monotonic() < deadline:
        if model.running(paths):
            return int(model.lock_pid(paths) or 0)
        time.sleep(0.5)
    raise PanelError("Dredge started but its lock never appeared - check its window")


def restart_panel(paths: Paths, port: int = 8765) -> None:
    """Spawn a detached helper that relaunches the panel after this process exits."""
    python = Path(sys.executable)
    windowless = python.with_name("pythonw.exe")
    exe = windowless if sys.platform == "win32" and windowless.exists() else python
    paths.logs.mkdir(parents=True, exist_ok=True)
    flags = (
        getattr(subprocess, "DETACHED_PROCESS", 0) | _NO_WINDOW
        if sys.platform == "win32" else 0
    )
    log = (paths.logs / "panel.log").open("a", encoding="utf-8")
    try:
        subprocess.Popen(
            [
                str(exe), "-m", "dredge.panel.relaunch",
                "--root", str(paths.root), "--port", str(port),
                "--pid", str(os.getpid()),
            ],
            cwd=str(paths.root),
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            creationflags=flags,
            close_fds=True,
            start_new_session=sys.platform != "win32",
        )
    finally:
        log.close()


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
