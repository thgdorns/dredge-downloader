import threading
import time
from pathlib import Path

import pytest

from dredge import orchestrator, records, state
from dredge.config import Paths, Runtime, Settings
from dredge.orchestrator import (
    Lane,
    _catch_up_queue,
    _fallback,
    _files_summary,
    _fold,
    _free_slot,
    _settle,
    _take_next,
    run_pass,
)
from dredge.panel import actions
from dredge.sites import MirrorTable, SiteRule, parse_rule
from dredge.urls import Knowledge


@pytest.fixture(autouse=True)
def _plenty_of_space(monkeypatch):
    """Keep the pass-loop tests independent of the runner's free disk space."""
    monkeypatch.setattr(orchestrator, "free_gb", lambda path: 100.0)
    monkeypatch.setattr(orchestrator, "apply_fallback", lambda settings: settings)


def test_removed_queue_lines_are_logged_red_in_terminal_and_run_log(
    tmp_path, monkeypatch
):
    """Unusable lines are removed, but a known-failed queue line is deliberate.

    The clipboard records check decides what may enter queue.txt; a URL
    already there is dispatched even when fail.txt also lists it.
    """
    paths = Paths(tmp_path)
    paths.ensure()
    settings = Settings.load(
        paths, dest_default=tmp_path / "dest", max_downloads=1,
        no_capture=True, progress_every_seconds=0,
    )
    records.write_lines(paths.queue, [
        "https://example.com/gone",
        "junk",
        "https://example.com",
    ])
    records.write_lines(paths.fail, ["https://example.com/gone"])
    monkeypatch.setattr(orchestrator.paint, "enabled", lambda: True)
    monkeypatch.setattr(orchestrator, "Worker", FakeWorker)

    messages: list[str] = []
    result = run_pass(
        Runtime(paths, settings),
        Knowledge({}, SiteRule(host="*"), MirrorTable()),
        orchestrator.Engines(),
        out=messages.append,
    )

    assert result is not None
    assert result.ok_total == 1
    removed = [line for line in messages if "Removed from queue:" in line]
    assert not any("https://example.com/gone" in line for line in removed)
    assert any("junk" in line and "not a usable http(s) URL" in line for line in removed)
    assert any("https://example.com" in line and "bare host" in line for line in removed)
    assert all("\x1b[31mRemoved from queue:" in line for line in removed)

    logs = sorted(paths.logs.glob("run-*.log"), key=lambda p: p.stat().st_mtime)
    assert logs
    text = logs[-1].read_text(encoding="utf-8")
    assert "dredge run - 1 links queued" in text
    assert "Removed from queue: https://example.com/gone" not in text
    assert "Removed from queue: junk (not a usable http(s) URL)." in text
    assert "Finished in" in text


def test_planning_logs_start_finish_without_dropping_duplicates(
    tmp_path, monkeypatch
):
    paths = Paths(tmp_path)
    paths.ensure()
    settings = Settings.load(
        paths, dest_default=tmp_path / "dest", max_downloads=1,
        no_capture=True, progress_every_seconds=0,
    )
    duplicate = "https://example.com/a"
    records.write_lines(paths.queue, [duplicate])
    records.write_lines(paths.fail, [duplicate])
    paths.archive.write_text(
        "2026-12-10 10:00:00\thttps://example.com/other\tb.mp4\t1\n",
        encoding="utf-8",
    )
    queue_during_archive: list[list[str]] = []
    real_update = state.update_archive_sets

    def spy_update(runtime, knowledge):
        queue_during_archive.append(records.read_lines(paths.queue))
        return real_update(runtime, knowledge)

    marker_seen: list[bool] = []
    real_fold = orchestrator._fold

    def spy_fold(*args, **kwargs):
        marker_seen.append(paths.planning.exists())
        return real_fold(*args, **kwargs)

    monkeypatch.setattr(state, "update_archive_sets", spy_update)
    monkeypatch.setattr(orchestrator, "_fold", spy_fold)
    monkeypatch.setattr(orchestrator, "Worker", FakeWorker)

    result = run_pass(
        Runtime(paths, settings),
        Knowledge({}, SiteRule(host="*"), MirrorTable()),
        orchestrator.Engines(),
        out=lambda message: None,
    )

    assert result is not None
    assert result.ok_total == 1
    assert queue_during_archive == [[duplicate]]
    assert marker_seen[0] is True
    assert not paths.planning.exists()
    logs = sorted(paths.logs.glob("run-*.log"), key=lambda p: p.stat().st_mtime)
    text = logs[-1].read_text(encoding="utf-8")
    assert "planning started" in text
    assert "planning finished in" in text
    assert "duplicate queue line" not in text
    assert "known failed" not in text


def test_fallback_rechecks_drive_space(tmp_path, monkeypatch):
    from dredge import destinations

    settings = Settings.load(
        Paths(tmp_path),
        dest_default=Path("D:/Downloads"),
        dest_fallback=("G:",),
        dest_fallback_below_gb=20,
    )
    runtime = Runtime(Paths(tmp_path), settings)
    monkeypatch.setattr(
        destinations,
        "free_gb",
        lambda path: 5.0 if str(path).upper().startswith("D:") else 100.0,
    )
    monkeypatch.setattr(orchestrator, "apply_fallback", destinations.apply_fallback)

    messages: list[str] = []
    refreshed = _fallback(runtime, settings, messages.append, lambda: "12:00:00")

    assert refreshed is not settings
    assert str(refreshed.destinations["default"].path).upper().startswith("G:")
    assert runtime.settings is refreshed
    assert any("writing to G:" in message for message in messages)


def test_the_space_guard_reruns_while_lanes_are_busy(tmp_path, monkeypatch):
    """A pass that fills the disk itself must still notice and switch drives.

    The lane-start check only runs when a link is dispatched. When the queue's
    remaining links were all dispatched while there was room, the disk fills
    during the pass and nothing ever checks again - the pass then hangs on
    lanes that cannot write and the fallback drive is never used.
    """
    import time as _time

    from dredge import destinations

    free = {"gb": 100.0}

    class FillingWorker:
        """Stands in for the engine: the disk drops below the guard mid-lane."""

        def __init__(self, *args, **kwargs) -> None:
            pass

        def download(self, url, *, dest, flat, dest_tpl, ignore_records,
                     lane_log, result, archive, slot, **kwargs):
            free["gb"] = 0.5          # the lane itself filled the disk
            _time.sleep(1.5)
            Path(result).write_text("OK|gallery-dl", encoding="utf-8")
            return "OK|gallery-dl"

    paths = Paths(tmp_path)
    paths.ensure()
    settings = Settings.load(
        paths, dest_default=tmp_path / "dest", max_downloads=1,
        no_capture=True, progress_every_seconds=0,
        dest_fallback=("G:",), dest_fallback_below_gb=20,
    )
    records.write_lines(paths.queue, ["https://example.com/slow"])

    def space(path) -> float:
        first = str(path)[0].upper()
        return free["gb"] if first == str(tmp_path)[0].upper() else 100.0

    monkeypatch.setattr(orchestrator, "Worker", FillingWorker)
    monkeypatch.setattr(orchestrator, "SPACE_RECHECK_SECONDS", 0)
    monkeypatch.setattr(orchestrator, "free_gb", space)
    monkeypatch.setattr(orchestrator, "apply_fallback", destinations.apply_fallback)
    monkeypatch.setattr(destinations, "free_gb", space)

    runtime = Runtime(paths, settings)
    messages: list[str] = []
    stats = run_pass(
        runtime, Knowledge({}, SiteRule(host="*"), MirrorTable()),
        orchestrator.Engines(), out=messages.append,
    )

    assert any("Stopping: only 0 GB free" in message for message in messages)
    assert str(runtime.settings.destinations["default"].path)[0].upper() == "G"
    assert not stats.stopped_for_space


def test_dispatch_uses_the_configured_fallback_threshold(tmp_path, monkeypatch):
    """The lane-start guard honours dest_fallback_below_gb, not a fixed 10 GB."""
    from dredge import destinations

    paths = Paths(tmp_path)
    paths.ensure()
    settings = Settings.load(
        paths, dest_default=tmp_path / "dest", max_downloads=1,
        no_capture=True, progress_every_seconds=0,
        dest_fallback=("G:",), dest_fallback_below_gb=20,
    )
    records.write_lines(paths.queue, ["https://example.com/good"])
    primary = str(tmp_path)[0].upper()

    def space(path) -> float:
        return 9.0 if str(path)[0].upper() == primary else 100.0

    seen: list[Path] = []

    class RecordingWorker(FakeWorker):
        def download(self, url, **kwargs):
            seen.append(Path(kwargs["dest"]))
            return super().download(url, **kwargs)

    monkeypatch.setattr(orchestrator, "Worker", RecordingWorker)
    monkeypatch.setattr(orchestrator, "free_gb", space)
    monkeypatch.setattr(orchestrator, "apply_fallback", destinations.apply_fallback)
    monkeypatch.setattr(destinations, "free_gb", space)

    runtime = Runtime(paths, settings)
    stats = run_pass(
        runtime, Knowledge({}, SiteRule(host="*"), MirrorTable()),
        orchestrator.Engines(), out=lambda message: None,
    )

    assert len(seen) == 1
    assert seen[0].drive.upper() == "G:"
    assert stats.ok.get("gallery-dl") == 1
    assert not stats.failed


def test_a_running_lane_is_requeued_to_the_fallback_drive(tmp_path, monkeypatch):
    """A lane on a drive that drops below the floor stops and retries elsewhere.

    Letting it run to completion is what filled E: to 0 GB and failed with
    'No space left on device'; its queue line must stay queued and run again
    on the fallback drive, with the switch visible in the run log.
    """
    from dredge import destinations

    free = {"gb": 100.0}
    calls: list[Path] = []

    class DroppingWorker:
        def __init__(self, *args, **kwargs) -> None:
            self.cancel = kwargs.get("cancel")

        def download(self, url, *, dest, flat, dest_tpl, ignore_records,
                     lane_log, result, archive, slot, **kwargs):
            calls.append(Path(dest))
            if len(calls) == 1:
                free["gb"] = 0.5      # this lane drops the drive below the floor
                self.cancel.wait(10)
                Path(result).write_text("CANCELLED", encoding="utf-8")
                return "CANCELLED"
            Path(result).write_text("OK|gallery-dl", encoding="utf-8")
            Path(archive).write_text(
                f"2026-01-01 00:00:00\turl:{url}\tclip.mp4\t200000\r\n",
                encoding="utf-8",
            )
            return "OK|gallery-dl"

    paths = Paths(tmp_path)
    paths.ensure()
    settings = Settings.load(
        paths, dest_default=tmp_path / "dest", max_downloads=1,
        no_capture=True, progress_every_seconds=0,
        dest_fallback=("G:",), dest_fallback_below_gb=20,
    )
    records.write_lines(paths.queue, ["https://example.com/good"])
    primary = str(tmp_path)[0].upper()

    def space(path) -> float:
        return free["gb"] if str(path)[0].upper() == primary else 100.0

    monkeypatch.setattr(orchestrator, "Worker", DroppingWorker)
    monkeypatch.setattr(orchestrator, "SPACE_RECHECK_SECONDS", 0)
    monkeypatch.setattr(orchestrator, "free_gb", space)
    monkeypatch.setattr(orchestrator, "apply_fallback", destinations.apply_fallback)
    monkeypatch.setattr(destinations, "free_gb", space)

    runtime = Runtime(paths, settings)
    stats = run_pass(
        runtime, Knowledge({}, SiteRule(host="*"), MirrorTable()),
        orchestrator.Engines(), out=lambda message: None,
    )

    assert len(calls) == 2
    assert calls[0].drive.upper() != "G:"
    assert calls[1].drive.upper() == "G:"
    assert stats.ok.get("gallery-dl") == 1
    assert not stats.failed
    assert records.read_lines(paths.queue) == []
    assert not paths.fail.exists() or records.read_lines(paths.fail) == []
    run_logs = sorted((tmp_path / "logs").glob("run-*.log"))
    text = run_logs[-1].read_text(encoding="utf-8")
    assert "writing to G:" in text
    assert "stays queued" in text


def test_an_auth_verdict_runs_the_login_flow_and_retries_once(tmp_path, monkeypatch):
    """AUTH|site stops the board, runs the flow, and retries the same link."""
    calls: list[str] = []

    class AuthWorker:
        runs = 0

        def __init__(self, *args, **kwargs) -> None:
            pass

        def download(self, url, *, result, **kwargs):
            AuthWorker.runs += 1
            verdict = "AUTH|pixiv" if AuthWorker.runs == 1 else "OK|gallery-dl"
            Path(result).write_text(verdict, encoding="utf-8")
            return verdict

    paths = Paths(tmp_path)
    paths.ensure()
    settings = Settings.load(
        paths, dest_default=tmp_path / "dest", max_downloads=1,
        no_capture=True, progress_every_seconds=0,
    )
    records.write_lines(paths.queue, ["https://www.pixiv.net/artworks/1"])
    monkeypatch.setattr(orchestrator, "Worker", AuthWorker)
    board = FakeBoard()

    def fake_authorize(engines, site, p):
        calls.append(site)
        # the pass starts the board once, so equal counters = stopped right now
        assert board.stopped >= board.started
        return True

    monkeypatch.setattr(orchestrator, "_authorize", fake_authorize)
    monkeypatch.setattr(orchestrator, "_make_board", lambda out: board)

    runtime = Runtime(paths, settings)
    messages: list[str] = []
    run_pass(
        runtime, Knowledge({}, SiteRule(host="*"), MirrorTable()),
        orchestrator.Engines(), out=messages.append,
    )

    assert calls == ["pixiv"]          # the flow ran exactly once
    assert AuthWorker.runs == 2        # the link was retried
    assert any("authorized" in message for message in messages)
    assert not paths.fail.exists()     # the retry succeeded, so nothing failed


def test_a_second_auth_verdict_for_the_same_site_fails_without_a_flow(
    tmp_path, monkeypatch
):
    """A cancelled flow must not loop: the retry is the only second chance."""
    calls: list[str] = []

    class AlwaysAuthWorker:
        def __init__(self, *args, **kwargs) -> None:
            pass

        def download(self, url, *, result, **kwargs):
            Path(result).write_text("AUTH|pixiv", encoding="utf-8")
            return "AUTH|pixiv"

    paths = Paths(tmp_path)
    paths.ensure()
    settings = Settings.load(
        paths, dest_default=tmp_path / "dest", max_downloads=1,
        no_capture=True, progress_every_seconds=0,
    )
    records.write_lines(paths.queue, ["https://www.pixiv.net/artworks/1"])
    monkeypatch.setattr(orchestrator, "Worker", AlwaysAuthWorker)
    monkeypatch.setattr(
        orchestrator, "_authorize",
        lambda engines, site, p: (calls.append(site), False)[1],
    )
    monkeypatch.setattr(orchestrator, "_make_board", lambda out: None)

    runtime = Runtime(paths, settings)
    run_pass(
        runtime, Knowledge({}, SiteRule(host="*"), MirrorTable()),
        orchestrator.Engines(), out=lambda message: None,
    )

    assert calls == ["pixiv"]                      # offered only once
    assert paths.fail.exists()                     # the retry was recorded
    assert "artworks/1" in paths.fail.read_text(encoding="utf-8")


def test_a_link_appended_mid_pass_survives_the_queue_rewrite(
    tmp_path, monkeypatch
):
    """Menu 1->2 appends to queue.txt while lanes run.

    The rewrite after every lane completion used to happen before the catch-up
    read, so a link added in that window was written out of queue.txt and never
    scheduled - gone from both queue.txt and fail.txt (which retry-failed had
    already emptied).
    """
    seen: list[str] = []

    class AppendingWorker:
        appended = False

        def __init__(self, *args, **kwargs) -> None:
            pass

        def download(self, url, *, result, **kwargs):
            seen.append(url)
            if not AppendingWorker.appended:
                AppendingWorker.appended = True
                records.append_lines(paths.queue, ["https://example.com/second"])
            Path(result).write_text("OK|gallery-dl", encoding="utf-8")
            return "OK|gallery-dl"

    paths = Paths(tmp_path)
    paths.ensure()
    settings = Settings.load(
        paths, dest_default=tmp_path / "dest", max_downloads=1,
        no_capture=True, progress_every_seconds=0,
    )
    records.write_lines(paths.queue, ["https://example.com/first"])
    monkeypatch.setattr(orchestrator, "Worker", AppendingWorker)
    monkeypatch.setattr(orchestrator, "_make_board", lambda out: None)

    run_pass(
        Runtime(paths, settings),
        Knowledge({}, SiteRule(host="*"), MirrorTable()),
        orchestrator.Engines(), out=lambda message: None,
    )

    assert seen == ["https://example.com/first", "https://example.com/second"]
    assert "second" not in paths.queue.read_text(encoding="utf-8")


def test_the_page_listing_warning_can_be_turned_off(tmp_path):
    """A pixiv gallery legitimately writes a dozen files for one URL."""
    names = ";".join(f"file{i}.jpg" for i in range(12))
    rows = [f"2026-11-07 12:00:00\tsite.example/post/1\t{names}"]
    paths = Paths(tmp_path)

    on = Settings.load(paths)
    off = Settings.load(paths, warn_page_listing=0)
    higher = Settings.load(paths, warn_page_listing=12)

    messages: list[str] = []
    orchestrator._warn_pages(rows, messages.append, lambda: "12:00:00", on)
    assert any("looks like a page listing" in message for message in messages)

    messages.clear()
    orchestrator._warn_pages(rows, messages.append, lambda: "12:00:00", higher)
    assert any("looks like a page listing" in message for message in messages)

    messages.clear()
    orchestrator._warn_pages(rows, messages.append, lambda: "12:00:00", off)
    assert messages == []


def test_the_page_listing_setting_is_read_from_the_config_file(tmp_path):
    paths = Paths(tmp_path)
    paths.ensure()
    paths.config.mkdir(parents=True, exist_ok=True)
    (paths.config / "dredge.conf").write_text(
        "warn_page_listing = off\n", encoding="utf-8"
    )
    assert Settings.load(paths).warn_page_listing == 0

    (paths.config / "dredge.conf").write_text(
        "warn_page_listing = 12\n", encoding="utf-8"
    )
    assert Settings.load(paths).warn_page_listing == 12

    (paths.config / "dredge.conf").write_text(
        "warn_page_listing = on\n", encoding="utf-8"
    )
    assert Settings.load(paths).warn_page_listing == 8


def test_one_quota_answer_parks_the_whole_host(tmp_path, monkeypatch):
    """MEGA's quota is per IP, so one 509 means the rest would fail too.

    The pass must stop dispatching that host instead of burning every link into
    fail.txt, and leave them queued for when the window ends.
    """
    seen: list[str] = []

    class QuotaWorker:
        def __init__(self, *args, **kwargs) -> None:
            pass

        def download(self, url, *, result, **kwargs):
            seen.append(url)
            Path(result).write_text("QUOTA|mega.nz", encoding="utf-8")
            paths.paused.touch()      # ends the pass so the test can finish
            return "QUOTA|mega.nz"

    paths = Paths(tmp_path)
    paths.ensure()
    settings = Settings.load(
        paths, dest_default=tmp_path / "dest", max_downloads=1,
        no_capture=True, progress_every_seconds=0,
    )
    records.write_lines(paths.queue, [
        "https://mega.nz/file/first#key",
        "https://mega.nz/file/second#key",
    ])
    monkeypatch.setattr(orchestrator, "Worker", QuotaWorker)
    monkeypatch.setattr(orchestrator, "_make_board", lambda out: None)

    messages: list[str] = []
    run_pass(
        Runtime(paths, settings),
        Knowledge({}, SiteRule(host="*"), MirrorTable()),
        orchestrator.Engines(), out=messages.append,
    )

    assert seen == ["https://mega.nz/file/first#key"]    # the second never ran
    assert any("out of quota" in message for message in messages)
    assert "file/second" in paths.queue.read_text(encoding="utf-8")
    assert "file/first" in paths.fail.read_text(encoding="utf-8")
    paths.paused.unlink(missing_ok=True)


def test_zero_lanes_are_clamped_to_one(tmp_path):
    settings = Settings.load(Paths(tmp_path), max_downloads=0)
    runtime = Runtime(Paths(tmp_path), settings)
    assert runtime.max_downloads == 1


def test_free_slot_refuses_a_zero_lane_pool():
    assert _free_slot({}, 0) is None
    assert _free_slot({}, 2) == 1
    assert _free_slot({1: None, 2: None}, 2) is None


def serial_knowledge() -> Knowledge:
    return Knowledge(
        rules={"example.com": parse_rule("example.com serial")},
        global_rule=SiteRule(host="*"),
        mirrors=MirrorTable(),
    )


def lane(url: str) -> Lane:
    return Lane(
        slot=1,
        url=url,
        thread=threading.Thread(),
        result=Path("lane1.result"),
        archive=Path("lane1.archive"),
    )


def test_a_serial_host_is_not_crawled_by_two_lanes():
    urls = ["https://example.com/b", "https://other.example/c"]
    pending = [0, 1]
    active = {1: lane("https://example.com/a")}
    index = _take_next(pending, urls, active, serial_knowledge())
    assert index == 1
    assert pending == [0]


def test_max_per_site_caps_every_host_at_the_configured_lanes():
    urls = ["https://example.com/b", "https://other.example/c"]
    pending = [0, 1]
    active = {1: lane("https://example.com/a")}
    index = _take_next(
        pending, urls, active, serial_knowledge(), per_site=1
    )
    assert index == 1
    assert pending == [0]

    # another host running does not block example.com
    pending = [0, 1]
    active = {1: lane("https://third.example/a")}
    assert _take_next(
        pending, urls, active, serial_knowledge(), per_site=1
    ) == 0

    # a cap above one lets a non-serial site run two lanes at once
    other_urls = ["https://other.example/b", "https://third.example/c"]
    pending = [0, 1]
    active = {1: lane("https://other.example/a")}
    assert _take_next(
        pending, other_urls, active, serial_knowledge(), per_site=2
    ) == 0

    # 0 keeps the old behaviour for a non-serial host
    pending = [0, 1]
    index = _take_next(pending, other_urls, active, serial_knowledge())
    assert index == 0


def test_a_non_serial_host_keeps_the_queue_order():
    urls = ["https://example.com/b", "https://other.example/c"]
    pending = [0, 1]
    active = {1: lane("https://third.example/a")}
    index = _take_next(pending, urls, active, serial_knowledge())
    assert index == 0


def test_a_link_waiting_for_off_peak_is_not_dispatched():
    urls = [
        "https://exhentai.org/g/1/aaaaaaaaaa/#?page=3",
        "https://other.example/c",
    ]
    pending = [0, 1]
    until = time.time() + 600
    deferred = {urls[0]: until}
    index = _take_next(pending, urls, {}, serial_knowledge(), None, deferred)
    assert index == 1
    assert pending == [0]

    # once the window closed, the same line is fair game again
    deferred[urls[0]] = time.time() - 1
    pending = [0, 1]
    index = _take_next(pending, urls, {}, serial_knowledge(), None, deferred)
    assert index == 0


class FakeWorker:
    """Stand-in for the real worker: one verdict, one row, no engines."""

    def __init__(self, *args, **kwargs) -> None:
        pass

    def download(self, url, *, dest, flat, dest_tpl, ignore_records, lane_log,
                 result, archive, slot, **kwargs):
        Path(lane_log).write_text(f"[test] {url}\r\n", encoding="utf-8")
        if "bad" in url:
            Path(result).write_text("FAILED", encoding="utf-8")
            return "FAILED"
        Path(result).write_text("OK|gallery-dl", encoding="utf-8")
        Path(archive).write_text(
            f"2026-01-01 00:00:00\turl:{url}\tclip.mp4\t200000\r\n",
            encoding="utf-8",
        )
        return "OK|gallery-dl"


def test_a_pass_records_success_and_failure(tmp_path, monkeypatch):
    paths = Paths(tmp_path)
    paths.ensure()
    settings = Settings.load(
        paths, dest_default=tmp_path / "dest", max_downloads=1,
        no_capture=True, progress_every_seconds=0,
    )
    records.write_lines(paths.queue, [
        "https://example.com/good",
        "https://example.com/bad",
    ])
    monkeypatch.setattr(orchestrator, "Worker", FakeWorker)

    runtime = Runtime(paths, settings)
    messages: list[str] = []
    stats = run_pass(runtime, Knowledge({}, SiteRule(host="*"), MirrorTable()),
                     orchestrator.Engines(), out=messages.append)

    assert stats is not None
    assert stats.ok == {"gallery-dl": 1}
    assert stats.failed == 1
    assert records.read_lines(paths.queue) == []
    assert records.read_lines(paths.fail) == ["https://example.com/bad"]
    rows = records.read_lines(paths.archive)
    assert len(rows) == 1
    assert "clip.mp4" in rows[0]
    text = "\n".join(messages)
    assert "1/2: lane 1: OK|gallery-dl  https://example.com/good  -> clip.mp4" in text
    assert "2/2: lane 1: FAILED  https://example.com/bad" in text


def test_staged_links_land_in_queue_txt(tmp_path, monkeypatch):
    paths = Paths(tmp_path)
    paths.ensure()
    settings = Settings.load(
        paths, dest_default=tmp_path / "dest", max_downloads=1,
        no_capture=True, progress_every_seconds=0,
    )
    records.write_lines(paths.queue, ["https://example.com/a"])
    records.write_lines(paths.staged_queue, ["https://example.com/c"])
    seen: list[list[str]] = []

    class WatchingWorker(FakeWorker):
        def download(self, url, **kwargs):
            seen.append(records.read_lines(paths.queue))
            return super().download(url, **kwargs)

    monkeypatch.setattr(orchestrator, "Worker", WatchingWorker)
    runtime = Runtime(paths, settings)
    stats = run_pass(
        runtime, Knowledge({}, SiteRule(host="*"), MirrorTable()),
        orchestrator.Engines(), out=lambda message: None,
    )

    assert stats is not None
    assert seen == [
        ["https://example.com/a", "https://example.com/c"],
        ["https://example.com/c"],
    ]
    assert not paths.staged_queue.exists()


class FakeBoard:
    def __init__(self) -> None:
        self.started = 0
        self.stopped = 0
        self.urls: list[tuple[int, str]] = []
        self.done: list[tuple[int, str]] = []
        self.refreshes = 0
        self.paused: tuple[bool, int] = (False, 0)
        self.pending = False

    def start(self) -> None:
        self.started += 1

    def stop(self) -> None:
        self.stopped += 1

    def ensure(self, slots, active=()) -> None:
        pass

    def set_pending(self, pending) -> None:
        self.pending = pending

    def set_paused(self, paused, finishing=0) -> None:
        self.paused = (paused, finishing)

    def set_url(self, slot, index, total, url, folder="") -> None:
        self.urls.append((slot, url))

    def set_progress(self, slot, index, total, name, pct, speed, folder="") -> None:
        pass

    def set_done(self, slot, index, total, verdict, files, folder="", target="") -> None:
        self.done.append((slot, verdict))

    def idle(self, slot) -> None:
        pass

    def refresh(self) -> None:
        self.refreshes += 1


def test_a_locked_archive_keeps_the_rows_pending(tmp_path):
    """An editor holding downloads.tsv open must not end the run."""
    paths = Paths(tmp_path)
    paths.ensure()
    settings = Settings.load(paths, dest_default=tmp_path / "dest")
    runtime = Runtime(paths, settings)
    knowledge = Knowledge({}, SiteRule(host="*"), MirrorTable())
    records.write_lines(
        paths.fold_pending,
        ["2026-12-08 11:01:27\texample.com/post/1\tone.jpg\t1\tartist"],
    )
    paths.archive.write_text("", encoding="utf-8")

    handle = paths.archive.open("r")
    try:
        assert orchestrator.flush_archive(runtime, knowledge) is None
    finally:
        handle.close()

    assert records.read_lines(paths.fold_pending) == [
        "2026-12-08 11:01:27\texample.com/post/1\tone.jpg\t1\tartist"
    ]


def test_a_success_without_files_stays_queueable(tmp_path):
    """No archive row means nothing was recorded, so the link is not "known"."""
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / "dest")
    runtime = Runtime(paths, settings)
    knowledge = Knowledge({}, SiteRule(host="*"), MirrorTable())
    queued = {"example.com/empty"}

    _settle(queued, runtime, knowledge, "https://example.com/empty", "OK|gallery-dl", [])

    assert queued == set()
    assert runtime.seen == set()


def test_settle_keeps_a_duplicate_queue_line_marked_queued(tmp_path):
    """A second copy of the same URL still waiting is not a new queued link.

    Removing its keys on the first completion made the next catch-up read
    re-adopt the remaining queue line and loop the same URL until both copies
    happened to finish together.
    """
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / "dest")
    runtime = Runtime(paths, settings)
    knowledge = Knowledge({}, SiteRule(host="*"), MirrorTable())
    queued = {"example.com/post/1"}
    line = "https://example.com/post/1"

    _settle(
        queued, runtime, knowledge, line, "OK|gallery-dl", [],
        remaining=[line],
    )
    assert queued == {"example.com/post/1"}

    _settle(
        queued, runtime, knowledge, line, "OK|gallery-dl", [],
        remaining=[],
    )
    assert queued == set()


def test_a_locked_archive_keeps_its_rows(tmp_path, monkeypatch):
    """An editor holding downloads.tsv must not end the pass or lose rows.

    The merge replaces the archive atomically, and a handle without delete
    sharing (Notepad, opened from the files menu) makes that fail. The rows
    stay parked in fold-pending.tsv until the next merge can write.
    """
    from dredge import archive as archive_mod

    paths = Paths(tmp_path)
    paths.ensure()
    archive_mod.append_pending(
        paths.fold_pending,
        ["2026-11-07 17:00:00\thttps://example.com/a\ta.png\t1"],
    )
    knowledge = Knowledge({}, SiteRule(host="*"), MirrorTable())
    runtime = Runtime(paths, Settings.load(paths, dest_default=tmp_path / "dest"))
    said: list[str] = []

    real_replace = Path.replace

    def blocked(self, target):
        if Path(target) == paths.archive:
            raise PermissionError(13, "The process cannot access the file")
        return real_replace(self, target)

    monkeypatch.setattr(Path, "replace", blocked)

    assert _fold(paths, runtime, knowledge, said.append, lambda: "12:00:00") is None
    assert paths.fold_pending.read_text(encoding="utf-8").count("\n") == 1
    assert any("could not be written" in line for line in said)

    monkeypatch.setattr(Path, "replace", real_replace)
    assert _fold(paths, runtime, knowledge, said.append, lambda: "12:00:01") == 1
    assert "example.com/a" in paths.archive.read_text(encoding="utf-8")
    assert paths.fold_pending.read_text(encoding="utf-8").strip() == ""


class FakeFailedWorker:
    """A worker whose link is unsupported and fails."""

    def __init__(self, *args, **kwargs) -> None:
        pass

    def download(self, url, *, result, **kwargs):
        Path(result).write_text("FAILED", encoding="utf-8")
        return "FAILED"


def test_lane_files_deduplicates_a_repeated_manifest_path(tmp_path):
    manifest = tmp_path / "lane.files"
    clip = r"E:\Downloads\000MMD\clip.webm"
    manifest.write_text(f"{clip}\n{clip}\n", encoding="utf-8")

    assert orchestrator._lane_files(manifest) == [Path(clip)]


def test_a_failed_link_is_logged_without_an_extra_queue_removal_warning(
    tmp_path, monkeypatch
):
    paths = Paths(tmp_path)
    paths.ensure()
    settings = Settings.load(
        paths, dest_default=tmp_path / "dest", max_downloads=1,
        no_capture=True, progress_every_seconds=0,
    )
    records.write_lines(paths.queue, ["https://www.iwara.tv/post/abc"])
    monkeypatch.setattr(orchestrator, "Worker", FakeFailedWorker)
    monkeypatch.setattr(orchestrator.paint, "enabled", lambda: True)

    messages: list[str] = []
    stats = run_pass(
        Runtime(paths, settings),
        Knowledge({}, SiteRule(host="*"), MirrorTable()),
        orchestrator.Engines(),
        out=messages.append,
    )

    assert stats is not None
    assert any(
        "FAILED" in line and "https://www.iwara.tv/post/abc" in line
        for line in messages
    )
    assert not any("Removed from queue:" in line for line in messages)
    text = stats.log.read_text(encoding="utf-8")
    assert "FAILED  https://www.iwara.tv/post/abc" in text
    assert "Removed from queue:" not in text


def test_engine_error_uses_the_last_error_line_from_the_lane_log(tmp_path):
    lane = tmp_path / "lane1.log"
    lane.write_text(
        "[12:00:00] [megadl] https://mega.nz/file/abc#key\n"
        "ERROR: Download failed for 'https://mega.nz/file/abc#key': "
        "Local file already exists: E:\\Downloads\\Kiido\\clip.mp4\n"
        "[12:00:01] [megadl] exit 1\n"
        "[12:00:01] verdict: FAILED\n",
        encoding="utf-8",
    )

    assert orchestrator._engine_error(lane) == (
        "ERROR: Download failed for 'https://mega.nz/file/abc#key': "
        "Local file already exists: E:\\Downloads\\Kiido\\clip.mp4"
    )
    plain = tmp_path / "lane2.log"
    plain.write_text("[12:00:00] [yt-dlp] https://x\nverdict: FAILED\n", encoding="utf-8")
    assert orchestrator._engine_error(plain) == ""


class FakeEngineErrorWorker:
    def __init__(self, *args, **kwargs) -> None:
        pass

    def download(self, url, *, lane_log, result, **kwargs):
        Path(lane_log).write_text(
            f"[12:00:00] [megadl] {url}\n"
            f"ERROR: Download failed for '{url}': "
            "Local file already exists: E:\\Downloads\\Kiido\\clip.mp4\n"
            "[12:00:01] verdict: FAILED\n",
            encoding="utf-8",
        )
        Path(result).write_text("FAILED", encoding="utf-8")
        return "FAILED"


def test_a_failed_run_log_line_includes_the_engine_error(tmp_path, monkeypatch):
    paths = Paths(tmp_path)
    paths.ensure()
    settings = Settings.load(
        paths, dest_default=tmp_path / "dest", max_downloads=1,
        no_capture=True, progress_every_seconds=0,
    )
    url = "https://mega.nz/file/abc#key"
    records.write_lines(paths.queue, [url])
    monkeypatch.setattr(orchestrator, "Worker", FakeEngineErrorWorker)
    monkeypatch.setattr(orchestrator.paint, "enabled", lambda: True)

    messages: list[str] = []
    stats = run_pass(
        Runtime(paths, settings),
        Knowledge({}, SiteRule(host="*"), MirrorTable()),
        orchestrator.Engines(),
        out=messages.append,
    )

    assert stats is not None and stats.failed == 1
    text = stats.log.read_text(encoding="utf-8")
    assert (
        f"FAILED  {url}  -> ERROR: Download failed for '{url}': "
        "Local file already exists: E:\\Downloads\\Kiido\\clip.mp4"
    ) in text
    assert any("Local file already exists" in line for line in messages)


class FakePreviewWorker:
    """A worker whose gallery-dl run found only previews and no import warning."""

    def __init__(self, *args, **kwargs) -> None:
        pass

    def download(self, url, *, dest, flat, dest_tpl, ignore_records, lane_log,
                 result, archive, slot, **kwargs):
        Path(lane_log).write_text(f"[test] {url}\r\n", encoding="utf-8")
        Path(result).write_text("OFFLINE", encoding="utf-8")
        return "OFFLINE"


def test_a_preview_only_post_is_filed_offline(tmp_path, monkeypatch):
    """Preview-only with no import warning: the originals are gone, not parked."""
    paths = Paths(tmp_path)
    paths.ensure()
    settings = Settings.load(
        paths, dest_default=tmp_path / "dest", max_downloads=1,
        no_capture=True, progress_every_seconds=0,
    )
    records.write_lines(paths.queue, ["https://example.com/preview"])
    monkeypatch.setattr(orchestrator, "Worker", FakePreviewWorker)

    runtime = Runtime(paths, settings)
    stats = run_pass(
        runtime, Knowledge({}, SiteRule(host="*"), MirrorTable()),
        orchestrator.Engines(), out=lambda line: None,
    )

    assert stats is not None
    assert stats.offline == 1
    assert stats.parked == 0
    assert stats.failed == 0
    assert records.read_lines(paths.offline) == ["https://example.com/preview"]
    assert records.read_lines(paths.skip) == []
    assert records.read_lines(paths.fail) == []
    assert records.read_lines(paths.queue) == []
    assert "example.com/preview" in runtime.failed


class FakePrivateWorker:
    """A worker whose yt-dlp run found a private video."""

    def __init__(self, *args, **kwargs) -> None:
        pass

    def download(self, url, *, dest, flat, dest_tpl, ignore_records, lane_log,
                 result, archive, slot, **kwargs):
        Path(lane_log).write_text(f"[test] {url}\r\n", encoding="utf-8")
        Path(result).write_text("PRIVATE|yt-dlp", encoding="utf-8")
        return "PRIVATE|yt-dlp"


def test_a_private_video_is_parked_in_skip_txt(tmp_path, monkeypatch):
    """A private video cannot be fixed by retrying: later.txt, not fail.txt."""
    paths = Paths(tmp_path)
    paths.ensure()
    settings = Settings.load(
        paths, dest_default=tmp_path / "dest", max_downloads=1,
        no_capture=True, progress_every_seconds=0,
    )
    records.write_lines(paths.queue, ["https://www.iwara.tv/video/abc"])
    monkeypatch.setattr(orchestrator, "Worker", FakePrivateWorker)

    runtime = Runtime(paths, settings)
    stats = run_pass(
        runtime, Knowledge({}, SiteRule(host="*"), MirrorTable()),
        orchestrator.Engines(), out=lambda line: None,
    )

    assert stats is not None
    assert stats.parked == 1
    assert stats.failed == 0
    assert records.read_lines(paths.skip) == ["https://www.iwara.tv/video/abc"]
    assert records.read_lines(paths.fail) == []


class FakePendingWorker:
    """A worker whose gallery-dl run found the post not imported yet."""

    def __init__(self, *args, **kwargs) -> None:
        pass

    def download(self, url, *, dest, flat, dest_tpl, ignore_records, lane_log,
                 result, archive, slot, **kwargs):
        Path(lane_log).write_text(f"[test] {url}\r\n", encoding="utf-8")
        Path(result).write_text("PENDING|gallery-dl", encoding="utf-8")
        return "PENDING|gallery-dl"


def test_a_pending_post_is_parked_in_skip_txt(tmp_path, monkeypatch):
    """A post the mirror has not imported yet is not a failure to retry."""
    paths = Paths(tmp_path)
    paths.ensure()
    settings = Settings.load(
        paths, dest_default=tmp_path / "dest", max_downloads=1,
        no_capture=True, progress_every_seconds=0,
    )
    records.write_lines(paths.queue, ["https://example.com/pending"])
    monkeypatch.setattr(orchestrator, "Worker", FakePendingWorker)

    runtime = Runtime(paths, settings)
    stats = run_pass(
        runtime, Knowledge({}, SiteRule(host="*"), MirrorTable()),
        orchestrator.Engines(), out=lambda line: None,
    )

    assert stats is not None
    assert stats.parked == 1
    assert stats.failed == 0
    assert records.read_lines(paths.skip) == ["https://example.com/pending"]
    assert records.read_lines(paths.fail) == []


class FakeInvalidWorker:
    """A worker whose MEGA link is incomplete (no #key)."""

    def __init__(self, *args, **kwargs) -> None:
        pass

    def download(self, url, *, dest, flat, dest_tpl, ignore_records, lane_log,
                 result, archive, slot, **kwargs):
        Path(lane_log).write_text(f"[test] {url}\r\n", encoding="utf-8")
        Path(result).write_text("INVALID|megadl", encoding="utf-8")
        return "INVALID|megadl"


def test_an_invalid_link_goes_to_fail_txt(tmp_path, monkeypatch):
    """An incomplete link is retryable once the full link is found."""
    paths = Paths(tmp_path)
    paths.ensure()
    settings = Settings.load(
        paths, dest_default=tmp_path / "dest", max_downloads=1,
        no_capture=True, progress_every_seconds=0,
    )
    records.write_lines(paths.queue, ["https://mega.nz/folder/P90Hya7a"])
    monkeypatch.setattr(orchestrator, "Worker", FakeInvalidWorker)

    stats = run_pass(
        Runtime(paths, settings), Knowledge({}, SiteRule(host="*"), MirrorTable()),
        orchestrator.Engines(), out=lambda line: None,
    )

    assert stats is not None
    assert stats.failed == 1
    assert stats.offline == 0
    assert stats.parked == 0
    assert records.read_lines(paths.fail) == ["https://mega.nz/folder/P90Hya7a"]
    assert records.read_lines(paths.offline) == []
    assert records.read_lines(paths.skip) == []


class FakePartialWorker:
    """A worker that saved some files and left the rest pending/locked."""

    verdict = "PENDING|gallery-dl"

    def __init__(self, *args, **kwargs) -> None:
        pass

    def download(self, url, *, dest, flat, dest_tpl, ignore_records, lane_log,
                 result, archive, slot, **kwargs):
        Path(lane_log).write_text(f"[test] {url}\r\n", encoding="utf-8")
        Path(archive).write_text(
            "2026-01-01 00:00:00\texample.com/p\t123_thumb.png\t10\n",
            encoding="utf-8",
        )
        Path(result).write_text(self.verdict, encoding="utf-8")
        return self.verdict


def test_a_partial_post_records_its_files_and_is_parked_in_skip_txt(
    tmp_path, monkeypatch
):
    """A recorded post with more files owed is parked in later.txt, not fail.txt."""
    paths = Paths(tmp_path)
    paths.ensure()
    settings = Settings.load(
        paths, dest_default=tmp_path / "dest", max_downloads=1,
        no_capture=True, progress_every_seconds=0,
    )
    records.write_lines(paths.queue, ["https://example.com/p"])
    monkeypatch.setattr(orchestrator, "Worker", FakePartialWorker)

    runtime = Runtime(paths, settings)
    stats = run_pass(
        runtime, Knowledge({}, SiteRule(host="*"), MirrorTable()),
        orchestrator.Engines(), out=lambda line: None,
    )

    assert stats is not None
    assert stats.parked == 1
    assert stats.failed == 0
    assert records.read_lines(paths.skip) == ["https://example.com/p"]
    assert records.read_lines(paths.fail) == []
    assert "123_thumb.png" in paths.archive.read_text(encoding="utf-8")
    assert "example.com/p" in runtime.seen


def test_a_partial_verdict_is_parked_in_skip_txt_not_fail_txt(tmp_path, monkeypatch):
    paths = Paths(tmp_path)
    paths.ensure()
    settings = Settings.load(
        paths, dest_default=tmp_path / "dest", max_downloads=1,
        no_capture=True, progress_every_seconds=0,
    )
    records.write_lines(paths.queue, ["https://example.com/p"])
    monkeypatch.setattr(orchestrator, "Worker", FakePartialWorker)
    monkeypatch.setattr(FakePartialWorker, "verdict", "PARTIAL|gallery-dl")

    stats = run_pass(
        Runtime(paths, settings), Knowledge({}, SiteRule(host="*"), MirrorTable()),
        orchestrator.Engines(), out=lambda line: None,
    )

    assert stats is not None
    assert records.read_lines(paths.skip) == ["https://example.com/p"]
    assert records.read_lines(paths.fail) == []
    monkeypatch.setattr(FakePartialWorker, "verdict", "PENDING|gallery-dl")


def test_a_completed_retry_clears_its_skip_txt_marker(tmp_path):
    paths = Paths(tmp_path)
    paths.ensure()
    settings = Settings.load(paths, dest_default=tmp_path / "dest")
    knowledge = Knowledge({}, SiteRule(host="*"), MirrorTable())
    runtime = Runtime(paths, settings)
    url = "https://example.com/p"
    records.write_lines(paths.skip, [url])
    runtime.skip_always.update(knowledge.keys(url))

    _settle(
        set(), runtime, knowledge, url, "OK|gallery-dl",
        ["2026-01-01 00:00:00\texample.com/p\tnew.jpg\t10"],
    )

    assert records.read_lines(paths.skip) == []
    assert "example.com/p" not in runtime.skip_always


def test_catch_up_allows_a_recorded_post_that_is_parked_for_retry(tmp_path):
    paths = Paths(tmp_path)
    paths.ensure()
    settings = Settings.load(paths, dest_default=tmp_path / "dest", dry_run=False)
    knowledge = Knowledge({}, SiteRule(host="*"), MirrorTable())
    url = "https://example.com/p"
    keys = set(knowledge.keys(url))
    paths.staged_queue.write_text(url + "\n", encoding="utf-8")

    added = _catch_up_queue(
        paths, knowledge, [], [], [], set(), settings,
        seen=keys, skip_always=keys,
    )

    assert added == [url]


def test_a_recorded_skip_txt_post_is_retried_as_a_partial(tmp_path):
    paths = Paths(tmp_path)
    paths.ensure()
    settings = Settings.load(paths, dest_default=tmp_path / "dest")
    knowledge = Knowledge({}, SiteRule(host="*"), MirrorTable())
    runtime = Runtime(paths, settings)
    url = "https://example.com/p"
    keys = set(knowledge.keys(url))
    runtime.seen.update(keys)
    runtime.skip_always.update(keys)

    assert orchestrator._partial_retry(runtime, knowledge, url) is True


def test_a_terminal_gets_one_line_per_lane(tmp_path, monkeypatch):
    paths = Paths(tmp_path)
    paths.ensure()
    settings = Settings.load(
        paths, dest_default=tmp_path / "dest", max_downloads=2,
        no_capture=True, progress_every_seconds=0,
    )
    records.write_lines(paths.queue, ["https://example.com/good"])
    monkeypatch.setattr(orchestrator, "Worker", FakeWorker)
    board = FakeBoard()
    monkeypatch.setattr(orchestrator, "_make_board", lambda out: board)

    runtime = Runtime(paths, settings)
    stats = run_pass(
        runtime, Knowledge({}, SiteRule(host="*"), MirrorTable()),
        orchestrator.Engines(), out=orchestrator.say,
    )

    assert stats is not None
    assert board.started == 1
    assert board.stopped == 1
    # the URL line is re-rendered while the lane has no file name yet, so the
    # folder link can appear as soon as the worker publishes it
    assert board.urls[0] == (1, "https://example.com/good")
    assert {slot for slot, _url in board.urls} == {1}
    assert board.done == [(1, "OK|gallery-dl")]
    assert board.refreshes >= 1


def test_catch_up_queue_adds_a_line_written_during_a_pass(tmp_path):
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / "dest", dry_run=False)
    records.write_lines(paths.queue, [
        "https://example.com/a",
        "https://example.com/b",
    ])
    knowledge = Knowledge({}, SiteRule(host="*"), MirrorTable())
    ordered = ["https://example.com/a"]
    pending = [0]
    remaining = ["https://example.com/a"]
    queued = {"example.com/a"}

    added = _catch_up_queue(
        paths, knowledge, ordered, pending, remaining, queued, settings
    )

    assert added == ["https://example.com/b"]
    assert ordered == ["https://example.com/a", "https://example.com/b"]
    assert pending == [0, 1]
    assert remaining == ["https://example.com/a", "https://example.com/b"]
    assert "example.com/b" in queued
    assert _catch_up_queue(
        paths, knowledge, ordered, pending, remaining, queued, settings
    ) == []


def test_save_queue_drops_the_raw_line_of_a_plan_line_with_a_failed_destination(
    tmp_path,
):
    """A plain URL retried with fail.txt's destination must not stay queued.

    The plan upgrades ``URL`` to ``URL<TAB>author``; the raw line is still on
    disk while the pass runs. Treating it as an external edit rewrote it to
    queue.txt after every completion, so the link ran forever.
    """
    paths = Paths(tmp_path)
    paths.ensure()
    records.write_lines(paths.queue, ["https://example.com/a"])
    orchestrator._save_queue(
        paths, [], ["https://example.com/a\tAuthor"]
    )
    assert records.read_lines(paths.queue) == []

    records.write_lines(paths.queue, [
        "https://example.com/a",
        "https://example.com/added-during-pass",
    ])
    orchestrator._save_queue(
        paths, [], ["https://example.com/a\tAuthor"]
    )
    assert records.read_lines(paths.queue) == [
        "https://example.com/added-during-pass"
    ]


def test_catch_up_queue_skips_an_unchanged_file(tmp_path):
    """The 0.5 s loop must not re-read queue.txt just to find nothing new."""
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / "dest", dry_run=False)
    records.write_lines(paths.queue, ["https://example.com/a"])
    knowledge = Knowledge({}, SiteRule(host="*"), MirrorTable())
    ordered: list[str] = []
    pending: list[int] = []
    remaining: list[str] = []
    queued: set[str] = set()
    queue_sig: list[tuple[int, int] | None] = [None]

    first = _catch_up_queue(
        paths, knowledge, ordered, pending, remaining, queued, settings,
        queue_sig=queue_sig,
    )
    second = _catch_up_queue(
        paths, knowledge, ordered, pending, remaining, queued, settings,
        queue_sig=queue_sig,
    )

    assert first == ["https://example.com/a"]
    assert second == []


def test_catch_up_queue_keeps_user_queued_lines_already_downloaded(tmp_path):
    """A URL the user puts in queue.txt is deliberate, even if downloads.tsv has it."""
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / "dest", dry_run=False)
    records.write_lines(paths.queue, [
        "https://example.com/old",
        "https://example.com/new",
    ])
    knowledge = Knowledge({}, SiteRule(host="*"), MirrorTable())
    ordered: list[str] = []
    pending: list[int] = []
    remaining: list[str] = []
    queued: set[str] = set()

    added = _catch_up_queue(
        paths, knowledge, ordered, pending, remaining, queued, settings,
        {"example.com/old"},
    )

    assert added == ["https://example.com/old", "https://example.com/new"]
    assert ordered == ["https://example.com/old", "https://example.com/new"]


def test_catch_up_queue_still_skips_recorded_staged_expansions(tmp_path):
    """Auto-expanded listings do not re-queue bodies the archive records."""
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / "dest", dry_run=False)
    records.write_lines(paths.staged_queue, [
        "https://example.com/old",
        "https://example.com/new",
    ])
    knowledge = Knowledge({}, SiteRule(host="*"), MirrorTable())
    ordered: list[str] = []
    pending: list[int] = []
    remaining: list[str] = []
    queued: set[str] = set()

    added = _catch_up_queue(
        paths, knowledge, ordered, pending, remaining, queued, settings,
        {"example.com/old"},
    )

    assert added == ["https://example.com/new"]
    assert ordered == ["https://example.com/new"]


def test_catch_up_queue_drains_staged_urls(tmp_path):
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / "dest", dry_run=False)
    records.write_lines(paths.queue, ["https://example.com/a"])
    records.write_lines(paths.staged_queue, [
        "https://example.com/c",
        "https://example.com/d",
    ])
    knowledge = Knowledge({}, SiteRule(host="*"), MirrorTable())
    ordered = ["https://example.com/a"]
    pending = [0]
    remaining = ["https://example.com/a"]
    queued = {"example.com/a"}

    added = _catch_up_queue(
        paths, knowledge, ordered, pending, remaining, queued, settings
    )

    assert added == ["https://example.com/c", "https://example.com/d"]
    assert ordered == [
        "https://example.com/a",
        "https://example.com/c",
        "https://example.com/d",
    ]
    assert remaining == ordered
    assert "example.com/c" in queued and "example.com/d" in queued
    assert not paths.staged_queue.exists()
    # the expanded links stay visible in queue.txt while they run
    assert records.read_lines(paths.queue) == [
        "https://example.com/a",
        "https://example.com/c",
        "https://example.com/d",
    ]


def test_files_summary_states_a_count_for_several_files():
    rows = [
        "2026-01-01 00:00:00\turl:1\ta.mp4;b.mp4\t1;2",
        "2026-01-01 00:00:00\turl:2\tc.mp4\t3",
        "2026-01-01 00:00:00\turl:3\ta.mp4\t1",
    ]
    assert _files_summary(rows) == "  -> 3 files"
    assert _files_summary([rows[1]]) == "  -> c.mp4"
    assert _files_summary([]) == ""


def test_a_finished_line_links_the_file_and_the_folder(tmp_path, monkeypatch):
    from dredge import paint as paint_module

    monkeypatch.setattr(paint_module, "enabled", lambda: True)
    paths = Paths(tmp_path)
    paths.ensure()
    settings = Settings.load(
        paths, dest_default=tmp_path / "dest", max_downloads=1,
        no_capture=True, progress_every_seconds=0,
    )
    records.write_lines(paths.queue, ["https://example.com/good"])

    class LinkedWorker(FakeWorker):
        """Publishes the lane folder and the file the worker wrote."""

        def download(self, url, **kwargs):
            slot = kwargs["slot"]
            dest = tmp_path / "dest" / "creator"
            dest.mkdir(parents=True, exist_ok=True)
            clip = dest / "clip.mp4"
            clip.write_bytes(b"x" * 10)
            Path(paths.lane_dest(slot)).write_text(str(dest), encoding="utf-8")
            Path(paths.lane_files(slot)).write_text(str(clip), encoding="utf-8")
            return super().download(url, **kwargs)

    monkeypatch.setattr(orchestrator, "Worker", LinkedWorker)
    runtime = Runtime(paths, settings)
    messages: list[str] = []
    run_pass(
        runtime, Knowledge({}, SiteRule(host="*"), MirrorTable()),
        orchestrator.Engines(), out=messages.append,
    )

    text = "\n".join(messages)
    creator = paint_module.file_uri(tmp_path / "dest" / "creator")
    clip = paint_module.file_uri(tmp_path / "dest" / "creator" / "clip.mp4")
    assert paint_module.link("lane 1", creator) in text
    assert paint_module.link("  -> clip.mp4", clip) in text


def test_a_running_lane_links_the_folder_the_file_goes_to(tmp_path):
    from dredge import paint as paint_module

    paths = Paths(tmp_path)
    paths.ensure()
    root = tmp_path / "dest"
    creator = root / "creator"
    paths.lane_dest(1).write_text(str(root), encoding="utf-8")
    paths.lane_target(1).write_text(str(creator / "clip.mp4"), encoding="utf-8")

    assert orchestrator._lane_folder_uri(paths, 1) == paint_module.file_uri(creator)


def test_the_last_published_target_wins(tmp_path):
    from dredge import paint as paint_module

    paths = Paths(tmp_path)
    paths.ensure()
    first = tmp_path / "dest" / "creator" / "a.jpg"
    last = tmp_path / "dest" / "creator" / "b.jpg"
    paths.lane_target(1).write_text(
        "\n".join(str(p) for p in (first, last)) + "\n", encoding="utf-8"
    )

    assert orchestrator._lane_folder_uri(paths, 1) == paint_module.file_uri(last.parent)


def test_without_a_target_the_lane_links_its_destination(tmp_path):
    from dredge import paint as paint_module

    paths = Paths(tmp_path)
    paths.ensure()
    root = tmp_path / "dest"
    paths.lane_dest(1).write_text(str(root), encoding="utf-8")

    assert orchestrator._lane_folder_uri(paths, 1) == paint_module.file_uri(root)


def test_a_queued_name_goes_into_that_subfolder(tmp_path, monkeypatch):
    paths = Paths(tmp_path)
    paths.ensure()
    settings = Settings.load(
        paths, dest_default=tmp_path / "dest", max_downloads=1,
        no_capture=True, progress_every_seconds=0,
    )
    records.write_lines(paths.queue, ["https://example.com/good\tSome Author"])
    seen: list[tuple[str, Path, str, Path]] = []

    class RecordingWorker(FakeWorker):
        def download(self, url, **kwargs):
            seen.append((
                url, Path(kwargs["dest"]), kwargs["dest_tpl"],
                Path(kwargs["base_dest"]),
            ))
            return super().download(url, **kwargs)

    monkeypatch.setattr(orchestrator, "Worker", RecordingWorker)
    runtime = Runtime(paths, settings)
    run_pass(
        runtime, Knowledge({}, SiteRule(host="*"), MirrorTable()),
        orchestrator.Engines(), out=lambda message: None,
    )

    author = tmp_path / "dest" / "Some Author"
    assert seen == [
        ("https://example.com/good", author, str(author / settings.tpl_flat),
         tmp_path / "dest")
    ]


def test_a_queued_path_is_used_exactly(tmp_path, monkeypatch):
    paths = Paths(tmp_path)
    paths.ensure()
    settings = Settings.load(
        paths, dest_default=tmp_path / "dest", max_downloads=1,
        no_capture=True, progress_every_seconds=0,
    )
    elsewhere = tmp_path / "elsewhere"
    records.write_lines(paths.queue, [f"https://example.com/good\t{elsewhere}"])
    seen: list[tuple[Path, str]] = []

    class RecordingWorker(FakeWorker):
        def download(self, url, **kwargs):
            seen.append((Path(kwargs["dest"]), kwargs["dest_tpl"]))
            return super().download(url, **kwargs)

    monkeypatch.setattr(orchestrator, "Worker", RecordingWorker)
    runtime = Runtime(paths, settings)
    run_pass(
        runtime, Knowledge({}, SiteRule(host="*"), MirrorTable()),
        orchestrator.Engines(), out=lambda message: None,
    )

    assert seen == [(elsewhere, str(elsewhere / settings.tpl_flat))]


def test_a_failed_line_keeps_its_destination(tmp_path, monkeypatch):
    paths = Paths(tmp_path)
    paths.ensure()
    settings = Settings.load(
        paths, dest_default=tmp_path / "dest", max_downloads=1,
        no_capture=True, progress_every_seconds=0,
    )
    line = "https://example.com/bad\tSome Author"
    records.write_lines(paths.queue, [line])
    monkeypatch.setattr(orchestrator, "Worker", FakeWorker)

    runtime = Runtime(paths, settings)
    run_pass(
        runtime, Knowledge({}, SiteRule(host="*"), MirrorTable()),
        orchestrator.Engines(), out=lambda message: None,
    )

    assert records.read_lines(paths.fail) == [line]


def test_a_relative_destination_lands_where_the_absolute_one_would(
    tmp_path, monkeypatch,
):
    paths = Paths(tmp_path)
    paths.ensure()
    settings = Settings.load(
        paths, dest_default=tmp_path / "dest", max_downloads=1,
        no_capture=True, progress_every_seconds=0,
    )
    root = tmp_path / "dest"
    records.write_lines(paths.queue, [
        "https://example.com/good\tbluethebone\\38549292"
    ])
    seen: list[Path] = []

    class RecordingWorker(FakeWorker):
        def download(self, url, **kwargs):
            seen.append(Path(kwargs["dest"]))
            return super().download(url, **kwargs)

    monkeypatch.setattr(orchestrator, "Worker", RecordingWorker)
    run_pass(
        Runtime(paths, settings), Knowledge({}, SiteRule(host="*"), MirrorTable()),
        orchestrator.Engines(), out=lambda message: None,
    )

    assert seen == [root / "bluethebone" / "38549292"]


def test_returning_from_the_menu_says_the_run_is_still_paused(tmp_path, monkeypatch, capsys):
    """The menu clears the screen, so coming back to a paused queue must say so.

    One wording covers the pause key, the settle and this reprint, so the state
    is never a blank prompt after the menu closes.
    """
    from dredge import cli
    from dredge.engines import Engines
    from dredge.tui import PAUSED_MESSAGE

    paths = Paths(tmp_path)
    paths.ensure()
    settings = Settings.load(paths, dest_default=tmp_path / "dest")
    runtime = Runtime(paths, settings)
    knowledge = Knowledge({}, SiteRule(host="*"), MirrorTable())
    paths.paused.touch()

    monkeypatch.setattr(cli, "_start_capture", lambda runtime: None)
    monkeypatch.setattr(cli, "show_dredge_menu", lambda *args, **kwargs: None)

    class Stop(Exception):
        pass

    def menu_round_trip(seconds, on_menu=None, on_pause=None):
        # open and close the menu while paused, then let the loop resume
        on_menu()
        paths.paused.unlink(missing_ok=True)

    def resume(*args, **kwargs):
        raise Stop

    monkeypatch.setattr(cli.menu, "wait", menu_round_trip)
    monkeypatch.setattr(cli, "run_pass", resume)

    with pytest.raises(Stop):
        cli.run_loop(runtime, knowledge, Engines())

    printed = capsys.readouterr().out
    # once when the paused loop starts, once when the menu hands the screen back
    assert printed.count(PAUSED_MESSAGE) == 2


def test_sleeping_for_space_happens_once_and_clears_the_switch(tmp_path, monkeypatch):
    """The sleep is opt-in per run and fires at most once.

    After the machine wakes it must not be suspended again while the drives are
    still full, so the switch turns itself off before the wait starts.
    """
    from types import SimpleNamespace

    from dredge import cli
    from dredge.engines import Engines

    paths = Paths(tmp_path)
    paths.ensure()
    settings = Settings.load(paths, dest_default=tmp_path / "dest")
    runtime = Runtime(paths, settings)
    runtime.when_done = "sleep"
    knowledge = Knowledge({}, SiteRule(host="*"), MirrorTable())
    records.write_lines(paths.queue, ["https://example.com/a"])

    class Stop(Exception):
        pass

    calls = {"passes": 0, "sleeps": 0}

    def fake_pass(runtime, knowledge, engines):
        calls["passes"] += 1
        if calls["passes"] > 1:
            raise Stop          # second pass: the wait is over, end the loop
        return SimpleNamespace(stopped_for_space=True)

    def fake_sleep():
        calls["sleeps"] += 1
        return True

    monkeypatch.setattr(cli, "_start_capture", lambda runtime: None)
    monkeypatch.setattr(cli, "run_pass", fake_pass)
    monkeypatch.setattr(cli.power, "sleep_now", fake_sleep)
    # A drive with room, so the wait ends at once instead of polling for 60 s.
    monkeypatch.setattr(cli, "_space_available", lambda settings: True)

    def no_wait(*args, **kwargs):
        raise Stop          # the wait must not poll: a drive has room

    monkeypatch.setattr(cli.menu, "wait", no_wait)

    with pytest.raises(Stop):
        cli.run_loop(runtime, knowledge, Engines())

    assert calls["sleeps"] == 1
    assert runtime.when_done == "off"


def test_when_done_sleep_fires_once_on_an_empty_queue(tmp_path, monkeypatch):
    """The queue emptying is the other "done" moment the sleep has to cover."""
    from dredge import cli
    from dredge.engines import Engines

    paths = Paths(tmp_path)
    paths.ensure()
    settings = Settings.load(paths, dest_default=tmp_path / "dest")
    runtime = Runtime(paths, settings)
    runtime.when_done = "sleep"
    knowledge = Knowledge({}, SiteRule(host="*"), MirrorTable())

    class Stop(Exception):
        pass

    calls = {"sleeps": 0}

    def fake_sleep():
        calls["sleeps"] += 1
        return True

    def stop_wait(*args, **kwargs):
        raise Stop

    monkeypatch.setattr(cli, "_start_capture", lambda runtime: None)
    monkeypatch.setattr(cli, "run_pass", lambda *args, **kwargs: None)
    monkeypatch.setattr(cli.power, "sleep_now", fake_sleep)
    # After the sleep the queue is still empty, so the loop auto-pauses and
    # waits on the pause tick; stop there instead of hanging the test.
    monkeypatch.setattr(cli.menu, "wait", stop_wait)

    with pytest.raises(Stop):
        cli.run_loop(runtime, knowledge, Engines())

    assert calls["sleeps"] == 1
    assert runtime.when_done == "off"
    assert paths.paused.exists()


def test_an_empty_queue_pauses_dredge_without_polling_the_queue(tmp_path, monkeypatch):
    from dredge import cli
    from dredge.engines import Engines

    paths = Paths(tmp_path)
    paths.ensure()
    settings = Settings.load(paths, dest_default=tmp_path / "dest")
    runtime = Runtime(paths, settings)
    knowledge = Knowledge({}, SiteRule(host="*"), MirrorTable())

    class Stop(Exception):
        pass

    monkeypatch.setattr(cli, "_start_capture", lambda runtime: None)
    monkeypatch.setattr(cli, "run_pass", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        cli.state, "wait_for_change",
        lambda *args, **kwargs: pytest.fail("an empty queue must pause, not poll"),
    )
    def stop_wait(*args, **kwargs):
        raise Stop

    monkeypatch.setattr(cli.menu, "wait", stop_wait)

    with pytest.raises(Stop):
        cli.run_loop(runtime, knowledge, Engines())

    assert paths.paused.exists()


def test_run_loop_reloads_the_config_before_each_pass(tmp_path, monkeypatch):
    from dredge import cli
    from dredge.engines import Engines

    paths = Paths(tmp_path)
    paths.ensure()
    settings = Settings.load(paths, dest_default=tmp_path / "dest")
    runtime = Runtime(paths, settings)
    knowledge = Knowledge({}, SiteRule(host="*"), MirrorTable())
    paths.config.mkdir(parents=True, exist_ok=True)
    paths.settings.write_text("max_per_site = 4\n", encoding="utf-8")

    class Stop(Exception):
        pass

    seen: list[int] = []

    def fake_pass(rt, *args, **kwargs):
        seen.append(rt.settings.max_per_site)
        raise Stop

    monkeypatch.setattr(cli, "_start_capture", lambda runtime: None)
    monkeypatch.setattr(cli, "run_pass", fake_pass)

    with pytest.raises(Stop):
        cli.run_loop(runtime, knowledge, Engines())

    assert seen == [4]


def test_run_loop_reloads_sites_and_mirrors_before_each_pass(tmp_path, monkeypatch):
    from dredge import cli
    from dredge.engines import Engines

    paths = Paths(tmp_path)
    paths.ensure()
    paths.config.mkdir(parents=True, exist_ok=True)
    paths.sites.write_text("old.example keep=all\n", encoding="utf-8")
    paths.mirrors.write_text("old.example mirror.example\n", encoding="utf-8")
    runtime = Runtime(paths, Settings.load(paths, dest_default=tmp_path / "dest"))
    knowledge = Knowledge.load(paths.config)
    paths.sites.write_text(
        "* keepfrag=^keep\nnew.example serial=2 also=alias.example\n",
        encoding="utf-8",
    )
    paths.mirrors.write_text("new.example sibling.example\n", encoding="utf-8")

    class Stop(Exception):
        pass

    seen: list[tuple[bool, str, int, bool]] = []

    def fake_pass(rt, passed, *args, **kwargs):
        rule = passed.rule("https://new.example/post/1")
        seen.append((
            passed is knowledge,
            rule.host if rule else "",
            rule.lanes if rule else -1,
            passed.dl_url("https://new.example/post/1")
            == "https://sibling.example/post/1",
        ))
        raise Stop

    monkeypatch.setattr(cli, "_start_capture", lambda runtime: None)
    monkeypatch.setattr(cli, "run_pass", fake_pass)

    with pytest.raises(Stop):
        cli.run_loop(runtime, knowledge, Engines())

    assert seen == [(True, "new.example", 2, True)]
    assert knowledge.rule("https://old.example/x") is None


def test_cli_overrides_are_reapplied_on_config_reload(tmp_path, monkeypatch):
    from dredge import cli

    args = cli.build_parser().parse_args(
        ["--dry-run", "--max-downloads", "6", "--no-capture", "--no-prompt"]
    )
    overrides = cli._cli_overrides(args)
    assert overrides == {
        "dry_run": True,
        "max_downloads": 6,
        "no_capture": True,
        "no_prompt": True,
    }
    assert cli._cli_overrides(cli.build_parser().parse_args([])) == {}


def test_when_done_close_stops_the_run_and_asks_the_panel_to_shut_down(
    tmp_path, monkeypatch,
):
    from dredge import cli
    from dredge.engines import Engines

    paths = Paths(tmp_path)
    paths.ensure()
    settings = Settings.load(paths, dest_default=tmp_path / "dest")
    runtime = Runtime(paths, settings)
    runtime.when_done = "close"
    knowledge = Knowledge({}, SiteRule(host="*"), MirrorTable())

    monkeypatch.setattr(cli, "_start_capture", lambda runtime: None)
    monkeypatch.setattr(cli, "run_pass", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        cli.state, "wait_for_change",
        lambda *args, **kwargs: pytest.fail("close must end the run, not wait"),
    )

    assert cli.run_loop(runtime, knowledge, Engines()) == 0
    # The panel polls this file and shuts itself down when it sees it.
    assert paths.panel_stop.exists()


def test_a_pause_mid_pass_stops_new_lanes(tmp_path, monkeypatch):
    paths = Paths(tmp_path)
    paths.ensure()
    settings = Settings.load(
        paths, dest_default=tmp_path / "dest", max_downloads=1,
        no_capture=True, progress_every_seconds=0,
    )
    records.write_lines(paths.queue, [
        "https://example.com/one",
        "https://example.com/two",
    ])

    class PausingWorker(FakeWorker):
        def download(self, url, **kwargs):
            paths.paused.touch()
            return super().download(url, **kwargs)

    monkeypatch.setattr(orchestrator, "Worker", PausingWorker)
    stats = run_pass(
        Runtime(paths, settings), Knowledge({}, SiteRule(host="*"), MirrorTable()),
        orchestrator.Engines(), out=lambda message: None,
    )

    assert stats is not None
    assert stats.ok_total == 1
    assert records.read_lines(paths.queue) == ["https://example.com/two"]


def test_a_429_retry_skips_the_files_the_first_attempt_saved(tmp_path, monkeypatch):
    """The retry after a rate-limit must not enumerate copies of saved files.

    A 429 run records the files it already wrote, then defers. Re-dispatching the
    same link with skip=enumerate would write a numbered copy of every one of
    them, so the retry has to skip what the record says is on disk.
    """
    paths = Paths(tmp_path)
    paths.ensure()
    settings = Settings.load(
        paths, dest_default=tmp_path / "dest", max_downloads=1,
        no_capture=True, progress_every_seconds=0,
    )
    records.write_lines(paths.queue, ["https://example.com/post/1"])
    calls: list[bool] = []

    class DeferringWorker(FakeWorker):
        def download(self, url, **kwargs):
            calls.append(kwargs.get("retry_partial", False))
            if len(calls) == 1:
                until = f"{time.time() + 0.2:.0f}|example.com"
                Path(kwargs["result"]).write_text(
                    f"DEFER|{until}", encoding="utf-8"
                )
                Path(kwargs["archive"]).write_text(
                    "2026-01-01 00:00:00\texample.com/post/1\ta.png\t1\r\n",
                    encoding="utf-8",
                )
                return f"DEFER|{until}"
            return super().download(url, **kwargs)

    monkeypatch.setattr(orchestrator, "Worker", DeferringWorker)
    stats = run_pass(
        Runtime(paths, settings), Knowledge({}, SiteRule(host="*"), MirrorTable()),
        orchestrator.Engines(), out=lambda message: None,
    )

    assert stats is not None
    assert len(calls) == 2
    assert calls == [False, True]
    # A restart must still see the post as unfinished.
    assert records.read_lines(paths.fail) == ["https://example.com/post/1"]


def test_a_host_window_expiry_is_announced_once(tmp_path, monkeypatch):
    """A DEFER with a host sets both the line and host windows; say it once."""
    paths = Paths(tmp_path)
    paths.ensure()
    settings = Settings.load(
        paths, dest_default=tmp_path / "dest", max_downloads=1,
        no_capture=True, progress_every_seconds=0,
    )
    records.write_lines(paths.queue, ["https://example.com/post/1"])
    calls: list[str] = []

    class DeferringWorker(FakeWorker):
        def download(self, url, **kwargs):
            calls.append(url)
            if len(calls) == 1:
                until = f"{time.time() + 0.2:.0f}|example.com"
                Path(kwargs["result"]).write_text(
                    f"DEFER|{until}", encoding="utf-8"
                )
                return f"DEFER|{until}"
            return super().download(url, **kwargs)

    monkeypatch.setattr(orchestrator, "Worker", DeferringWorker)
    messages: list[str] = []
    stats = run_pass(
        Runtime(paths, settings), Knowledge({}, SiteRule(host="*"), MirrorTable()),
        orchestrator.Engines(), out=messages.append,
    )

    assert stats is not None
    assert len(calls) == 2
    expiry = [
        message for message in messages
        if "wait window over" in message
        or "waiting links are free to download again" in message
    ]
    assert len(expiry) == 1
    assert "example.com" in expiry[0]


def test_a_link_that_keeps_deferring_ends_in_fail_txt(tmp_path, monkeypatch):
    """A host that answers every window with another one must not loop for ever.

    datanodes.to redirects to a page the engines cannot read: every five-minute
    window ended in the same deferral, and the pass announced both windows again
    each time. After DEFER_LIMIT waits the link goes to fail.txt.
    """
    paths = Paths(tmp_path)
    paths.ensure()
    settings = Settings.load(
        paths, dest_default=tmp_path / "dest", max_downloads=1,
        no_capture=True, progress_every_seconds=0,
    )
    records.write_lines(paths.queue, ["https://example.com/post/1"])
    calls: list[str] = []

    class AlwaysDeferring(FakeWorker):
        def download(self, url, **kwargs):
            calls.append(url)
            until = f"{time.time():.0f}|example.com"
            Path(kwargs["result"]).write_text(f"DEFER|{until}", encoding="utf-8")
            return f"DEFER|{until}"

    monkeypatch.setattr(orchestrator, "Worker", AlwaysDeferring)
    stats = run_pass(
        Runtime(paths, settings), Knowledge({}, SiteRule(host="*"), MirrorTable()),
        orchestrator.Engines(), out=lambda message: None,
    )

    assert stats is not None
    assert len(calls) == orchestrator.DEFER_LIMIT + 1
    assert records.read_lines(paths.fail) == ["https://example.com/post/1"]
    assert records.read_lines(paths.queue) == []


def test_a_completion_after_the_pause_writes_nothing(tmp_path, monkeypatch):
    """Once paused, the record files belong to the user.

    A lane that was already running can still finish; its verdict must not
    rewrite queue.txt or append to fail.txt, or an edit made while paused would
    be lost. The link stays in queue.txt and is judged again on resume.
    """
    paths = Paths(tmp_path)
    paths.ensure()
    settings = Settings.load(
        paths, dest_default=tmp_path / "dest", max_downloads=2,
        no_capture=True, progress_every_seconds=0,
    )
    records.write_lines(paths.queue, [
        "https://example.com/slow",
        "https://example.com/bad",
    ])

    class SlowPausingWorker(FakeWorker):
        def download(self, url, **kwargs):
            if "slow" in url:
                time.sleep(0.2)       # let the pass dispatch the other lane
                paths.paused.touch()
                time.sleep(0.1)
            else:
                time.sleep(1.2)      # finishes after the pass has frozen the files
            return super().download(url, **kwargs)

    monkeypatch.setattr(orchestrator, "Worker", SlowPausingWorker)
    stats = run_pass(
        Runtime(paths, settings), Knowledge({}, SiteRule(host="*"), MirrorTable()),
        orchestrator.Engines(), out=lambda message: None,
    )

    assert stats is not None
    assert stats.failed == 1
    assert records.read_lines(paths.fail) == []
    assert "https://example.com/bad" in records.read_lines(paths.queue)


def test_a_paused_pass_does_not_dispatch_after_the_pause_is_lifted(
    tmp_path, monkeypatch
):
    """Resuming before the active lanes finish must not start new lanes.

    The pause freezes the record files; the pass must end when the running
    lanes finish, not dispatch another link into a frozen pass.
    """
    started: list[str] = []

    class PauseWorker(FakeWorker):
        def download(self, url, **kwargs):
            started.append(url)
            if "slow" in url:
                paths.paused.touch()
                time.sleep(0.9)      # the pass sees it at its 0.5 s tick
                paths.paused.unlink(missing_ok=True)
                time.sleep(0.3)
            return super().download(url, **kwargs)

    paths = Paths(tmp_path)
    paths.ensure()
    settings = Settings.load(
        paths, dest_default=tmp_path / "dest", max_downloads=1,
        no_capture=True, progress_every_seconds=0,
    )
    records.write_lines(paths.queue, [
        "https://example.com/slow",
        "https://example.com/pending",
    ])
    monkeypatch.setattr(orchestrator, "Worker", PauseWorker)
    monkeypatch.setattr(orchestrator, "_make_board", lambda out: None)
    messages: list[str] = []

    run_pass(
        Runtime(paths, settings),
        Knowledge({}, SiteRule(host="*"), MirrorTable()),
        orchestrator.Engines(), out=messages.append,
    )

    assert started == ["https://example.com/slow"]
    assert "https://example.com/pending" in records.read_lines(paths.queue)
    assert any("downloads resumed" in message for message in messages)


def test_completion_line_colours_the_timestamp_and_url(tmp_path, monkeypatch):
    paths = Paths(tmp_path)
    paths.ensure()
    settings = Settings.load(
        paths, dest_default=tmp_path / "dest", max_downloads=1,
        no_capture=True, progress_every_seconds=0,
    )
    records.write_lines(paths.queue, [
        "https://example.com/good",
        "https://example.com/bad",
    ])
    monkeypatch.setattr(orchestrator, "Worker", FakeWorker)
    monkeypatch.setattr(orchestrator.paint, "enabled", lambda: True)

    messages: list[str] = []
    run_pass(
        Runtime(paths, settings), Knowledge({}, SiteRule(host="*"), MirrorTable()),
        orchestrator.Engines(), out=messages.append,
    )

    text = "\n".join(messages)
    assert "\x1b[94m[" in text
    assert "\x1b[92mhttps://example.com/good\x1b[0m" in text
    assert "\x1b[91mhttps://example.com/bad\x1b[0m" in text


def test_a_link_requeued_from_offline_downloads_instead_of_vanishing(
    tmp_path, monkeypatch
):
    """The panel moves a line offline.txt -> queue.txt from another process.

    ``runtime.failed`` was built when the engine started and still held the key,
    so the pass counted the requeued link as known-failed and wrote it out of
    ``queue.txt``: gone from offline.txt (the panel took it) and from the queue
    (the plan dropped it), with nothing downloaded and no record left.
    """
    seen: list[str] = []

    class RecordingWorker:
        def __init__(self, *args, **kwargs) -> None:
            pass

        def download(self, url, *, result, **kwargs):
            seen.append(url)
            Path(result).write_text("OK|gallery-dl", encoding="utf-8")
            return "OK|gallery-dl"

    paths = Paths(tmp_path)
    paths.ensure()
    settings = Settings.load(
        paths, dest_default=tmp_path / "dest", max_downloads=1,
        no_capture=True, progress_every_seconds=0,
    )
    knowledge = Knowledge({}, SiteRule(host="*"), MirrorTable())
    runtime = Runtime(paths, settings)
    line = "https://exhentai.org/s/18b993072f/4310578-413"
    records.write_lines(paths.offline, [line])
    state.update_failed_set(runtime, knowledge)     # the engine's startup sets
    assert knowledge.keys(line)[0] in runtime.failed

    # The panel's Offline tab: retry the line, without a pause.
    assert actions.retry_line(paths, paths.offline, line) is True
    monkeypatch.setattr(orchestrator, "Worker", RecordingWorker)
    monkeypatch.setattr(orchestrator, "_make_board", lambda out: None)

    stats = run_pass(runtime, knowledge, orchestrator.Engines(), out=lambda m: None)

    assert seen == [line]
    assert stats is not None and stats.ok_total == 1
    assert paths.queue.read_text(encoding="utf-8").strip() == ""
    assert not paths.offline.exists() or not paths.offline.read_text(
        encoding="utf-8"
    ).strip()


def test_a_line_added_while_the_plan_is_built_is_not_erased(tmp_path, monkeypatch):
    """The plan rewrite must keep a line queued after the pass took its snapshot.

    build_plan reads queue.txt, then the archive merge can take a while; a retry
    from the panel in that window used to be written out of the file before the
    catch-up could adopt it.
    """
    seen: list[str] = []
    appended = False

    class RecordingWorker:
        def __init__(self, *args, **kwargs) -> None:
            pass

        def download(self, url, *, result, **kwargs):
            seen.append(url)
            Path(result).write_text("OK|gallery-dl", encoding="utf-8")
            return "OK|gallery-dl"

    paths = Paths(tmp_path)
    paths.ensure()
    settings = Settings.load(
        paths, dest_default=tmp_path / "dest", max_downloads=1,
        no_capture=True, progress_every_seconds=0,
    )
    records.write_lines(paths.queue, ["https://example.com/first", "not a url"])

    def fold(paths_arg, runtime_arg, knowledge_arg, out_arg, stamp_arg):
        nonlocal appended
        if not appended:
            appended = True
            # what the panel does between the plan's read and this rewrite
            records.append_lines(paths_arg.queue, ["https://example.com/second"])

    monkeypatch.setattr(orchestrator, "_fold", fold)
    monkeypatch.setattr(orchestrator, "Worker", RecordingWorker)
    monkeypatch.setattr(orchestrator, "_make_board", lambda out: None)

    run_pass(
        Runtime(paths, settings),
        Knowledge({}, SiteRule(host="*"), MirrorTable()),
        orchestrator.Engines(), out=lambda message: None,
    )

    assert seen == ["https://example.com/first", "https://example.com/second"]
    assert paths.queue.read_text(encoding="utf-8").strip() == ""


class FakeParkedPartialWorker:
    """A locked post: some visible files saved, URL returned as PENDING."""

    def __init__(self, *args, **kwargs) -> None:
        pass

    def download(self, url, *, dest, flat, dest_tpl, ignore_records, lane_log,
                 result, archive, slot, **kwargs):
        Path(lane_log).write_text(f"[test] {url}\r\n", encoding="utf-8")
        Path(archive).write_text(
            "2026-12-15 00:00:00\texample.com/post/123\tthumb.png\t10\n",
            encoding="utf-8",
        )
        Path(result).write_text("PENDING|gallery-dl", encoding="utf-8")
        return "PENDING|gallery-dl"


def test_a_locked_partial_post_goes_to_skip_txt_with_its_row(tmp_path, monkeypatch):
    paths = Paths(tmp_path)
    paths.ensure()
    settings = Settings.load(
        paths, dest_default=tmp_path / "dest", max_downloads=1,
        no_capture=True, progress_every_seconds=0,
    )
    url = "https://example.com/post/123"
    records.write_lines(paths.queue, [url])
    monkeypatch.setattr(orchestrator, "Worker", FakeParkedPartialWorker)

    runtime = Runtime(paths, settings)
    stats = run_pass(
        runtime, Knowledge({}, SiteRule(host="*"), MirrorTable()),
        orchestrator.Engines(), out=lambda line: None,
    )

    assert stats is not None
    assert stats.parked == 1
    assert stats.failed == 0
    assert records.read_lines(paths.skip) == [url]
    assert records.read_lines(paths.fail) == []
    assert "thumb.png" in paths.archive.read_text(encoding="utf-8")
    assert "example.com/post/123" in runtime.seen


def test_settling_a_success_clears_its_skip_txt_marker(tmp_path):
    paths = Paths(tmp_path)
    paths.ensure()
    knowledge = Knowledge({}, SiteRule(host="*"), MirrorTable())
    runtime = Runtime(paths, Settings.load(paths))
    url = "https://example.com/post/1"
    records.write_lines(paths.skip, [url])
    runtime.skip_always.update(knowledge.keys(url))

    _settle(set(), runtime, knowledge, url, "OK|gallery-dl", ["row"])

    assert records.read_lines(paths.skip) == []
    assert "example.com/post/1" not in runtime.skip_always


def test_catch_up_queue_accepts_a_recorded_post_parked_for_retry(tmp_path):
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / "dest", dry_run=False)
    knowledge = Knowledge({}, SiteRule(host="*"), MirrorTable())
    url = "https://example.com/post/1"
    keys = set(knowledge.keys(url))
    records.write_lines(paths.staged_queue, [url])
    ordered: list[str] = []
    pending: list[int] = []
    remaining: list[str] = []
    queued: set[str] = set()

    added = _catch_up_queue(
        paths, knowledge, ordered, pending, remaining, queued, settings,
        seen=keys, queue_sig=[None], skip_always=keys,
    )

    assert added == [url]

