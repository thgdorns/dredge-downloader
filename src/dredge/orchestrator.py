"""The pass loop: take the queue, run the lanes, fold the rows, come back.

Threads run the worker in this process. The legacy script spawned a child
PowerShell per URL; a thread is enough here because every engine call is a
subprocess and the orchestrator only polls, so a slow engine cannot block it.
"""

from __future__ import annotations

import subprocess
import sys
import threading
import time
import urllib.parse
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from . import paint, records, state
from .archive import append_pending, merge_pending
from .config import Paths, Runtime, Settings
from .destinations import (
    apply_fallback,
    destination_for,
    destination_override,
    free_gb,
    load_domains,
)
from .engines import Engines, lane_status, lane_status_tail
from .lanes import LaneBoard
from .plan import build_plan, order_by_destination, read_queue, split_line
from .tui import PAUSED_MESSAGE
from .urls import Knowledge, quota_host
from .worker import Worker

SPACE_STOP_GB = 10
# How often the free-space guard re-checks a destination already in use. The
# lane-start check cannot see a disk that fills while its own lanes run.
SPACE_RECHECK_SECONDS = 120
# How many deferral windows one link may wait through before it is failed. A 429
# and a GP window are real reasons to wait a few times; a host that redirects to
# a page the engine cannot read comes back every five minutes for ever.
DEFER_LIMIT = 3


def _local_now() -> datetime:
    """Local wall-clock time, timezone-aware (records store local time)."""
    return datetime.now().astimezone()


@dataclass
class Lane:
    slot: int
    url: str
    thread: threading.Thread
    result: Path
    archive: Path
    index: int = 0          # 1-based position in the queue, for the terminal
    line: str = ""          # the queue line: the URL plus any tab destination


@dataclass
class PassStats:
    total: int = 0
    ok: dict[str, int] = field(default_factory=dict)
    failed: int = 0
    offline: int = 0
    parked: int = 0
    log: Path | None = None
    started: datetime = field(default_factory=_local_now)
    # True when the pass ended because no drive had dest_fallback_below_gb free:
    # the caller can put the machine to sleep instead of starting another pass.
    stopped_for_space: bool = False

    @property
    def ok_total(self) -> int:
        return sum(self.ok.values())

    def engine_summary(self) -> str:
        return ", ".join(f"{name}={count}" for name, count in sorted(self.ok.items()))


def say(message: str, paths=None) -> None:
    print(message, flush=True)
    if paths is None:
        return
    try:
        with (paths.logs / "dl8.log").open("a", encoding="utf-8", newline="") as fh:
            # the log mirrors the console without the colour codes
            fh.write(paint.strip(message) + "\r\n")
    except OSError:
        pass


def _line(stamp, message: str, color: str = "") -> str:
    """A terminal line: blue ``[HH:MM:SS]`` then the message in ``color``."""
    body = paint.paint(message, color) if color else message
    return f"{paint.blue(f'[{stamp()}]')} {body}"


def _authorize(engines: Engines, site: str, paths: Paths) -> bool:
    """Run gallery-dl's ``oauth:<site>`` flow so it caches a token.

    Interactive by design: gallery-dl prints a URL and then asks for the
    ``code`` from the browser, so the child inherits the console. gallery-dl
    writes the token to its own cache, so nothing is copied into the config.
    """
    exe = engines.gdl
    if not exe:
        return False
    cmd = [exe, "--config-ignore", "-c", str(paths.gallery_conf)]
    if paths.gallery_runtime.exists():
        cmd += ["-c", str(paths.gallery_runtime)]
    cmd.append(f"oauth:{site}")
    try:
        return subprocess.call(cmd, cwd=str(paths.root)) == 0
    except OSError:
        return False


def _fallback(
    runtime: Runtime, settings: Settings, out, stamp
) -> Settings:
    """Re-check the drive fallback and return the settings to use.

    ``apply_fallback`` only switches when the default destination's drive is
    below ``dest_fallback_below_gb`` and a fallback drive has room. Calling it
    at the start of every pass (and when the 10 GB guard trips) lets a
    long-running instance move new downloads without a restart.
    """
    refreshed = apply_fallback(settings)
    if refreshed is settings:
        return settings
    runtime.settings = refreshed
    path = refreshed.destinations[refreshed.default_dest].path
    out(_line(stamp, f"{refreshed.fallback_note} ({path}).", "yellow"))
    return refreshed


def drain_clipboard(paths: Paths, settings: Settings) -> tuple[list[str], int]:
    """Move clipboard URLs from ``clip-inbox.txt`` into ``queue.txt``.

    The Capture thread only writes the inbox. Draining it is separate from
    downloading, so the paused loop can keep queue.txt current without starting
    a pass. Returns ``(lines added, lines already in the queue)`` - the second
    number is what makes "I copied it and nothing happened" answerable.
    """
    if settings.dry_run or settings.no_capture:
        return [], 0
    captured = state.read_clip_inbox(paths.clip_inbox)
    if not captured:
        return [], 0
    # One copy can update the clipboard more than once (different text flavours
    # hash differently), so the same URL can arrive twice; keep one copy of each
    # and skip whatever the queue already holds. Draining never touches the
    # paused flag: a pause holds the queue, it does not stop it growing.
    known = set(records.read_lines(paths.queue))
    lines = list(dict.fromkeys(captured))
    fresh = [line for line in lines if line not in known]
    if fresh:
        records.append_lines(paths.queue, fresh)
    return fresh, len(lines) - len(fresh)


def run_pass(
    runtime: Runtime,
    knowledge: Knowledge,
    engines: Engines,
    *,
    out=say,
) -> PassStats | None:
    """One pass. ``None`` when the queue held nothing usable."""
    paths = runtime.paths
    settings = runtime.settings
    filehosts = load_domains(paths.filehosts)
    stamp = lambda: time.strftime("%H:%M:%S")
    settings = _fallback(runtime, settings, out, stamp)

    urls = read_queue(paths.queue)

    captured, already_queued = drain_clipboard(paths, settings)
    if captured:
        detail = f": {split_line(captured[0])[0]}" if len(captured) == 1 else ""
        out(_line(stamp, f"clipboard: +{len(captured)} URL(s) queued{detail}.", "cyan"))
        urls += captured
    if already_queued:
        out(_line(
            stamp,
            f"clipboard: {already_queued} URL(s) were already in queue.txt.",
            "yellow",
        ))

    if not settings.dry_run and paths.staged_queue.exists():
        staged = read_queue(paths.staged_queue)
        fresh = [url for url in staged if url not in urls]
        if fresh:
            # An expanded listing belongs in queue.txt like any other link, so
            # the queue shows it while it runs and a restart resumes it.
            records.append_lines(paths.queue, fresh)
            urls += fresh
            out(_line(
                stamp,
                f"{len(fresh)} staged URL(s) from queue-requeue.txt added to this run.",
                "darkgray",
            ))
        try:
            paths.staged_queue.unlink()
        except OSError:
            pass

    if not urls:
        return None

    if state.archive_signature(paths.archive) != runtime.arc_sig:
        state.update_archive_sets(runtime, knowledge)
    # _fold, not merge_pending: an editor holding downloads.tsv open makes the
    # replace fail, and that used to end the whole run (crash-20261208-113943).
    merged = _fold(paths, runtime, knowledge, out, stamp)
    if merged:
        out(_line(
            stamp,
            f"archive: {merged} row(s) left pending by the last run were merged.",
            "darkgray",
        ))

    plan = build_plan(
        urls,
        seen=runtime.seen,
        failed=runtime.failed,
        skip_always=runtime.skip_always,
        knowledge=knowledge,
        archive_check=runtime.archive_check,
        retry_failed=settings.retry_failed,
    )
    if plan.unusable:
        out(_line(
            stamp,
            f"{plan.unusable} unusable queue line(s) dropped (not an http(s) URL).",
            "yellow",
        ))
    if plan.skipped:
        out(_line(stamp, plan.summary(), "darkgray"))
        if not settings.dry_run:
            records.write_lines(paths.queue, plan.urls)

    ordered, primary, secondary = order_by_destination(
        plan.urls, settings=settings, knowledge=knowledge
    )
    if primary and secondary:
        out(_line(
            stamp,
            f"{primary} link(s) to the default destination first, "
            f"then {secondary} to the others.",
            "darkgray",
        ))
    if not ordered:
        return None

    out(paint.cyan("dredge v8 - multi-engine downloader"))
    out(_line(stamp, f"{len(ordered)} links queued."))

    stats = PassStats(total=len(ordered))
    stats.log = paths.logs / time.strftime("run-%Y%m%d-%H%M%S.log")
    _log_line(stats.log, f"[{stats.started:%Y-%m-%d %H:%M:%S}] dredge run - {len(ordered)} links queued")
    out(_line(stamp, f"Run log: {stats.log}", "darkgray"))

    remaining = list(ordered)
    pending = list(range(len(ordered)))
    active: dict[int, Lane] = {}
    done = 0
    pending_rows = 0
    pending_since = time.monotonic()
    space_checked: dict[str, float] = {}
    full_dests: set[str] = set()
    auth_tried: set[str] = set()
    quota_until: dict[str, float] = {}
    # Queue lines waiting for e-hentai's off-peak window (see DEFER below), keyed
    # by the whole line so a page fragment is part of the identity.
    deferred: dict[str, float] = {}
    # How many windows each line has already waited through. A link that keeps
    # coming back to a window is not waiting for a quota, it is broken (a host
    # that redirects to a download page yt-dlp cannot read does it every five
    # minutes, forever); after DEFER_LIMIT waits it goes to fail.txt instead.
    deferrals: dict[str, int] = {}
    gave_up: set[str] = set()
    # URLs a 429 run already recorded some files for. The retry after the window
    # must skip those files instead of enumerating new copies of them.
    partial_urls: set[str] = set()
    # The lane-start check below only runs when a link is dispatched. A pass
    # whose links were all dispatched while the disk had room fills it and then
    # sits with nothing pending, so the check never fires again: the pass hangs
    # on lanes that cannot write, and the fallback drive is never used. Track
    # the destinations in use and re-check them on a timer as well.
    dest_roots: set[str] = set()
    # Drives already announced as full in this pass. ``_fallback`` clears
    # ``full_dests`` when it switches drives, which used to re-announce the same
    # drive on every dispatch; and a queue line can name its own subfolder (a
    # tab suffix), so one full drive can be reached by a dozen different paths.
    # The message names only the drive, so one line per drive is enough.
    space_warned: set[str] = set()
    space_at = time.monotonic()
    progress_at = time.monotonic()
    progress_last: dict[int, tuple[str, bool]] = {}
    queued_canon = {key for u in ordered for key in knowledge.keys(split_line(u)[0])}
    # Set when a pause is seen: the queue is written once more, then the four
    # text files are left alone for the rest of the pass (see the loop below).
    records_frozen = False
    # Set when no destination drive has the configured free space left: no new
    # link starts, and the pass ends once the running lanes are done.
    stop_space = False

    def stop_for_space() -> None:
        """Announce once that no drive has room and end the pass after the lanes."""
        nonlocal stop_space
        if stop_space:
            return
        stop_space = True
        stats.stopped_for_space = True
        message = (
            f"Stopping: no drive has {settings.dest_fallback_below_gb:.0f}+ GB free "
            "- pausing pass."
        )
        out(_line(stamp, message, "red"))
        _log_line(stats.log, f"[{stamp()}] {message}")

    board = _make_board(out)
    if board:
        board.start()
    try:
        while pending or active:
            paused = paths.paused.exists()
            if paused and not records_frozen:
                # A pause settles the four text files once and then leaves them
                # alone: everything still pending goes to queue.txt, then no
                # write of ours can land in queue.txt, fail.txt, skip.txt or
                # offline.txt until the pass ends, so they can be opened and
                # edited without anything overwriting the edits.
                if not settings.dry_run:
                    _save_queue(paths, remaining, ordered)
                    # The rows of the lanes that finished belong in the record
                    # before the files are edited; the pause may last hours.
                    _fold(paths, runtime, knowledge, out, stamp)
                records_frozen = True
                out(_line(stamp, PAUSED_MESSAGE, "yellow"))
            if records_frozen and not active:
                # A pause always ends the pass: resuming re-reads the files, so
                # whatever was edited in the meantime is what gets downloaded.
                break
            if stop_space and not active:
                # Every drive is below the configured minimum: the pass ends as
                # soon as the lanes that were already running have finished.
                break
            if quota_until:
                now_quota = time.time()
                for name in [h for h, until in quota_until.items() if until <= now_quota]:
                    del quota_until[name]
                    message = f"{name}: quota window over - trying its links again."
                    out(_line(stamp, message, "green"))
                    _log_line(stats.log, f"[{stamp()}] {message}")
            if deferred:
                now_defer = time.time()
                expired = [ln for ln, until in deferred.items() if until <= now_defer]
                if expired:
                    for line in expired:
                        del deferred[line]
                    # One line per host, not one per expired link: a batch of
                    # them closing the same window used to print the same
                    # (hardcoded "e-hentai") line once per link.
                    for name in sorted({quota_host(split_line(line)[0]) for line in expired}):
                        message = f"{name}: its waiting links are free to download again."
                        out(_line(stamp, message, "green"))
                        _log_line(stats.log, f"[{stamp()}] {message}")
            if not settings.dry_run and dest_roots:
                now_space = time.monotonic()
                if now_space - space_at >= SPACE_RECHECK_SECONDS:
                    space_at = now_space
                    low = sorted(
                        root for root in dest_roots
                        if 0 <= free_gb(root) < SPACE_STOP_GB
                    )
                    # Use the config threshold (dest_fallback_below_gb) rather
                    # than SPACE_STOP_GB so the stop condition matches the
                    # "minimum free disk space" configured for fallback. An
                    # unmounted drive reports -1 and counts as full: nothing can
                    # be written there anyway.
                    all_below = all(
                        free_gb(root) < settings.dest_fallback_below_gb
                        for root in dest_roots
                    )
                    fresh = [root for root in low if root not in full_dests]
                    if fresh:
                        root = fresh[0]
                        full_dests.add(root)
                        free = free_gb(root)
                        drive = str(Path(root).anchor).lower() or root
                        if drive not in space_warned:
                            space_warned.add(drive)
                            message = (
                                f"Stopping: only {free:.0f} GB free on "
                                f"{Path(root).anchor} - its links stay queued."
                            )
                            out(_line(stamp, message, "yellow"))
                            _log_line(stats.log, f"[{stamp()}] {message}")
                        refreshed = _fallback(runtime, settings, out, stamp)
                        if refreshed is not settings:
                            settings = refreshed
                            full_dests.clear()
                            space_checked.clear()
                            dest_roots.clear()
                    if all_below:
                        # Lanes already running finish; no new link starts, and
                        # the loop below ends the pass once the last one is done.
                        stop_for_space()
            queued_before = len(pending)
            while len(active) < runtime.max_downloads and pending and not stop_space:
                if paths.paused.exists():
                    break       # let running lanes finish, start nothing new
                index = _take_next(
                    pending, ordered, active, knowledge, quota_until, deferred
                )
                if index < 0:
                    break
                line = ordered[index]
                url, spec = split_line(line)
                target = destination_for(url, knowledge, settings)
                override = destination_override(spec, target.path) if spec else None
                dest_root = override or target.path
                dest_roots.add(str(dest_root).lower())
                # A queue line's destination is handed to the engine as a full
                # filepath template, so the engine writes there and nothing is
                # added underneath; gallery-dl gets the folder plus -D.
                dest_tpl = (
                    str(override / settings.tpl_flat) if override else target.tpl
                )
                if not settings.dry_run:
                    if str(dest_root).lower() in full_dests:
                        continue        # leave it in queue.txt; this pass skips it
                    last = space_checked.get(str(dest_root).lower(), 0.0)
                    if (time.monotonic() - last) >= SPACE_RECHECK_SECONDS:
                        space_checked[str(dest_root).lower()] = time.monotonic()
                        free = free_gb(dest_root)
                        if 0 <= free < SPACE_STOP_GB:
                            full_dests.add(str(dest_root).lower())
                            drive = str(dest_root.anchor).lower() or str(dest_root).lower()
                            if drive not in space_warned:
                                space_warned.add(drive)
                                message = (
                                    f"Stopping: only {free:.0f} GB free on "
                                    f"{dest_root.anchor} ({target.name}) - its links stay queued."
                                )
                                out(_line(stamp, message, "yellow"))
                                _log_line(stats.log, f"[{stamp()}] {message}")
                            refreshed = _fallback(runtime, settings, out, stamp)
                            if refreshed is not settings:
                                settings = refreshed
                                full_dests.clear()
                                space_checked.clear()
                            continue
                slot = _free_slot(active, runtime.max_downloads)
                if slot is None:
                    break
                lane_log = paths.lane_log(slot)
                try:
                    lane_log.write_text("", encoding="utf-8")
                except OSError:
                    pass
                lane_result = paths.lane_result(slot)
                lane_archive = paths.lane_archive(slot)
                for stale in (lane_result, lane_archive):
                    try:
                        stale.unlink()
                    except OSError:
                        pass
                worker = Worker(
                    paths, settings, engines, knowledge,
                    filehosts=filehosts,
                    shorteners=load_domains(paths.shorteners),
                    strict_generic=runtime.strict_generic,
                    seen=runtime.seen,
                    skip_always=runtime.skip_always,
                )
                thread = threading.Thread(
                    target=_run_worker,
                    args=(worker, url, dest_root, target.layout == "flat" or bool(override),
                          dest_tpl,
                          not runtime.archive_check, lane_log, lane_result, lane_archive, slot),
                    kwargs={
                        "spec": spec,
                        "retry_partial": (
                            _partial_retry(runtime, knowledge, url)
                            or bool(partial_urls.intersection(knowledge.keys(url)))
                        ),
                    },
                    daemon=True,
                )
                active[slot] = Lane(slot, url, thread, lane_result, lane_archive,
                                    index + 1, line)
                thread.start()
                if board:
                    board.set_url(slot, index + 1, len(ordered), url)

            waiting = [
                until
                for until in (*quota_until.values(), *deferred.values())
                if until > time.time()
            ]
            if pending and not active and len(pending) == queued_before and waiting:
                # Everything left belongs to a host parked for its quota window,
                # or to a gallery waiting out peak hours: idle until the earliest
                # one expires instead of re-dispatching twice a second.
                left = min(waiting) - time.time()
                _sleep(max(1.0, min(30.0, left)), runtime, knowledge, board)

            _sleep(0.5, runtime, knowledge, board)
            picked = [] if records_frozen else _catch_up_queue(
                paths, knowledge, ordered, pending, remaining, queued_canon,
                settings, runtime.seen,
            )
            if picked:
                out(_line(stamp, f"queue: +{len(picked)} URL(s) picked up.", "cyan"))
            now = time.monotonic()

            if board:
                board.ensure(range(1, runtime.max_downloads + 1), active)
                board.set_paused(paths.paused.exists(), len(active))
                for slot in sorted(active):
                    name, pct, speed = lane_status_tail(paths.lane_log(slot))
                    lane = active[slot]
                    folder = _lane_folder_uri(paths, slot)
                    if name:
                        board.set_progress(
                            slot, lane.index, len(ordered), name, pct, speed,
                            folder=folder,
                        )
                    else:
                        board.set_url(
                            slot, lane.index, len(ordered), lane.url, folder=folder,
                        )
                for slot in range(1, runtime.max_downloads + 1):
                    if slot not in active:
                        board.idle(slot)
                board.refresh()

            if (
                board is None
                and settings.progress_every_seconds > 0
                and (now - progress_at) >= settings.progress_every_seconds
            ):
                progress_at = now
                for slot in sorted(active):
                    name, pct, speed = lane_status(paths.lane_log(slot))
                    key = (name, bool(speed))
                    if not name or progress_last.get(slot) == key:
                        continue
                    progress_last[slot] = key
                    extra = "  ".join(part for part in (pct, speed) if part)
                    detail = f"{name}  {extra}" if extra else name
                    lane = active[slot]
                    out(_line(
                        stamp,
                        f"{lane.index}/{len(ordered)}: lane {slot}: {detail}",
                        "darkgray",
                    ))

            if not settings.no_capture and not settings.dry_run and not records_frozen:
                captured = state.read_clip_inbox(paths.clip_inbox)
                if captured:
                    added, rejected = _capture(
                        captured, queued_canon, runtime, knowledge, settings,
                    )
                    if added:
                        records.append_lines(paths.queue, added)
                        for url in added:
                            if url not in remaining:
                                remaining.append(url)
                                ordered.append(url)
                                pending.append(len(ordered) - 1)
                        detail = ""
                        if len(added) == 1:
                            detail = f": {split_line(added[0])[0]}"
                        out(_line(
                            stamp,
                            f"clipboard: +{len(added)} URL(s) queued{detail}.",
                            "cyan",
                        ))
                        _log_line(
                            stats.log,
                            f"[{stamp()}] clipboard: +{len(added)} URL(s) queued{detail}.",
                        )
                    if rejected:
                        total = sum(rejected.values())
                        parts = ", ".join(
                            f"{count} {reason}" for reason, count in rejected.items()
                        )
                        # Name the link when the batch was a single copy, so the
                        # line answers "what did it do with the URL I copied?".
                        detail = ""
                        if len(captured) == 1:
                            detail = f": {split_line(captured[0])[0]}"
                        out(_line(
                            stamp,
                            f"clipboard: {total} URL(s) skipped ({parts}){detail}.",
                            "yellow",
                        ))
                        _log_line(
                            stats.log,
                            f"[{stamp()}] clipboard: {total} URL(s) skipped "
                            f"({parts}){detail}.",
                        )

            if (
                not active
                and dest_roots
                and all(
                    free_gb(root) < settings.dest_fallback_below_gb
                    for root in dest_roots
                )
            ):
                # Every destination this pass touched is out of space and nothing
                # is running. The links stay in queue.txt; without this the pass
                # would end in under a second and the caller would start another
                # one immediately, once per second, for as long as the disk is
                # full. The 120 s check above cannot catch that: the pass is
                # already over before it comes due.
                stop_for_space()

            finished = [slot for slot, lane in active.items() if not lane.thread.is_alive()]
            for slot in finished:
                lane = active.pop(slot)
                progress_last.pop(slot, None)
                verdict = _verdict(lane.result)
                rows = _archive_rows(lane.archive)
                if rows:
                    _warn_pages(rows, out, stamp, settings)
                    if not settings.dry_run:
                        pending_rows += append_pending(paths.fold_pending, rows)
                        if (
                            pending_rows >= settings.fold_batch_rows
                            or (time.monotonic() - pending_since) >= settings.fold_batch_seconds
                        ):
                            merged_now = _fold(paths, runtime, knowledge, out, stamp)
                            if merged_now is not None:
                                pending_rows = 0
                                pending_since = time.monotonic()
                                if merged_now:
                                    out(_line(
                                        stamp,
                                        f"archive: {merged_now} row(s) merged.",
                                        "darkgray",
                                    ))

                record_line = lane.line or lane.url
                if record_line in remaining:
                    remaining.remove(record_line)
                if not settings.dry_run and not records_frozen:
                    _save_queue(paths, remaining, ordered)
                _settle(queued_canon, runtime, knowledge, record_line, verdict, rows)
                if verdict.startswith("AUTH|"):
                    # The site is pinned to gallery-dl and it has no token yet.
                    # Run its login flow now (interactive), then retry the link:
                    # once per site per pass, so a cancelled flow cannot loop.
                    site = verdict[5:]
                    if site not in auth_tried:
                        auth_tried.add(site)
                        out(_line(
                            stamp,
                            f"{site}: authorization needed - starting gallery-dl's "
                            "login flow (it prints a URL, then asks for a code)",
                            "yellow",
                        ))
                        if board:
                            board.stop()
                        try:
                            authorized = _authorize(engines, site, paths)
                        finally:
                            if board:
                                board.start()
                        if authorized:
                            out(_line(stamp, f"{site}: authorized - retrying.", "green"))
                        else:
                            out(_line(
                                stamp,
                                f"{site}: login flow did not finish - the link is "
                                "retried once, then recorded as failed.",
                                "yellow",
                            ))
                        remaining.append(record_line)
                        # The retry is queued again, so the clipboard check must
                        # see it as waiting; otherwise the queue catch-up treats
                        # this line in queue.txt as a new link and schedules it
                        # a second time on every pass around the loop.
                        queued_canon.update(knowledge.keys(split_line(record_line)[0]))
                        if not settings.dry_run and not records_frozen:
                            _save_queue(paths, remaining, ordered)
                        pending.append(lane.index - 1)   # lane.index is 1-based
                        continue
                    if not records_frozen:
                        records.append_lines(paths.fail, [record_line])
                    stats.failed += 1
                    _mark_failed(runtime, knowledge, lane.url)
                elif verdict.startswith("DEFER|"):
                    # Nothing is wrong with the link: it is either an e-hentai
                    # gallery whose original costs GP only because the clock is
                    # inside a peak window, or a host that just answered 429.
                    # The link stays in queue.txt and is retried when the window
                    # closes; a host in the payload waits with it.
                    payload = verdict[6:]
                    until_text, _, host = payload.partition("|")
                    try:
                        until = float(until_text)
                    except ValueError:
                        until = time.time() + 3600
                    waits = deferrals.get(record_line, 0) + 1
                    deferrals[record_line] = waits
                    if waits > DEFER_LIMIT:
                        # It waited its windows and came back to another one:
                        # the link is not throttled, it cannot be fetched. Park
                        # it in fail.txt so the pass stops re-running it (and
                        # stops announcing the windows) every few minutes.
                        if not records_frozen:
                            records.append_lines(paths.fail, [record_line])
                        stats.failed += 1
                        _mark_failed(runtime, knowledge, lane.url)
                        if host and host not in gave_up:
                            gave_up.add(host)
                            out(_line(
                                stamp,
                                f"{host}: waited {DEFER_LIMIT} window(s) and came "
                                "back - its links go to fail.txt.",
                                "red",
                            ))
                        continue
                    url = split_line(record_line)[0]
                    queued_canon.update(knowledge.keys(url))
                    if not records_frozen:
                        remaining.append(record_line)
                        if not settings.dry_run:
                            _save_queue(paths, remaining, ordered)
                    deferred[record_line] = max(
                        deferred.get(record_line, 0.0), until
                    )
                    if rows:
                        # Files saved before the 429 are on disk and recorded. The
                        # retry must skip them; with skip=enumerate it would write
                        # a numbered copy of each instead.
                        partial_urls.update(knowledge.keys(url))
                        # The rest of the post is still owed. fail.txt marks it
                        # incomplete, so a restart retries it as a partial
                        # (skip=true) instead of trusting the row as finished.
                        if not records_frozen and not any(
                            key in runtime.failed for key in knowledge.keys(url)
                        ):
                            records.append_lines(paths.fail, [record_line])
                            _mark_failed(runtime, knowledge, url)
                    if host:
                        if host not in quota_until:
                            message = (
                                f"{host}: its links wait until "
                                f"{time.strftime('%H:%M', time.localtime(until))}."
                            )
                            out(_line(stamp, message, "yellow"))
                            _log_line(stats.log, f"[{stamp()}] {message}")
                        quota_until[host] = max(quota_until.get(host, 0.0), until)
                    pending.append(lane.index - 1)   # lane.index is 1-based
                    continue
                elif verdict.startswith("QUOTA|"):
                    # The quota is per IP, so one answer applies to every link on
                    # the host. Park them for the window instead of failing each.
                    blocked = verdict[6:]
                    if not records_frozen:
                        records.append_lines(paths.fail, [record_line])
                    stats.failed += 1
                    _mark_failed(runtime, knowledge, lane.url)
                    if settings.quota_block_minutes > 0:
                        until = time.time() + settings.quota_block_minutes * 60
                        quota_until[blocked] = max(
                            quota_until.get(blocked, 0.0), until
                        )
                        out(_line(
                            stamp,
                            f"{blocked}: out of quota - its links wait until "
                            f"{time.strftime('%H:%M', time.localtime(until))} "
                            f"(quota_block_minutes = {settings.quota_block_minutes}).",
                            "yellow",
                        ))
                elif verdict == "OFFLINE":
                    if not records_frozen:
                        records.append_lines(paths.offline, [record_line])
                    stats.offline += 1
                    _mark_failed(runtime, knowledge, lane.url)
                elif verdict.startswith(("PREVIEW|", "PRIVATE|", "PENDING|", "INVALID|", "EMPTY|")):
                    # Nothing can be fetched now: the archive kept only
                    # thumbnails (PREVIEW), the video is private (PRIVATE), the
                    # archive has not imported the files yet (PENDING - the post
                    # text is saved with the link), the link itself is incomplete
                    # (INVALID), or the post has no files at all and only its
                    # text was kept (EMPTY). Park them in skip.txt: fail.txt is
                    # for errors a retry can still fix.
                    if not records_frozen:
                        records.append_lines(paths.skip, [record_line])
                    stats.parked += 1
                    _mark_skip(runtime, knowledge, lane.url)
                elif not verdict.startswith("OK|"):
                    if not records_frozen:
                        records.append_lines(paths.fail, [record_line])
                    stats.failed += 1
                    _mark_failed(runtime, knowledge, lane.url)
                else:
                    engine = verdict[3:]
                    stats.ok[engine] = stats.ok.get(engine, 0) + 1

                files = _files_summary(rows)
                if not files:
                    attempted = lane_status_tail(paths.lane_log(slot))[0]
                    if attempted and not attempted.lower().startswith(("http://", "https://")):
                        files = f"  -> {attempted}"
                done += 1
                # The file manifest and the lane's destination folder make the
                # finished line clickable: the name opens the file, "lane N"
                # opens the folder it landed in.
                made = _lane_files(paths.lane_files(slot))
                target_uri = paint.file_uri(made[0]) if len(made) == 1 else ""
                folder_uri = (
                    paint.file_uri(made[0].parent) if made
                    else _lane_folder_uri(paths, slot)
                )
                # One file logs its absolute path; several log the folder they
                # landed in (the creator folder is not derivable from a name), so
                # a reader - and the web panel - can open it without guessing.
                if len(made) == 1:
                    log_files = f"  -> {made[0]}"
                elif made:
                    log_files = f"{files} in {made[0].parent}"
                else:
                    log_files = files
                detail = f"{verdict}  {lane.url}{log_files}"
                _log_line(stats.log, f"[{stamp()}] {detail}")
                label = (
                    paint.link(f"lane {slot}", folder_uri) if folder_uri
                    else f"lane {slot}"
                )
                shown = (
                    paint.link(files, target_uri or folder_uri)
                    if files and (target_uri or folder_uri) else files
                )
                url_text = (
                    paint.lightgreen(lane.url)
                    if verdict.startswith("OK|")
                    else paint.yellow(lane.url)
                    if verdict.startswith("PREVIEW|")
                    else paint.lightred(lane.url)
                )
                out(_line(
                    stamp,
                    f"{done}/{len(ordered)}: {label}: {verdict}  {url_text}{shown}",
                ))
                if board:
                    board.set_done(
                        slot, lane.index, len(ordered), verdict, files,
                        folder=folder_uri, target=target_uri,
                    )

        if not settings.dry_run:
            merged_end = _fold(paths, runtime, knowledge, out, stamp)
            if merged_end:
                out(_line(
                    stamp,
                    f"archive: {merged_end} row(s) merged.",
                    "darkgray",
                ))

    finally:
        if board:
            board.stop()
    end = _local_now()
    elapsed = end - stats.started
    _log_line(
        stats.log,
        f"[{end:%Y-%m-%d %H:%M:%S}] Finished in {elapsed}. OK={stats.ok_total} "
        f"[{stats.engine_summary()}] FAILED={stats.failed} OFFLINE={stats.offline} "
        f"PARKED={stats.parked}",
    )
    out(_line(stamp, "Finished.", "green"))
    out(paint.darkgray(f"Run log: {stats.log}"))
    return stats


def _make_board(out) -> LaneBoard | None:
    """A live block only when the default printer is on an interactive console."""
    if out is say and sys.stdout.isatty():
        return LaneBoard()
    return None


def _run_worker(
    worker: Worker,
    url: str,
    dest: Path,
    flat: bool,
    dest_tpl: str,
    ignore: bool,
    lane_log: Path,
    result: Path,
    archive: Path,
    slot: int,
    *,
    spec: str = "",
    retry_partial: bool = False,
) -> None:
    try:
        worker.download(
            url, dest=dest, flat=flat, dest_tpl=dest_tpl, ignore_records=ignore,
            lane_log=lane_log, result=result, archive=archive, slot=slot,
            queue_spec=spec, retry_partial=retry_partial,
        )
    except Exception as exc:  # noqa: BLE001 - one URL must never kill the pass
        try:
            result.write_text("FAILED", encoding="utf-8")
        except OSError:
            pass
        try:
            with lane_log.open("a", encoding="utf-8", newline="") as fh:
                fh.write(f"[dredge] worker error: {exc}\r\n")
        except OSError:
            pass


def _verdict(path: Path) -> str:
    try:
        text = path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return "FAILED"
    return text or "FAILED"


def _archive_rows(path: Path) -> list[str]:
    try:
        return [line.strip() for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    except OSError:
        return []


def _files_summary(rows: list[str]) -> str:
    """What a finished link produced, short enough to read on the console.

    One file keeps its name; a post or gallery that produced several states how
    many instead, because a row of forty names tells nothing the count does not.
    """
    names: list[str] = []
    for row in rows:
        fields = row.split("\t")
        if len(fields) >= 3 and fields[2]:
            names.extend(n for n in fields[2].split(";") if n)
    names = list(dict.fromkeys(names))
    if not names:
        return ""
    if len(names) > 1:
        return f"  -> {len(names)} files"
    return "  -> " + names[0]


def _lane_files(path: Path) -> list[Path]:
    """Absolute paths the lane wrote, from its ``laneN.files`` manifest."""
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    return [Path(line.strip()) for line in lines if line.strip()]


def _read_path(path: Path, tail: int = 4096) -> Path | None:
    """The last path a lane published (its target file or its destination).

    laneN.target grows one line per file in a crawl, and the last line is the
    file being written now; only the tail is read so a 100k-line file costs
    nothing on every refresh.
    """
    try:
        with path.open("rb") as fh:
            fh.seek(0, 2)
            size = fh.tell()
            fh.seek(max(0, size - tail))
            chunk = fh.read().decode("utf-8", errors="replace")
    except OSError:
        return None
    lines = [line.strip() for line in chunk.splitlines() if line.strip()]
    if not lines:
        return None
    return Path(lines[-1])


def _lane_folder_uri(paths: Paths, slot: int) -> str:
    """Folder link for a running lane: the file's own folder, else the root.

    laneN.target holds the path the engine is about to write, so it already
    carries the creator subfolder the output template adds. laneN.dest is only
    the destination root, and is used until that path is known.
    """
    target = _read_path(paths.lane_target(slot))
    if target is not None:
        folder = paint.file_uri(target.parent)
        if folder:
            return folder
    here = _read_path(paths.lane_dest(slot))
    return paint.file_uri(here) if here else ""


def _warn_pages(rows: list[str], out, stamp, settings: Settings) -> None:
    """Warn when one URL wrote a pile of files - usually a page listing a rule
    mistook for a single post. ``warn_page_listing = off`` silences it."""
    if settings.warn_page_listing.strip().lower() in ("off", "no", "false", "0"):
        return
    for row in rows:
        fields = row.split("\t")
        if len(fields) >= 3 and fields[2]:
            count = len([n for n in fields[2].split(";") if n])
            if count > 8:
                out(_line(
                    stamp,
                    f"WARNING: one URL produced {count} files (looks like a page "
                    f"listing, not a single video): {fields[1]}",
                    "yellow",
                ))


def _settle(
    queued: set[str],
    runtime: Runtime,
    knowledge: Knowledge,
    line: str,
    verdict: str,
    rows: list[str],
) -> None:
    """A finished link leaves the queue; a successful one counts as downloaded.

    ``queued`` is what the clipboard check consults. Leaving a finished link in
    it made the next paste of that URL answer "already queued" for the rest of
    the pass, long after it had left queue.txt - and while it was in fact
    downloaded or failed.
    """
    url = split_line(line)[0]
    keys = knowledge.keys(url)
    queued.difference_update(keys)
    if not verdict.startswith(("OK|", "PARTIAL|")) or not rows:
        return
    runtime.seen.update(keys)
    ident = knowledge.seen_id(url)
    if ident:
        runtime.seen.add(ident)


def _mark_failed(runtime: Runtime, knowledge: Knowledge, url: str) -> None:
    keys = knowledge.keys(url)
    if not keys:
        return
    runtime.failed.update(keys)
    ident = knowledge.seen_id(keys[0])
    if ident:
        runtime.failed.add(ident)


def _partial_retry(runtime: Runtime, knowledge: Knowledge, url: str) -> bool:
    """A post that is both recorded (some files saved) and failed (fail.txt)."""
    keys = knowledge.keys(url)
    ident = knowledge.seen_id(keys[0]) if keys else ""

    def known(bag: set[str]) -> bool:
        return url in bag or any(key in bag for key in keys) or bool(ident and ident in bag)

    return known(runtime.failed) and known(runtime.seen)


def _mark_skip(runtime: Runtime, knowledge: Knowledge, url: str) -> None:
    """Count a link as skip.txt for the rest of the pass, without a re-read."""
    keys = knowledge.keys(url)
    if not keys:
        return
    runtime.skip_always.update(keys)
    ident = knowledge.seen_id(keys[0])
    if ident:
        runtime.skip_always.add(ident)


def flush_archive(runtime: Runtime, knowledge: Knowledge) -> int | None:
    """Fold ``fold-pending.tsv`` into ``downloads.tsv`` right now.

    Used when the user pauses: the rows of the downloads that just finished
    belong in the record before the files are touched, and a paused Dredge may
    not finish another lane for hours.
    """
    if runtime.settings.dry_run:
        return None
    return _fold(
        runtime.paths, runtime, knowledge, say,
        lambda: time.strftime("%H:%M:%S"),
    )


def _fold(
    paths: Paths,
    runtime: Runtime,
    knowledge: Knowledge,
    out,
    stamp,
) -> int | None:
    """Merge parked rows into downloads.tsv; ``None`` when it is locked.

    The merge replaces downloads.tsv atomically, which needs delete access to
    the old file. An editor holding it open (the files menu opens it in
    Notepad) refuses that, and the exception used to end the whole pass. The
    rows stay in fold-pending.tsv, so the next merge picks them up.
    """
    if runtime.settings.dry_run:
        return None
    try:
        merged = merge_pending(
            paths.fold_pending, paths.archive, runtime.seen, runtime.archived, knowledge
        )
    except OSError as exc:
        out(_line(
            stamp,
            "archive: downloads.tsv could not be written "
            f"({exc.strerror or exc}) - its rows are kept for the next merge.",
            "yellow",
        ))
        return None
    runtime.arc_sig = state.archive_signature(paths.archive)
    return merged.total


def _save_queue(paths: Paths, remaining: list[str], ordered: list[str]) -> None:
    """Rewrite queue.txt from ``remaining`` without dropping external edits.

    The menu's retry-failed action appends to queue.txt while a pass runs, and
    this rewrite happens on every lane completion - before the catch-up read
    that would adopt those lines. Writing ``remaining`` alone deleted links
    added in that window: they were gone from queue.txt, and fail.txt had
    already been emptied. Keep whatever is on disk that this pass never planned
    (``ordered``), so the next catch-up adopts it; finished links are not
    resurrected because they are still in ``ordered``.
    """
    known = set(ordered)
    try:
        on_disk = records.read_lines(paths.queue)
    except OSError:
        on_disk = []
    extra = [line for line in on_disk if line not in known]
    records.write_lines(paths.queue, remaining + extra if extra else remaining)


def _catch_up_queue(
    paths: Paths,
    knowledge: Knowledge,
    ordered: list[str],
    pending: list[int],
    remaining: list[str],
    queued_canon: set[str],
    settings,
    seen: set[str] | None = None,
) -> list[str]:
    """Pick up URLs written to queue.txt while this pass is running.

    The pass takes its plan once, but the menu's retry-failed action (and an
    edit of queue.txt) can add URLs while lanes are busy. Without this, the
    next completion rewrites queue.txt from ``remaining`` and the new lines
    would be dropped.

    An expanded listing is staged in ``queue-requeue.txt`` by the worker
    thread, which cannot append to queue.txt while the pass rewrites it. Those
    lines are moved into queue.txt here, before they are scheduled, so the
    queue always shows every link this pass is working on and a restart
    mid-pass resumes them.
    """
    if settings.dry_run:
        return []
    seen = seen or set()
    if paths.staged_queue.exists():
        fresh: list[str] = []
        batch: set[str] = set()
        for url in read_queue(paths.staged_queue):
            keys = knowledge.keys(split_line(url)[0])
            if not keys or any(
                key in queued_canon or key in seen or key in batch for key in keys
            ):
                continue
            batch.update(keys)
            fresh.append(url)
        if fresh:
            records.append_lines(paths.queue, fresh)
        try:
            paths.staged_queue.unlink()
        except OSError:
            pass
    added: list[str] = []
    for url in records.read_lines(paths.queue):
        keys = knowledge.keys(split_line(url)[0])
        if not keys or any(key in queued_canon or key in seen for key in keys):
            continue
        queued_canon.update(keys)
        ordered.append(url)
        pending.append(len(ordered) - 1)
        remaining.append(url)
        added.append(url)
    return added


def _capture(
    urls: list[str],
    queued: set[str],
    runtime: Runtime,
    knowledge: Knowledge,
    settings,
) -> tuple[list[str], dict[str, int]]:
    """Queue new clipboard URLs; also count why the others were left out.

    A copy that delivers the same link twice in one drain is dropped by key; a
    link that was already waiting is reported as such, which is a real answer to
    "what happened to my copy?".
    """
    added: list[str] = []
    rejected: dict[str, int] = {}
    batch: set[str] = set()

    def reject(reason: str) -> None:
        rejected[reason] = rejected.get(reason, 0) + 1

    for line in urls:
        url, _ = split_line(line)
        if not url.lower().startswith(("http://", "https://")):
            reject("not a URL")
            continue
        parts = urllib.parse.urlsplit(url)
        if parts.path in ("", "/") and not parts.query and not parts.fragment:
            # A bare host is a site's front page, not a download (a stray
            # "youtu.be" copy queued the whole home page).
            reject("site home page")
            continue
        keys = knowledge.keys(url)
        if not keys:
            reject("not a URL")
            continue
        if any(key in batch for key in keys):
            continue            # the same copy delivered twice in one drain
        batch.update(keys)
        if url in queued or any(key in queued for key in keys):
            reject("still in the queue")
            continue
        ident = knowledge.seen_id(keys[0])
        partial = _partial_retry(runtime, knowledge, url)
        if runtime.archive_check and not partial and (
            url in runtime.seen
            or any(key in runtime.seen for key in keys)
            or (ident and ident in runtime.seen)
        ):
            reject("already downloaded")
            continue
        if runtime.archive_check and (
            url in runtime.skip_always
            or any(key in runtime.skip_always for key in keys)
            or (ident and ident in runtime.skip_always)
        ):
            reject("in skip.txt")
            continue
        if runtime.archive_check and not settings.retry_failed and not partial and (
            url in runtime.failed
            or any(key in runtime.failed for key in keys)
            or (ident and ident in runtime.failed)
        ):
            reject("failed before")
            continue
        queued.update(keys)
        added.append(line)
    return added, rejected


def _serial(url: str, knowledge: Knowledge) -> bool:
    rule = knowledge.rule(url)
    return bool(rule and rule.serial)


def _lane_cap(url: str, knowledge: Knowledge) -> int:
    """How many lanes the host allows at once; ``0`` when it has no cap."""
    rule = knowledge.rule(url)
    if not rule or not rule.serial:
        return 0
    return max(1, rule.lanes)


def _take_next(
    pending: list[int],
    urls: list[str],
    active: dict[int, Lane],
    knowledge: Knowledge,
    blocked: dict[str, float] | None = None,
    deferred: dict[str, float] | None = None,
) -> int:
    # Lanes already running on a capped host ("serial", "serial=N"). Two hosts
    # that share one account quota ("e-hentai.org" / "exhentai.org") count as
    # one site everywhere else, so they do here too.
    running: dict[str, int] = {}
    for lane in active.values():
        if _lane_cap(lane.url, knowledge):
            name = quota_host(lane.url)
            running[name] = running.get(name, 0) + 1
    now = time.time()
    for pos, index in enumerate(pending):
        line = urls[index]
        url = split_line(line)[0]
        name = quota_host(url)
        cap = _lane_cap(url, knowledge)
        if cap and running.get(name, 0) >= cap:
            continue
        if blocked and blocked.get(name, 0.0) > now:
            continue        # its quota window is still open
        if deferred and deferred.get(line, 0.0) > now:
            continue        # its GP-free window has not opened yet
        pending.pop(pos)
        return index
    return -1


def _free_slot(active: dict[int, Lane], maximum: int) -> int | None:
    if maximum < 1:
        return None
    for slot in range(1, maximum + 1):
        if slot not in active:
            return slot
    return None


def _log_line(path: Path | None, line: str) -> None:
    if not path:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8", newline="") as fh:
            fh.write(line + "\r\n")
    except OSError:
        pass


def _sleep(
    seconds: float, runtime: Runtime, knowledge: Knowledge, board: LaneBoard | None = None
) -> None:
    from . import menu
    from .tui import show_dredge_menu, toggle_paused

    def open_menu() -> None:
        if board:
            board.stop()
        was_paused = runtime.paths.paused.exists()
        try:
            show_dredge_menu(runtime, knowledge)
        finally:
            if board:
                board.start()
            # The menu clears the screen: say where the run stands again.
            if was_paused and runtime.paths.paused.exists():
                stamp_text = paint.blue(f"[{time.strftime('%H:%M:%S')}]")
                say(f"{stamp_text} {paint.yellow(PAUSED_MESSAGE)}", runtime.paths)

    def toggle() -> None:
        stamp_text = paint.blue(f"[{time.strftime('%H:%M:%S')}]")
        try:
            paused, message = toggle_paused(runtime, knowledge)
        except OSError as exc:
            say(
                f"{stamp_text} {paint.red(f'pause failed: {exc}')}",
                runtime.paths,
            )
            return
        color = paint.yellow if paused else paint.green
        # Print above the live block instead of stopping it: Live.stop() writes
        # a newline and then erases its height, which overshoots and clears the
        # lines the run printed above the lanes.
        say(f"{stamp_text} {color(message)}", runtime.paths)

    menu.wait(seconds, open_menu, on_pause=toggle)
