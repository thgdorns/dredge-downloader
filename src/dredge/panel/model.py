"""A read-only snapshot of Dredge's files, for any front-end.

Nothing here imports a UI toolkit: the panel page (NiceGUI today, Qt tomorrow)
renders these dataclasses and calls :mod:`dredge.panel.actions`. Keeping the
parsing here means both front-ends show exactly the same numbers.

The files are the ones a running Dredge already owns: the four record files, the
lock (pid), ``state/paused``, the lane logs with their progress markers, and the
newest ``run-*.log``. Nothing is written from this module.
"""

from __future__ import annotations

import ctypes
import os
import re
import sys
import threading
import time
from array import array
from dataclasses import dataclass
from pathlib import Path

from ..config import Paths, Settings
from ..records import read_lines, split_fields
from ..urls import Knowledge

# Both engines print progress markers the lane log keeps verbatim:
#   yt-dlp      "dredge-yt  <bytes> <total> <bytes/s>"
#   gallery-dl  "dredge-gdl <bytes> <bytes/s> <total> [percent]"
# (see write_gallery_runtime: {0}=bytes, {1}=bytes/s, {2}=total, {3}=percent)
_PROGRESS = re.compile(r"^dredge-(yt|gdl|od)\s+(.+?)\s*$")
# "[22:20:05] [yt-dlp] https://..." is the lane announcing the link it took.
# The scheme is required: "[download] Destination: ..." must not become a URL.
# The tag tells which engine took it when there is no progress marker (megadl
# writes none): "[00:51:39] [megadl] https://mega.nz/folder/...".
_LANE_URL = re.compile(r"^\[[^\]]+\]\s+\[([^\]]+)\]\s+(https?://\S+)")
_FILEHOST_TAGS = {
    "megadl": "megatools",
    "mdrs": "mdrs",
    "gdown": "gdown",
    "onedrive": "onedrive",
    "filehost": "filehost",
}
# gdown prints the target, then a tqdm bar:
#   To: E:\Downloads\folder\38.png
#    20%|██        | 524k/2.57M [00:00<00:01, 1.91MB/s]
_GDOWN_TO = re.compile(r"^To:\s*(.+)$")
_GDOWN_BAR = re.compile(
    r"^\s*(?P<pct>\d{1,3})%\|[^|]*\|\s*"
    r"(?P<done>[^/\s]+)/(?P<total>[^/\s]+)\s*"
    r"\[[^\]]*?,\s*(?P<speed>[\d.]+\s*[A-Za-z]+/s)\]"
)
# megatools prints
#   "Name.mp4: 12.34% - 5.0MiB (5242880 bytes) of 100MiB (2.1MiB/s)"
# while it downloads. The exact downloaded bytes, total and speed are all
# there, so the panel can show the same percentage and rate as the console.
_MEGA_SIZE = r"(?:[KMGT]i?B|B)"
_MEGA_LINE = re.compile(
    r"^(?P<file>.+?):\s+(?P<pct>[\d.]+)%\s+-\s+"
    r"(?:[\d.]+\s*" + _MEGA_SIZE + r"\s+)?"
    r"(?:\((?P<done>\d+) bytes\)|(?P<done_bare>\d+) bytes)\s+of\s+"
    r"(?P<total>[\d.]+)\s*(?P<total_unit>" + _MEGA_SIZE + r")"
    r"(?:\s+\((?P<speed>[\d.]+)\s*(?P<speed_unit>" + _MEGA_SIZE + r")/s\))?"
)
_SIZE_FACTORS = {
    "b": 1.0,
    "kb": 1000.0, "kib": 1024.0,
    "mb": 1000.0**2, "mib": 1024.0**2,
    "gb": 1000.0**3, "gib": 1024.0**3,
    "tb": 1000.0**4, "tib": 1024.0**4,
}
# A lane that has not written its log for this long is idle (its last link is
# still in the file, which is why the panel hides it).
_LANE_ACTIVE_SECONDS = 120.0
_RUN_HEADER = re.compile(r"^\[([^\]]+)\]\s+dredge run - (\d+) links queued")
_VERDICT = re.compile(
    r"^\[[^\]]+\]\s+"
    r"(OK|PARTIAL|FAILED|OFFLINE|PARKED|DEFER|QUOTA|PRIVATE|EMPTY|PREVIEW|PENDING|AUTH|INVALID)\b"
)
_FINISHED = re.compile(r"Finished in")
# Clipboard echoes and the run-log path are noise in a status pane.
_NOISE = re.compile(r"clipboard:|Run log:")
_UNITS = {"k": 1024.0, "m": 1024.0**2, "g": 1024.0**3, "t": 1024.0**4}

# Reading the 170k-row archive is only worth it when the file changes.
_ROW_CACHE: dict[str, tuple[tuple[int, int], int]] = {}
_LAST_CACHE: dict[str, tuple[tuple[int, int], str]] = {}
# Parsed newest run log, keyed by path/tail and invalidated by size/mtime.
_RUN_INFO_CACHE: dict[tuple[str, int | None], tuple[tuple[int, int], RunInfo]] = {}
# Record files are small but re-read every second; cache each until it changes.
_LINES_CACHE: dict[str, tuple[tuple[int, int], tuple[str, ...]]] = {}
# Compact byte offsets of valid archive rows, rebuilt only when the file changes.
# 190k offsets take ~1.5 MB in array('Q'), not a list of Python ints.
_INDEX_CACHE: dict[str, tuple[tuple[int, int], array]] = {}
_INDEX_LOCK = threading.Lock()
# ``newest_run`` used to stat every run-*.log (7,700+ files) on each panel
# refresh. The newest path only changes when the logs directory itself does
# (a run log is created, removed or renamed), so cache by directory mtime.
_RUN_CACHE: dict[str, tuple[int, Path]] = {}


def number(text: str) -> float:
    """Parse ``600492900``, ``1.83M`` or ``388.75K`` (gallery-dl prints suffixes)."""
    value = text.strip().rstrip("%")
    if not value:
        return 0.0
    suffix = value[-1].lower()
    try:
        if suffix in _UNITS:
            return float(value[:-1]) * _UNITS[suffix]
        return float(value)
    except ValueError:
        return 0.0


def _size(value: str, unit: str) -> float:
    """Bytes from megatools' separate number and unit (``522.8`` + ``KiB``)."""
    try:
        amount = float(value)
    except (TypeError, ValueError):
        return 0.0
    return amount * _SIZE_FACTORS.get(str(unit).lower(), 0.0)


def _rate(text: str) -> float:
    """Bytes/s from a tqdm rate such as ``1.91MB/s`` or ``9.8KiB/s``."""
    match = re.match(r"([\d.]+)\s*([A-Za-z]+)/s", text.strip())
    if not match:
        return 0.0
    return _size(match.group(1), match.group(2))


@dataclass(frozen=True)
class Lane:
    """One lane log, as last written (an idle lane keeps its last link)."""

    slot: int
    engine: str = ""
    url: str = ""
    active: bool = False
    dest: str = ""
    done: float = 0.0
    total: float = 0.0
    speed: float = 0.0
    target: str = ""
    # Full path of the file the engine is writing. ``target`` stays the name
    # shown in the lane row; the directory column needs the parent to match the
    # terminal's clickable "lane N" link.
    target_path: str = ""
    verdict: str = ""
    # megatools prints its own percentage (e.g. 0.02%); keep it exactly rather
    # than rounding the byte ratio back to a whole number.
    percent_text: str = ""

    @property
    def percent(self) -> float:
        if self.total <= 0:
            return 0.0
        return min(100.0, max(0.0, self.done * 100.0 / self.total))


@dataclass(frozen=True)
class RunInfo:
    """The newest ``run-*.log``: header, verdict counts and its log lines."""

    name: str
    started: str = ""
    queued: int = 0
    counts: dict[str, int] | None = None
    finished: bool = False
    tail: tuple[str, ...] = ()


@dataclass(frozen=True)
class SearchMatch:
    """One line containing the search string: where it came from and its text."""

    source: str
    line: int
    text: str


@dataclass(frozen=True)
class Snapshot:
    """Everything a panel needs for one refresh."""

    paused: bool = False
    running: bool = False
    planning: bool = False
    pid: str = ""
    queue: tuple[str, ...] = ()
    clipboard: tuple[str, ...] = ()
    fail: tuple[str, ...] = ()
    skip: tuple[str, ...] = ()
    offline: tuple[str, ...] = ()
    lanes: tuple[Lane, ...] = ()
    run: RunInfo | None = None
    archive_rows: int = 0
    archive_bytes: int = 0
    archive_last: str = ""
    fold_pending: int = 0


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return ""


def _lane_text(path: Path) -> str:
    """Head + tail of a lane log; gdown folders can make these logs large.

    The URL/tag is at the top and the current target/progress at the bottom, so
    reading the whole file on every one-second panel refresh is wasted I/O.
    """
    try:
        with path.open("rb") as fh:
            first = fh.read(4096)
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            if size <= 4096 + 16384:
                fh.seek(0)
                data = fh.read()
            else:
                fh.seek(size - 16384)
                data = first + b"\n" + fh.read()
    except OSError:
        return ""
    return data.decode("utf-8", "replace")


def lane_slots(paths: Paths) -> list[int]:
    """Lane numbers that have a log on disk (``max_downloads`` can change)."""
    slots: list[int] = []
    try:
        names = [p.name for p in paths.logs.glob("lane*.log")]
    except OSError:
        return slots
    for name in names:
        digits = name.removeprefix("lane").removesuffix(".log")
        if digits.isdigit():
            slots.append(int(digits))
    return sorted(slots)


def read_lane(paths: Paths, slot: int) -> Lane | None:
    """Parse one lane's progress, target and last verdict; ``None`` when empty."""
    text = _lane_text(paths.lane_log(slot))
    engine = ""
    url = ""
    megatools_file = ""
    gdown_file = ""
    percent_text = ""
    done = total = speed = 0.0
    for line in text.splitlines():
        taken = _LANE_URL.match(line)
        if taken:
            url = taken.group(2)
            tag = taken.group(1).lower()
            if tag in _FILEHOST_TAGS and not engine:
                engine = _FILEHOST_TAGS[tag]
            continue
        target = _GDOWN_TO.match(line)
        if target:
            file = target.group(1).strip()
            if file != gdown_file:
                # gdown folder links write one file after another; reset the
                # bar so the previous file's 100% is not shown for this one.
                done = total = speed = 0.0
                percent_text = ""
            gdown_file = file
            continue
        bar = _GDOWN_BAR.match(line)
        if bar:
            percent_text = f"{int(bar.group('pct'))}%"
            done = number(bar.group("done"))
            total = number(bar.group("total"))
            speed = _rate(bar.group("speed"))
            continue
        mega = _MEGA_LINE.match(line)
        if mega:
            file = mega.group("file").strip()
            if file != megatools_file:
                # A MEGA folder downloads one file after another; the panel
                # shows the file currently being written.
                done = total = speed = 0.0
                percent_text = ""
            megatools_file = file
            percent_text = f"{float(mega.group('pct')):.2f}%"
            done = float(mega.group("done") or mega.group("done_bare") or 0)
            total = _size(mega.group("total"), mega.group("total_unit"))
            if mega.group("speed") is not None:
                measured = _size(mega.group("speed"), mega.group("speed_unit"))
                # megatools ends a file with "0 bytes/s"; keep the last real
                # rate instead of blanking the column while it finalizes.
                if measured > 0:
                    speed = measured
            continue
        match = _PROGRESS.match(line)
        if not match:
            continue
        parts = match.group(2).split()
        kind = match.group(1)
        engine = {"yt": "yt-dlp", "od": "onedrive"}.get(kind, "gallery-dl")
        if kind in ("yt", "od"):
            done = number(parts[0]) if parts else 0.0
            total = number(parts[1]) if len(parts) > 1 else 0.0
            speed = number(parts[2]) if len(parts) > 2 else 0.0
        else:
            done = number(parts[0]) if parts else 0.0
            speed = number(parts[1]) if len(parts) > 1 else 0.0
            total = number(parts[2]) if len(parts) > 2 else 0.0
    # A gallery lane's target file can list every file written so far; the
    # terminal's "lane N" link follows the last one. Use the same path.
    target_lines = [
        line.strip()
        for line in _read(paths.lane_target(slot)).splitlines()
        if line.strip()
    ]
    lane_target_path = target_lines[-1] if target_lines else ""
    target_path = lane_target_path or gdown_file
    target = (
        Path(lane_target_path).name
        or (Path(gdown_file).name if gdown_file else "")
        or megatools_file
    )
    verdict = _read(paths.lane_result(slot)).strip()
    dest = _read(paths.lane_dest(slot)).strip()
    # A megadl lane has no progress marker and writes no target/verdict until it
    # ends; without this it was dropped from the panel while it was downloading.
    if not engine and not target and not verdict and not url:
        return None
    # A lane is downloading while its log keeps being written *and* its last
    # line is not the verdict. The result-file mtime cannot decide this: the
    # lane writes "[..] verdict:" and the result in the same clock tick, so a
    # finished lane looked active (and kept its old URL on screen).
    tail = [line for line in text.splitlines() if line.strip()]
    finished = bool(tail) and "verdict:" in tail[-1]
    active = False
    try:
        log_mtime = paths.lane_log(slot).stat().st_mtime
    except OSError:
        log_mtime = 0.0
    if log_mtime and time.time() - log_mtime < _LANE_ACTIVE_SECONDS and not finished:
        active = True
    return Lane(
        slot=slot, engine=engine, url=url, active=active, dest=dest, done=done,
        total=total, speed=speed, target=target, target_path=target_path,
        verdict=verdict, percent_text=percent_text,
    )


def lock_pid(paths: Paths) -> str:
    """The pid a running instance wrote at offset 1 of the lock file.

    Byte 0 is the OS lock and cannot be read by another process, so the pid is
    read from offset 1 (an idle/stale file keeps the last pid and must be
    checked with :func:`pid_alive`).
    """
    try:
        with paths.lock.open("rb") as handle:
            handle.seek(1)
            return handle.read(32).decode("ascii", "replace").strip()
    except OSError:
        return ""


def pid_alive(pid: str) -> bool:
    if not pid.isdigit():
        return False
    value = int(pid)
    if sys.platform == "win32":
        handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, value)
        if not handle:
            return False
        ctypes.windll.kernel32.CloseHandle(handle)
        return True
    try:
        os.kill(value, 0)
    except OSError:
        return False
    return True


def running(paths: Paths) -> bool:
    """Is a live Dredge instance holding the lock?"""
    pid = lock_pid(paths)
    return bool(pid) and pid_alive(pid)


def newest_run(paths: Paths) -> Path | None:
    try:
        directory_mtime = paths.logs.stat().st_mtime_ns
    except OSError:
        return None
    key = str(paths.logs)
    cached = _RUN_CACHE.get(key)
    if cached and cached[0] == directory_mtime and cached[1].is_file():
        return cached[1]
    # Run logs are named run-YYYYMMDD-HHMMSS.log, so the greatest name is the
    # newest. Scanning names is ~15 ms with 7,700 logs; stat'ing every file to
    # order by mtime was 200-600 ms on every one-second panel refresh.
    best: tuple[str, Path] | None = None
    try:
        with os.scandir(paths.logs) as entries:
            for entry in entries:
                name = entry.name
                if (name.startswith("run-") and name.endswith(".log")
                        and (best is None or name > best[0])):
                    best = (name, Path(entry.path))
    except OSError:
        return None
    if best is None:
        _RUN_CACHE.pop(key, None)
        return None
    _RUN_CACHE[key] = (directory_mtime, best[1])
    return best[1]


def _file_sig(path: Path) -> tuple[int, int] | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    return stat.st_mtime_ns, stat.st_size


def _record_lines(path: Path) -> tuple[str, ...]:
    """``read_lines`` cached by file signature for the one-second snapshot."""
    sig = _file_sig(path)
    if sig is None:
        return ()
    key = str(path)
    cached = _LINES_CACHE.get(key)
    if cached is not None and cached[0] == sig:
        return cached[1]
    lines = tuple(read_lines(path))
    _LINES_CACHE[key] = (sig, lines)
    return lines


def read_run(path: Path, tail: int | None = None) -> RunInfo:
    """Parse a run log: header, verdict counts and the whole meaningful log."""
    sig = _file_sig(path)
    cache_key = (str(path), tail)
    if sig is not None:
        cached = _RUN_INFO_CACHE.get(cache_key)
        if cached is not None and cached[0] == sig:
            return cached[1]
    counts: dict[str, int] = {}
    started = ""
    queued = 0
    finished = False
    lines: list[str] = []
    for line in _read(path).splitlines():
        text = line.strip()
        if not text:
            continue
        header = _RUN_HEADER.match(line)
        if header:
            started = header.group(1)
            queued = int(header.group(2))
            continue
        verdict = _VERDICT.match(line)
        if verdict:
            counts[verdict.group(1)] = counts.get(verdict.group(1), 0) + 1
        if _FINISHED.search(line):
            finished = True
        if not _NOISE.search(text):
            lines.append(text)
    info = RunInfo(
        name=path.name, started=started, queued=queued, counts=counts,
        finished=finished,
        tail=tuple(lines if tail is None else lines[-tail:]),
    )
    if sig is not None:
        _RUN_INFO_CACHE[cache_key] = (sig, info)
    return info


def archive_rows(paths: Paths) -> int:
    """Rows in ``downloads.tsv``, cached by size/mtime (the file is ~26 MB)."""
    path = paths.archive
    sig = _file_sig(path)
    if sig is None:
        return 0
    cached = _ROW_CACHE.get(str(path))
    if cached and cached[0] == sig:
        return cached[1]
    rows = 0
    try:
        # Count newlines in binary chunks: the file is ~26 MB and decoding every
        # line only to count it costs far more than the answer is worth.
        tail = b""
        with path.open("rb") as handle:
            while chunk := handle.read(1024 * 1024):
                rows += chunk.count(b"\n")
                tail = chunk[-1:]
        if tail and tail != b"\n":
            rows += 1
    except OSError:
        return 0
    _ROW_CACHE[str(path)] = (sig, rows)
    return rows


def archive_last_row(paths: Paths) -> str:
    """The timestamp of the newest archive row: ``downloads.tsv`` is newest-first."""
    sig = _file_sig(paths.archive)
    if sig is None:
        return ""
    cached = _LAST_CACHE.get(str(paths.archive))
    if cached is not None and cached[0] == sig:
        return cached[1]
    value = ""
    try:
        with paths.archive.open("r", encoding="utf-8-sig", errors="replace") as handle:
            for line in handle:
                fields = line.split("\t")
                if len(fields) > 1 and fields[0].strip():
                    value = fields[0].strip()
                    break
    except OSError:
        return ""
    _LAST_CACHE[str(paths.archive)] = (sig, value)
    return value


def load_archive(paths: Paths) -> list[str]:
    """``downloads.tsv`` as raw lines, newest first.

    Only the visible page is split into fields: keeping five strings per row
    cost ~70 MB for a 26 MB file, and the History table shows 30 rows at a
    time. Search compares the raw line, which also covers the sizes.
    """
    rows: list[str] = []
    try:
        with paths.archive.open("r", encoding="utf-8-sig", errors="replace") as handle:
            for line in handle:
                text = line.rstrip("\r\n")
                first = text.find("\t")
                if first < 0:
                    continue
                second = text.find("\t", first + 1)
                url = text[first + 1:] if second < 0 else text[first + 1:second]
                if not url:
                    continue
                rows.append(text)
    except OSError:
        return []
    return rows


def archive_index(paths: Paths) -> array:
    """Byte offsets of valid rows in ``downloads.tsv``, cached by size/mtime."""
    path = paths.archive
    try:
        stat = path.stat()
    except OSError:
        return array("Q")
    signature = (stat.st_size, stat.st_mtime_ns)
    key = str(path)
    with _INDEX_LOCK:
        cached = _INDEX_CACHE.get(key)
        if cached is not None and cached[0] == signature:
            return cached[1]
    offsets = array("Q")
    try:
        with path.open("rb") as handle:
            while True:
                position = handle.tell()
                raw = handle.readline()
                if not raw:
                    break
                line = raw.rstrip(b"\r\n")
                first = line.find(b"\t")
                if first < 0:
                    continue
                second = line.find(b"\t", first + 1)
                url = line[first + 1:] if second < 0 else line[first + 1:second]
                if not url:
                    continue
                offsets.append(position)
    except OSError:
        return array("Q")
    with _INDEX_LOCK:
        _INDEX_CACHE[key] = (signature, offsets)
    return offsets


def _archive_page_at(path: Path, offsets: array, start: int, end: int) -> list[str]:
    """Read raw lines at the requested byte offsets, preserving file order."""
    if start >= len(offsets):
        return []
    chunk: list[str] = []
    try:
        with path.open("rb") as handle:
            for position in offsets[start:end]:
                handle.seek(position)
                raw = handle.readline()
                encoding = "utf-8-sig" if position == 0 else "utf-8"
                chunk.append(
                    raw.decode(encoding, "replace").rstrip("\r\n")
                )
    except OSError:
        return []
    return chunk


def archive_page(paths: Paths, query: str = "", page: int = 0,
                 per_page: int = 30) -> tuple[int, int, list[str]]:
    """One History page streamed from ``downloads.tsv``.

    Returns ``(total_rows, matched_rows, lines)`` where ``lines`` are the raw
    rows of the requested page in ``downloads.tsv`` file order (no sorting or
    reversal). Unfiltered pages use cached byte offsets, so paging does not
    rescan the 26 MB archive; a search still scans it for matches.
    """
    needle = query.strip().lower()
    page = max(0, int(page))
    size = max(1, int(per_page))
    start = page * size
    end = start + size
    if not needle:
        offsets = archive_index(paths)
        total = len(offsets)
        chunk = _archive_page_at(paths.archive, offsets, start, end)
        return total, total, chunk
    total = 0
    matched = 0
    chunk = []
    try:
        with paths.archive.open("r", encoding="utf-8-sig", errors="replace") as handle:
            for line in handle:
                text = line.rstrip("\r\n")
                first = text.find("\t")
                if first < 0:
                    continue
                second = text.find("\t", first + 1)
                url = text[first + 1:] if second < 0 else text[first + 1:second]
                if not url:
                    continue
                total += 1
                if needle not in text.lower():
                    continue
                if start <= matched < end:
                    chunk.append(text)
                matched += 1
    except OSError:
        return 0, 0, []
    return total, matched, chunk


def search_all(paths: Paths, query: str) -> tuple[list[SearchMatch], dict[str, int]]:
    """Every line containing ``query`` (case-insensitive) in the five records and logs.

    Deliberately exhaustive: reads all of ``downloads.tsv``, the four record
    files and every ``logs/*.log`` (newest log first). Returns the matches and
    per-source counts; a blank query returns no matches.
    """
    text = query.strip()
    counts = {
        "downloads.tsv": 0,
        "fail.txt": 0,
        "later.txt": 0,
        "offline.txt": 0,
        "queue.txt": 0,
        "logs": 0,
    }
    if not text:
        return [], counts
    needle = text.casefold()
    matches: list[SearchMatch] = []

    def scan(label: str, group: str, path: Path) -> None:
        try:
            with path.open("r", encoding="utf-8-sig", errors="replace") as handle:
                for number, raw in enumerate(handle, 1):
                    line = raw.rstrip("\r\n")
                    if needle in line.casefold():
                        matches.append(SearchMatch(label, number, line))
                        counts[group] += 1
        except OSError:
            return

    for group, path in (
        ("downloads.tsv", paths.archive),
        ("fail.txt", paths.fail),
        ("later.txt", paths.skip),
        ("offline.txt", paths.offline),
        ("queue.txt", paths.queue),
    ):
        scan(group, group, path)
    try:
        log_files = list(paths.logs.rglob("*.log"))
    except OSError:
        log_files = []

    def mtime(path: Path) -> float:
        try:
            return path.stat().st_mtime
        except OSError:
            return 0.0

    log_files.sort(key=lambda path: (mtime(path), path.name), reverse=True)
    for path in log_files:
        try:
            label = "logs/" + path.relative_to(paths.logs).as_posix()
        except ValueError:
            label = f"logs/{path.name}"
        scan(label, "logs", path)
    return matches, counts


def archive_fields(line: str) -> tuple[str, str, str, str, str]:
    """Split one raw archive line into the five columns the History shows."""
    fields = line.split("\t")
    while len(fields) < 5:
        fields.append("")
    return fields[0], fields[1], fields[2], fields[3], fields[4]


def clipboard_fields(line: str) -> tuple[str, str, str]:
    """URL, folder and referrer from a clipboard line.

    The panel's Clipboard tab is the only place the third column (the
    referrer) is shown; queueing a line drops it.
    """
    return split_fields(line)


def folder_label(line: str, knowledge: Knowledge | None, settings: Settings | None) -> str:
    """Where a queue line lands: its tab suffix, else the site's destination.

    "(default)" / "(porn)" name the destinations from ``dredge.conf``; a line
    with ``URL<TAB>folder`` shows that folder instead (a URL in the suffix is
    ignored, exactly as Dredge ignores it). A clipboard line's third field is
    the referrer, not part of the folder.
    """
    if settings is None:
        return ""
    url, spec, _ = split_fields(line)
    text = spec.strip("\"'").strip()
    if text and "://" not in text:
        return text
    if knowledge is not None:
        rule = knowledge.rule(url.strip())
        if rule and rule.dest and rule.dest in settings.destinations:
            return f"({rule.dest})"
    return f"({settings.default_dest})"


def destination_name(path: str, settings: Settings | None) -> str:
    """The named destination a finished download's folder belongs to."""
    if not path or settings is None:
        return ""
    target = Path(path)
    best_name = ""
    best_parts = -1
    for name, dest in settings.destinations.items():
        try:
            target.relative_to(dest.path)
        except ValueError:
            continue
        if len(dest.path.parts) > best_parts:
            best_name, best_parts = name, len(dest.path.parts)
    return f"({best_name})" if best_name else target.name


def destination_relative(
    path: str, settings: Settings | None, *, is_file: bool = False
) -> str:
    """The download's folder relative to its named destination root.

    ``E:\\Downloads\\Hurry-Workshop\\Yaoyorozu momo1\\38.png`` with a file path
    becomes ``Hurry-Workshop\\Yaoyorozu momo1``. At the destination root it
    returns ``(default)`` / ``(porn)``, matching the queue's folder labels.
    """
    if not path or settings is None:
        return ""
    folder = Path(path).parent if is_file else Path(path)
    best_name = ""
    best_parts = -1
    best_rel: Path | None = None
    for name, dest in settings.destinations.items():
        try:
            rel = folder.relative_to(dest.path)
        except ValueError:
            continue
        if len(dest.path.parts) > best_parts:
            best_name, best_parts, best_rel = name, len(dest.path.parts), rel
    if best_rel is None:
        return folder.name
    text = str(best_rel)
    return f"({best_name})" if text in ("", ".") else text


def snapshot(paths: Paths) -> Snapshot:
    """Read everything the panel shows in one pass. Cheap: small files only."""
    lanes = tuple(
        lane for slot in lane_slots(paths) if (lane := read_lane(paths, slot)) is not None
    )
    run_path = newest_run(paths)
    try:
        archive_bytes = paths.archive.stat().st_size
    except OSError:
        archive_bytes = 0
    try:
        fold_pending = sum(1 for line in _read(paths.fold_pending).splitlines() if line.strip())
    except OSError:
        fold_pending = 0
    running_now = running(paths)
    try:
        planning_now = running_now and paths.planning.exists()
    except OSError:
        planning_now = False
    return Snapshot(
        paused=paths.paused.exists(),
        running=running_now,
        planning=planning_now,
        pid=lock_pid(paths),
        queue=_record_lines(paths.queue),
        clipboard=_record_lines(paths.clipboard),
        fail=_record_lines(paths.fail),
        skip=_record_lines(paths.skip),
        offline=_record_lines(paths.offline),
        lanes=lanes,
        run=read_run(run_path) if run_path else None,
        archive_rows=archive_rows(paths),
        archive_bytes=archive_bytes,
        archive_last=archive_last_row(paths),
        fold_pending=fold_pending,
    )
