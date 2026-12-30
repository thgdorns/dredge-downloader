"""The pass loop: take the queue, run the lanes, fold the rows, come back.

Threads run the worker in this process. The legacy script spawned a child
PowerShell per URL; a thread is enough here because every engine call is a
subprocess and the orchestrator only polls, so a slow engine cannot block it.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import threading
import time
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
from .engines import Engines, kill_lane_proc, lane_status, lane_status_tail
from .lanes import LaneBoard
from .plan import (
    build_plan,
    order_by_destination,
    read_queue,
    split_line,
)
from .tui import PAUSED_MESSAGE
from .urls import Knowledge
from .worker import Worker

# How often the free-space guard re-checks a destination already in use. The
# lane-start check cannot see a disk that fills while its own lanes run.
SPACE_RECHECK_SECONDS = 120
# How many deferral windows one link may wait through before it is failed. A 429
# and a GP window are real reasons to wait a few times; a host that redirects to
# a page the engine cannot read comes back every five minutes for ever.
DEFER_LIMIT = 3
# Engine failure lines copied to the run log after a failed verdict, so the
# log says *why* instead of only FAILED.  Covers yt-dlp/megatools "ERROR:",
# gallery-dl "[site][error]" and gdown/Drive messages and Python exceptions.
_ENGINE_ERROR_LINE = re.compile(
    r"(?i)^(?:ERROR|CRITICAL|FATAL)\b"
    r"|\[[\w.-]+\]\[error\]"
    r"|^Failed to (?:retrieve|download)\b"
    r"|^Cannot retrieve the public link\b"
    r"|^[\w.]+(?:Error|Exception):"
)


def _local_now() -> datetime:
    """Local wall-clock time, timezone-aware (records store local time)."""
    return datetime.now().astimezone()


def _begin_planning(paths: Paths) -> None:
    """Publish the planning marker the web panel shows as an indicator."""
    try:
        paths.planning.parent.mkdir(parents=True, exist_ok=True)
        paths.planning.write_text(
            f"{_local_now():%Y-%m-%d %H:%M:%S}\n", encoding="utf-8"
        )
    except OSError:
        pass


def _end_planning(paths: Paths) -> None:
    try:
        paths.planning.unlink()
    except OSError:
        pass


@dataclass
class Lane:
    slot: int
    url: str
    thread: threading.Thread
    result: Path
    archive: Path
    index: int = 0          # 1-based position in the queue, for the terminal
    line: str = ""          # the queue line: the URL plus any tab destination
    cancel: threading.Event = field(default_factory=threading.Event)
    dest_root: str = ""     # destination root this lane writes into
    requeue: bool = False   # cancelled for low space: keep its queue line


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
    runtime: Runtime, settings: Settings, out, stamp, log: Path | None = None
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
    message = f"{refreshed.fallback_note} ({path})."
    out(_line(stamp, message, "yellow"))
    _log_line(log, f"[{stamp()}] {message}")
    return refreshed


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

    urls = read_queue(paths.queue)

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

    plan_log = paths.logs / time.strftime("run-%Y%m%d-%H%M%S.log")
    planning_started = _local_now()
    planning_clock = time.perf_counter()
    _begin_planning(paths)
    try:
        _log_line(
            plan_log,
            f"[{planning_started:%Y-%m-%d %H:%M:%S}] planning started",
        )
        out(_line(stamp, f"planning {len(urls)} queue line(s)...", "darkgray"))
        settings = _fallback(runtime, settings, out, stamp, log=plan_log)

        # The panel moves a link out of fail.txt/offline.txt/later.txt and into
        # the queue from a second process. Those sets were built at startup, so
        # a pass that trusts them plans the just-requeued link as "failed
        # before" and drops it silently. Read the queue first, then re-read the
        # sets: a line already in the queue means its source file no longer
        # holds it, so the refresh cannot still see the link and drop it.
        state.update_failed_set(runtime, knowledge)

        if state.archive_signature(paths.archive) != runtime.arc_sig:
            state.update_archive_sets(runtime, knowledge)
        # _fold, not merge_pending: an editor holding downloads.tsv open makes
        # the replace fail, and that used to end the whole run
        # (crash-20261208-113943).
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
            # A URL in queue.txt was queued deliberately (and clipboard
            # queueing already applied the records check). The pass must not
            # drop it again because of downloads.tsv, fail/offline or later.txt.
            archive_check=False,
            retry_failed=settings.retry_failed,
            failed_specs=runtime.failed_specs,
            dedupe=False,
        )
        _log_line(
            plan_log,
            f"[{_local_now():%Y-%m-%d %H:%M:%S}] "
            f"dredge run - {len(plan.urls)} links queued",
        )
        if plan.dropped:
            # Make every queued line this pass removes visible, including in
            # the panel's run-log pane. The run log exists even when no links
            # are left to download, so removal is never silent on a restart.
            for dropped_url, reason in plan.dropped:
                message = f"Removed from queue: {dropped_url} ({reason})."
                out(_line(stamp, message, "red"))
                _log_line(plan_log, f"[{stamp()}] {message}")
        if plan.unusable:
            out(_line(
                stamp,
                f"{plan.unusable} unusable queue line(s) dropped (not an http(s) URL).",
                "yellow",
            ))
        if plan.skipped:
            out(_line(stamp, plan.summary(), "darkgray"))
            if not settings.dry_run:
                # Keep lines written after the snapshot above (the panel's
                # requeue or an edit of queue.txt) so the catch-up can adopt
                # them instead of this rewrite erasing them.
                _save_queue(paths, plan.urls, urls)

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
        planning_elapsed = time.perf_counter() - planning_clock
        _log_line(
            plan_log,
            f"[{_local_now():%Y-%m-%d %H:%M:%S}] "
            f"planning finished in {planning_elapsed:.2f} s",
        )
        out(_line(
            stamp, f"planning finished in {planning_elapsed:.2f} s.", "darkgray"
        ))
        if not ordered:
            _log_line(
                plan_log,
                f"[{_local_now():%Y-%m-%d %H:%M:%S}] Finished in 0:00:00. "
                "OK=0 [] FAILED=0 OFFLINE=0 PARKED=0",
            )
            return None
    finally:
        _end_planning(paths)

    out(paint.cyan("dredge v8 - multi-engine downloader"))
    out(_line(stamp, f"{len(ordered)} links queued."))

    stats = PassStats(total=len(ordered))
    stats.log = plan_log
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
    # Last (mtime_ns, size) seen by _catch_up_queue. An unchanged queue costs a
    # stat, not a full read on every pass-loop tick.
    queue_sig: list[tuple[int, int] | None] = [None]
    # Set when a pause is seen: the queue is written once more, then the four
    # text files are left alone for the rest of the pass (see the loop below).
    records_frozen = False
    resume_announced = False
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

    def stop_low_lanes() -> None:
        """Stop lanes writing to a drive below the free-space floor.

        They are marked for requeue: once fallback has moved the destinations,
        the finished-lane branch puts the link back in the queue so it runs
        again on the fallback drive instead of filling the old one.
        """
        threshold = settings.dest_fallback_below_gb
        for slot, lane in active.items():
            if lane.cancel.is_set() or not lane.dest_root:
                continue
            if free_gb(lane.dest_root) >= threshold:
                continue
            lane.requeue = True
            lane.cancel.set()
            kill_lane_proc(lane.thread)
            drive = str(Path(lane.dest_root).anchor).lower() or lane.dest_root
            message = (
                f"Stopping: lane {slot} on {drive} is below "
                f"{threshold:.0f} GB free - its link stays queued."
            )
            out(_line(stamp, message, "yellow"))
            _log_line(stats.log, f"[{stamp()}] {message}")

    board = _make_board(out)
    if board:
        board.set_pending(bool(records.read_lines(paths.clipboard)))
        board.start()
    try:
        while pending or active:
            # The panel's Lanes delete/skip writes state/cancel-lane-<slot>
            # with the row's URL. Consume it here, kill only that lane's
            # running engine, and let the finished-lane branch drop its queue
            # line without recording a failure.
            for marker in paths.state.glob("cancel-lane-*"):
                suffix = marker.name.removeprefix("cancel-lane-")
                if not suffix.isdigit():
                    continue
                try:
                    wanted = marker.read_text(encoding="utf-8", errors="replace").strip()
                except OSError:
                    wanted = ""
                try:
                    marker.unlink()
                except OSError:
                    pass
                lane = active.get(int(suffix))
                if lane is None:
                    continue
                if wanted and wanted not in (lane.url, lane.line):
                    wanted_keys = knowledge.keys(split_line(wanted)[0])
                    lane_keys = set(knowledge.keys(split_line(lane.url)[0]))
                    lane_keys.update(
                        knowledge.keys(split_line(lane.line)[0])
                    )
                    if not (wanted_keys & lane_keys):
                        continue
                lane.requeue = False
                lane.cancel.set()
                kill_lane_proc(lane.thread)
            paused = paths.paused.exists()
            if paused and not records_frozen:
                # A pause settles the four text files once and then leaves them
                # alone: everything still pending goes to queue.txt, then no
                # write of ours can land in queue.txt, fail.txt, later.txt or
                # offline.txt until the pass ends, so they can be opened and
                # edited without anything overwriting the edits.
                if not settings.dry_run:
                    _save_queue(paths, remaining, ordered)
                    # The rows of the lanes that finished belong in the record
                    # before the files are edited; the pause may last hours.
                    _fold(paths, runtime, knowledge, out, stamp)
                records_frozen = True
                resume_announced = False
                out(_line(stamp, PAUSED_MESSAGE, "yellow"))
            elif records_frozen and not paused and not resume_announced and active:
                # The panel lifts its own pause after a record edit; say so, or
                # the last console line stays "downloads paused" while the
                # webview (reading state/paused) already shows it running.
                resume_announced = True
                message = (
                    f"downloads resumed - waiting for {len(active)} active "
                    "lane(s) to finish before the next pass."
                )
                out(_line(stamp, message, "green"))
            if records_frozen and not active:
                # A pause always ends the pass: resuming re-reads the files, so
                # whatever was edited in the meantime is what gets downloaded.
                break
            if stop_space and not active:
                # Every drive is below the configured minimum: the pass ends as
                # soon as the lanes that were already running have finished.
                break
            expired_hosts: set[str] = set()
            if quota_until:
                now_quota = time.time()
                for name in [h for h, until in quota_until.items() if until <= now_quota]:
                    del quota_until[name]
                    expired_hosts.add(name)
                    message = f"{name}: wait window over - trying its links again."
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
                    # (hardcoded "e-hentai") line once per link. A DEFER with a
                    # host sets both maps, so skip the host already announced
                    # above instead of printing its window twice.
                    for name in sorted({
                        knowledge.quota_host(split_line(line)[0]) for line in expired
                    }):
                        if name in expired_hosts:
                            continue
                        message = f"{name}: its waiting links are free to download again."
                        out(_line(stamp, message, "green"))
                        _log_line(stats.log, f"[{stamp()}] {message}")
            if not settings.dry_run and (dest_roots or active):
                now_space = time.monotonic()
                if now_space - space_at >= SPACE_RECHECK_SECONDS:
                    space_at = now_space
                    threshold = settings.dest_fallback_below_gb
                    roots_now = set(dest_roots)
                    roots_now.update(
                        str(dest.path).lower()
                        for dest in settings.destinations.values()
                    )
                    roots_now.update(
                        lane.dest_root.lower()
                        for lane in active.values() if lane.dest_root
                    )
                    low = sorted(
                        root for root in roots_now
                        if free_gb(root) < threshold
                    )
                    fresh = [root for root in low if root not in full_dests]
                    for root in fresh:
                        full_dests.add(root)
                        free = free_gb(root)
                        drive = str(Path(root).anchor).lower() or root
                        if drive in space_warned:
                            continue
                        space_warned.add(drive)
                        if free < 0:
                            message = (
                                f"Stopping: drive {Path(root).anchor} is not "
                                "mounted - its links stay queued."
                            )
                        else:
                            message = (
                                f"Stopping: only {free:.0f} GB free on "
                                f"{Path(root).anchor} - its links stay queued."
                            )
                        out(_line(stamp, message, "yellow"))
                        _log_line(stats.log, f"[{stamp()}] {message}")
                    if fresh:
                        refreshed = _fallback(
                            runtime, settings, out, stamp, log=stats.log
                        )
                        if refreshed is not settings:
                            settings = refreshed
                            full_dests.clear()
                            space_checked.clear()
                    # Keep drives already below the floor marked full after a
                    # fallback switch; only the newly chosen drive is usable.
                    full_dests.update(low)
                    stop_low_lanes()
                    # Re-check after fallback moved destinations: the old
                    # primary may be below the floor while the fallback drive
                    # has room, which must not stop the whole pass.
                    roots_now = set(dest_roots)
                    roots_now.update(
                        str(dest.path).lower()
                        for dest in settings.destinations.values()
                    )
                    roots_now.update(
                        lane.dest_root.lower()
                        for lane in active.values() if lane.dest_root
                    )
                    if roots_now and all(
                        free_gb(root) < settings.dest_fallback_below_gb
                        for root in roots_now
                    ):
                        # Lanes already running are stopped and requeued; no
                        # new link starts, and the loop ends once they exit.
                        stop_for_space()
            queued_before = len(pending)
            while (
                len(active) < runtime.max_downloads and pending
                and not stop_space and not records_frozen
            ):
                if paths.paused.exists():
                    break       # let running lanes finish, start nothing new
                # The panel can change scanning or strict mode while this pass
                # is running; apply it to the next link this pass starts.
                state.refresh_live_options(runtime)
                index = _take_next(
                    pending, ordered, active, knowledge, quota_until, deferred,
                    per_site=int(settings.max_per_site or 0),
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
                    key = str(dest_root).lower()
                    if key in full_dests:
                        continue        # leave it in queue.txt; this pass skips it
                    last = space_checked.get(key, 0.0)
                    if (time.monotonic() - last) >= SPACE_RECHECK_SECONDS:
                        space_checked[key] = time.monotonic()
                        free = free_gb(dest_root)
                        if free < settings.dest_fallback_below_gb:
                            full_dests.add(key)
                            drive = str(dest_root.anchor).lower() or key
                            if drive not in space_warned:
                                space_warned.add(drive)
                                if free < 0:
                                    message = (
                                        f"Stopping: drive {dest_root.anchor} is not "
                                        "mounted - its links stay queued."
                                    )
                                else:
                                    message = (
                                        f"Stopping: only {free:.0f} GB free on "
                                        f"{dest_root.anchor} ({target.name}) - "
                                        "its links stay queued."
                                    )
                                out(_line(stamp, message, "yellow"))
                                _log_line(stats.log, f"[{stamp()}] {message}")
                            refreshed = _fallback(
                                runtime, settings, out, stamp, log=stats.log
                            )
                            if refreshed is not settings:
                                settings = refreshed
                                full_dests.clear()
                                space_checked.clear()
                                full_dests.add(key)
                                # Retry this link on the fallback destination.
                                pending.append(index)
                            stop_low_lanes()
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
                cancel = threading.Event()
                worker = Worker(
                    paths, settings, engines, knowledge,
                    filehosts=filehosts,
                    shorteners=load_domains(paths.shorteners),
                    strict_generic=runtime.strict_generic,
                    seen=runtime.seen,
                    skip_always=runtime.skip_always,
                    cancel=cancel,
                )
                thread = threading.Thread(
                    target=_run_worker,
                    args=(worker, url, dest_root, target.layout == "flat" or bool(override),
                          dest_tpl,
                          False, lane_log, lane_result, lane_archive, slot),
                    kwargs={
                        "spec": spec,
                        "base_dest": target.path,
                        "retry_partial": (
                            _partial_retry(runtime, knowledge, url)
                            or bool(partial_urls.intersection(knowledge.keys(url)))
                        ),
                    },
                    daemon=True,
                )
                active[slot] = Lane(
                    slot, url, thread, lane_result, lane_archive,
                    index + 1, line, cancel=cancel, dest_root=str(dest_root),
                )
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
                settings, runtime.seen, queue_sig=queue_sig,
                skip_always=runtime.skip_always,
            )
            if picked:
                out(_line(stamp, f"queue: +{len(picked)} URL(s) picked up.", "cyan"))
            now = time.monotonic()

            if board:
                board.ensure(range(1, runtime.max_downloads + 1), active)
                board.set_pending(bool(records.read_lines(paths.clipboard)))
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
                if lane.cancel.is_set() and lane.requeue:
                    # Stopped because its drive fell below the space floor.
                    # Keep the queue line and retry it with the destination
                    # settings after fallback moved to a drive with room.
                    record_line = lane.line or lane.url
                    if record_line not in remaining:
                        remaining.append(record_line)
                    queued_canon.update(
                        knowledge.keys(split_line(record_line)[0])
                    )
                    pending.append(lane.index - 1)   # lane.index is 1-based
                    if not settings.dry_run and not records_frozen:
                        _save_queue(paths, remaining, ordered)
                    message = (
                        f"lane {slot}: stopped for space - "
                        f"{lane.url} stays queued."
                    )
                    out(_line(stamp, message, "yellow"))
                    _log_line(stats.log, f"[{stamp()}] {message}")
                    if board:
                        board.idle(slot)
                        board.refresh()
                    continue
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
                if lane.cancel.is_set():
                    for key in knowledge.keys(split_line(record_line)[0]):
                        queued_canon.discard(key)
                    out(_line(stamp, f"cancelled: {paint.yellow(lane.url)}"))
                    _log_line(stats.log, f"[{stamp()}] CANCELLED  {lane.url}")
                    if board:
                        board.idle(slot)
                        board.refresh()
                    continue
                _settle(
                    queued_canon, runtime, knowledge, record_line, verdict, rows,
                    remaining=remaining,
                )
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
                elif verdict.startswith("INVALID|"):
                    # The link itself is malformed/incomplete (e.g. a MEGA URL
                    # missing its #key). It is retryable if the full link is
                    # found later, so it belongs in fail.txt, not offline.txt.
                    if not records_frozen:
                        records.append_lines(paths.fail, [record_line])
                    stats.failed += 1
                    _mark_failed(runtime, knowledge, lane.url)
                elif verdict.startswith((
                    "PARTIAL|", "PREVIEW|", "PRIVATE|", "PENDING|", "EMPTY|"
                )):
                    # Not complete yet: some files were saved with the rest
                    # still owed (PARTIAL), the archive kept only previews
                    # (PREVIEW), the video is private (PRIVATE), the archive has
                    # not imported the files yet (PENDING), or an older run
                    # parked an empty post as EMPTY. Park them in later.txt:
                    # later.txt is the list of links to return to when
                    # conditions are met.
                    if not records_frozen:
                        records.append_unique_lines(paths.skip, [record_line])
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
                reason = (
                    "" if verdict.startswith(("OK|", "PARTIAL|"))
                    else _engine_error(paths.lane_log(slot))
                )
                label = (
                    paint.link(f"lane {slot}", folder_uri) if folder_uri
                    else f"lane {slot}"
                )
                shown = (
                    paint.link(files, target_uri or folder_uri)
                    if files and (target_uri or folder_uri) else files
                )
                if reason:
                    suffix = f"  | {reason}" if log_files else f"  -> {reason}"
                    detail += suffix
                    shown += suffix
                _log_line(stats.log, f"[{stamp()}] {detail}")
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
    base_dest: Path | None = None,
    retry_partial: bool = False,
) -> None:
    try:
        worker.download(
            url, dest=dest, base_dest=base_dest, flat=flat, dest_tpl=dest_tpl,
            ignore_records=ignore,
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


def _engine_error(path: Path, tail_bytes: int = 65536) -> str:
    """The last engine error line in a lane log, for the run log line."""
    try:
        with path.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - tail_bytes))
            text = fh.read().decode("utf-8", "replace")
    except OSError:
        return ""
    detail = ""
    for raw in text.splitlines():
        line = " ".join(raw.replace("\r", " ").split())
        if line and _ENGINE_ERROR_LINE.search(line):
            detail = line
    if len(detail) > 500:
        detail = detail[:497].rstrip() + "..."
    return detail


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
    """Absolute paths the lane wrote, from its ``laneN.files`` manifest.

    A fallback engine tier can append the same path again (yt-dlp then
    yt-dlp-generic); duplicates must not make one file look like a batch.
    """
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    return list(dict.fromkeys(Path(line.strip()) for line in lines if line.strip()))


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
    mistook for a single post. ``warn_page_listing = N`` sets the count; 0 is off."""
    threshold = int(settings.warn_page_listing or 0)
    if threshold <= 0:
        return
    for row in rows:
        fields = row.split("\t")
        if len(fields) >= 3 and fields[2]:
            count = len([n for n in fields[2].split(";") if n])
            if count >= threshold:
                out(_line(
                    stamp,
                    f"WARNING: one URL produced {count} files (looks like a page "
                    f"listing, not a single video): {fields[1]}",
                    "yellow",
                ))


def _clear_skip(runtime: Runtime, knowledge: Knowledge, line: str) -> None:
    """Remove a completed URL from later.txt and the in-memory parked set."""
    url = split_line(line)[0]
    keys = knowledge.keys(url)
    if not keys:
        return
    ident = knowledge.seen_id(url)
    wanted = set(keys)
    if ident:
        wanted.add(ident)
    if not any(key in runtime.skip_always for key in wanted):
        return
    runtime.skip_always.difference_update(keys)
    if ident:
        runtime.skip_always.discard(ident)
    try:
        lines = records.read_lines(runtime.paths.skip)
    except OSError:
        return
    doomed: list[str] = []
    for parked in lines:
        parked_url = split_line(parked)[0]
        parked_keys = set(knowledge.keys(parked_url))
        parked_ident = knowledge.seen_id(parked_url)
        if parked_ident:
            parked_keys.add(parked_ident)
        if parked_keys & wanted:
            doomed.append(parked)
    if doomed:
        records.remove_lines(runtime.paths.skip, doomed)


def _settle(
    queued: set[str],
    runtime: Runtime,
    knowledge: Knowledge,
    line: str,
    verdict: str,
    rows: list[str],
    remaining: list[str] | None = None,
) -> None:
    """A finished link leaves the queue; a successful one counts as downloaded.

    ``queued`` is what the clipboard check consults. Leaving a finished link in
    it made the next paste of that URL answer "already queued" for the rest of
    the pass, long after it had left queue.txt - and while it was in fact
    downloaded or failed.
    """
    url = split_line(line)[0]
    keys = knowledge.keys(url)
    # Duplicate queue lines are allowed. While another copy of the same link
    # is still waiting, its keys stay in ``queued`` so the catch-up read does
    # not mistake the remaining queue line for a newly added URL and re-add it.
    duplicate_waiting = bool(remaining) and any(
        set(keys).intersection(knowledge.keys(split_line(other)[0]))
        for other in remaining
    )
    if not duplicate_waiting:
        queued.difference_update(keys)
    if verdict.startswith("OK|"):
        # A retried pending/locked post that finally completed is no longer
        # parked; drop it from later.txt exactly when the row is recorded.
        _clear_skip(runtime, knowledge, line)
    if not verdict.startswith(("OK|", "PARTIAL|", "PENDING|")) or not rows:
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
    """A post recorded with some files saved whose rest is still owed.

    The remaining files sit in fail.txt (a failed attempt) or later.txt (locked/
    pending content). Either way the retry must use skip=true so already saved
    files are not downloaded again.
    """
    keys = knowledge.keys(url)
    ident = knowledge.seen_id(keys[0]) if keys else ""

    def known(bag: set[str]) -> bool:
        return url in bag or any(key in bag for key in keys) or bool(ident and ident in bag)

    return (known(runtime.failed) or known(runtime.skip_always)) and known(runtime.seen)


def _mark_skip(runtime: Runtime, knowledge: Knowledge, url: str) -> None:
    """Count a link as later.txt for the rest of the pass, without a re-read."""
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
    planned_urls = {split_line(line)[0] for line in known}
    try:
        on_disk = records.read_lines(paths.queue)
    except OSError:
        on_disk = []
    # A plan line can gain a destination from fail.txt (a plain queued URL
    # retried with the failed line's author folder), so the raw line left on
    # disk is the link this pass just finished, not an external edit. Matching
    # only the whole line kept it queued and resurrected it every pass.
    extra = [
        line for line in on_disk
        if line not in known and split_line(line)[0] not in planned_urls
    ]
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
    queue_sig: list[tuple[int, int] | None] | None = None,
    skip_always: set[str] | None = None,
) -> list[str]:
    """Pick up URLs written to queue.txt while this pass is running.

    The pass takes its plan once, but the menu's retry-failed action (and an
    edit of queue.txt) can add URLs while lanes are busy. Without this, the
    next completion rewrites queue.txt from ``remaining`` and the new lines
    would be dropped. Queue lines added by the user are always adopted; only
    auto-expanded staged listings still skip bodies the archive already holds,
    unless they are parked for a partial retry.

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
            if not keys or any(key in queued_canon or key in batch for key in keys):
                continue
            # A recorded post normally means already downloaded. The exception
            # is a parked partial/locked post (recorded + later.txt): retrying it
            # with skip=true fetches only the files still owed.
            if any(key in seen for key in keys) and not (
                skip_always and any(key in skip_always for key in keys)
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
    if queue_sig is not None:
        try:
            stat = paths.queue.stat()
            sig = (stat.st_mtime_ns, stat.st_size)
        except OSError:
            sig = None
        if sig == queue_sig[0]:
            return []
        queue_sig[0] = sig
    added: list[str] = []
    for url in records.read_lines(paths.queue):
        keys = knowledge.keys(split_line(url)[0])
        if not keys or any(key in queued_canon for key in keys):
            continue
        queued_canon.update(keys)
        ordered.append(url)
        pending.append(len(ordered) - 1)
        remaining.append(url)
        added.append(url)
    return added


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
    per_site: int = 0,
) -> int:
    # Lanes already running on a capped host ("serial", "serial=N"). Two hosts
    # that share one account quota ("e-hentai.org" / "exhentai.org") count as
    # one site everywhere else, so they do here too. per_site > 0 caps every
    # host at that many lanes (0 = no global cap); all running lanes count.
    running: dict[str, int] = {}
    for lane in active.values():
        if per_site > 0 or _lane_cap(lane.url, knowledge):
            name = knowledge.quota_host(lane.url)
            running[name] = running.get(name, 0) + 1
    now = time.time()
    for pos, index in enumerate(pending):
        line = urls[index]
        url = split_line(line)[0]
        name = knowledge.quota_host(url)
        rule_cap = _lane_cap(url, knowledge)
        cap = (
            min(rule_cap, per_site) if rule_cap and per_site > 0
            else rule_cap or per_site
        )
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
    # Pick up live switches (scan_links, clipboard_monitor, records/strict)
    # every tick, not only when the next link is dispatched, so a panel toggle
    # takes effect during a pass.
    state.refresh_live_options(runtime)
