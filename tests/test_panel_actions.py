"""The panel actions: the file changes behind each control."""

import os
from pathlib import Path

import pytest

from dredge.config import Paths
from dredge.panel import actions, model


def root(tmp_path: Path) -> Paths:
    paths = Paths(tmp_path)
    paths.ensure()
    return paths


def test_add_links_writes_only_http_lines_to_the_inbox(tmp_path):
    paths = root(tmp_path)

    added = actions.add_links(
        paths,
        "https://example.com/a\n"
        "  https://example.com/b  \n"
        "not a url\n"
        "https://example.com/a\n",   # duplicate in the same paste
    )

    assert added == 2
    assert paths.clipboard.read_text(encoding="utf-8").splitlines()[:2] == [
        "https://example.com/a",
        "https://example.com/b",
    ]


def test_add_links_keeps_a_tab_destination(tmp_path):
    paths = root(tmp_path)

    added = actions.add_links(paths, "https://example.com/a\tE:\\OTR\\porn\n")

    assert added == 1
    assert "\tE:\\OTR\\porn" in paths.clipboard.read_text(encoding="utf-8")


def test_pause_creates_and_removes_the_flag(tmp_path):
    paths = root(tmp_path)

    actions.set_paused(paths, True)
    assert paths.paused.exists()

    actions.set_paused(paths, False)
    assert not paths.paused.exists()
    # resuming twice is harmless
    actions.set_paused(paths, False)


def test_retry_failed_moves_the_lines_and_empties_the_file(tmp_path):
    paths = root(tmp_path)
    paths.fail.write_text(
        "https://example.com/f1\nhttps://example.com/f2\n", encoding="utf-8"
    )

    moved = actions.retry_failed(paths)

    assert moved == 2
    assert paths.fail.read_text(encoding="utf-8").strip() == ""
    assert paths.queue.read_text(encoding="utf-8").splitlines()[:2] == [
        "https://example.com/f1",
        "https://example.com/f2",
    ]


def test_retry_failed_works_while_a_pass_is_running(tmp_path):
    """Appending is adopted by the pass, exactly like the console menu's retry."""
    paths = root(tmp_path)
    paths.fail.write_text("https://example.com/f1\n", encoding="utf-8")
    paths.lock.write_bytes(b"0" + str(os.getpid()).encode("ascii"))

    assert model.running(paths) is True
    assert actions.retry_failed(paths) == 1
    assert paths.fail.read_text(encoding="utf-8").strip() == ""
    assert paths.queue.read_text(encoding="utf-8").strip() == "https://example.com/f1"


def test_retry_failed_is_allowed_while_paused(tmp_path):
    paths = root(tmp_path)
    paths.fail.write_text("https://example.com/f1\n", encoding="utf-8")
    paths.lock.write_bytes(b"0" + str(os.getpid()).encode("ascii"))
    actions.set_paused(paths, True)

    assert model.running(paths) is True
    assert actions.retry_failed(paths) == 1
    assert paths.queue.read_text(encoding="utf-8").strip() == "https://example.com/f1"


def test_retry_skipped_moves_the_lines(tmp_path):
    paths = root(tmp_path)
    paths.skip.write_text("https://example.com/s1\n", encoding="utf-8")

    assert actions.retry_skipped(paths) == 1
    assert paths.skip.read_text(encoding="utf-8").strip() == ""
    assert paths.queue.read_text(encoding="utf-8").strip() == "https://example.com/s1"


def test_retry_skipped_keeps_a_recorded_partial_in_skip_txt(tmp_path):
    paths = root(tmp_path)
    paths.archive.write_text(
        "2026-01-01 00:00:00\texample.com/s1\tone.jpg\t10\n",
        encoding="utf-8",
    )
    paths.skip.write_text(
        "https://example.com/s1\nhttps://example.com/s2\n", encoding="utf-8"
    )

    assert actions.retry_skipped(paths) == 2

    assert paths.queue.read_text(encoding="utf-8").splitlines() == [
        "https://example.com/s1",
        "https://example.com/s2",
    ]
    assert paths.skip.read_text(encoding="utf-8").splitlines() == [
        "https://example.com/s1",
    ]


def test_retry_with_nothing_to_move_changes_nothing(tmp_path):
    paths = root(tmp_path)

    assert actions.retry_failed(paths) == 0
    assert actions.retry_skipped(paths) == 0
    assert not paths.queue.exists() or paths.queue.read_text(encoding="utf-8") == ""


def test_skip_all_failed_moves_every_line_without_duplicates(tmp_path):
    paths = root(tmp_path)
    paths.fail.write_text(
        "https://example.com/f1\nhttps://example.com/f2\n", encoding="utf-8"
    )
    paths.skip.write_text("https://example.com/f1\n", encoding="utf-8")

    assert actions.skip_all_failed(paths) == 2
    assert paths.fail.read_text(encoding="utf-8").strip() == ""
    assert paths.skip.read_text(encoding="utf-8").splitlines() == [
        "https://example.com/f1", "https://example.com/f2",
    ]


def test_skip_all_failed_works_while_a_pass_runs(tmp_path):
    paths = root(tmp_path)
    paths.fail.write_text("https://example.com/f1\n", encoding="utf-8")
    paths.lock.write_bytes(b"0" + str(os.getpid()).encode("ascii"))

    assert actions.skip_all_failed(paths) == 1
    assert paths.fail.read_text(encoding="utf-8").strip() == ""
    assert paths.skip.read_text(encoding="utf-8").strip() == "https://example.com/f1"


def test_delete_all_failed_clears_the_file(tmp_path):
    paths = root(tmp_path)
    paths.fail.write_text(
        "https://example.com/f1\nhttps://example.com/f2\n", encoding="utf-8"
    )

    assert actions.delete_all_failed(paths) == 2
    assert paths.fail.read_text(encoding="utf-8").strip() == ""
    assert actions.delete_all_failed(paths) == 0


def test_delete_all_failed_works_while_a_pass_runs(tmp_path):
    paths = root(tmp_path)
    paths.fail.write_text("https://example.com/f1\n", encoding="utf-8")
    paths.lock.write_bytes(b"0" + str(os.getpid()).encode("ascii"))

    assert actions.delete_all_failed(paths) == 1
    assert paths.fail.read_text(encoding="utf-8").strip() == ""


def test_delete_all_skipped_clears_the_file(tmp_path):
    paths = root(tmp_path)
    paths.skip.write_text(
        "https://example.com/s1\nhttps://example.com/s2\n", encoding="utf-8"
    )

    assert actions.delete_all_skipped(paths) == 2
    assert paths.skip.read_text(encoding="utf-8").strip() == ""
    assert actions.delete_all_skipped(paths) == 0


def test_delete_all_skipped_works_while_a_pass_runs(tmp_path):
    paths = root(tmp_path)
    paths.skip.write_text("https://example.com/s1\n", encoding="utf-8")
    paths.lock.write_bytes(b"0" + str(os.getpid()).encode("ascii"))

    assert actions.delete_all_skipped(paths) == 1
    assert paths.skip.read_text(encoding="utf-8").strip() == ""


def test_queue_clipboard_moves_one_line_into_the_queue(tmp_path):
    paths = root(tmp_path)
    paths.clipboard.write_text(
        "https://example.com/a\nhttps://example.com/b\n", encoding="utf-8"
    )

    assert actions.queue_clipboard(paths, "https://example.com/a") == "queued"
    assert actions.queue_clipboard(paths, "https://example.com/gone") == "missing"
    assert paths.clipboard.read_text(encoding="utf-8").splitlines() == ["https://example.com/b"]
    assert paths.queue.read_text(encoding="utf-8").strip() == "https://example.com/a"


def test_queue_clipboard_refuses_a_line_already_in_the_queue(tmp_path):
    paths = root(tmp_path)
    paths.clipboard.write_text("https://example.com/a\n", encoding="utf-8")
    paths.queue.write_text("https://example.com/a\n", encoding="utf-8")

    assert actions.queue_clipboard(paths, "https://example.com/a") == "already queued"
    assert paths.clipboard.read_text(encoding="utf-8").splitlines() == [
        "https://example.com/a"
    ]
    assert paths.queue.read_text(encoding="utf-8").splitlines() == [
        "https://example.com/a"
    ]


def test_queue_clipboard_drops_the_referrer(tmp_path):
    paths = root(tmp_path)
    line = (
        "https://example.com/a\tauthor\\post\thttps://example.com/post/1"
    )
    paths.clipboard.write_text(line + "\n", encoding="utf-8")

    assert actions.queue_clipboard(paths, line) == "queued"
    assert paths.queue.read_text(encoding="utf-8").splitlines() == [
        "https://example.com/a\tauthor\\post"
    ]
    assert paths.clipboard.read_text(encoding="utf-8").strip() == ""


def test_queue_all_clipboard_collapses_lines_that_differ_only_by_referrer(tmp_path):
    paths = root(tmp_path)
    paths.clipboard.write_text(
        "https://example.com/a\tauthor\thttps://example.com/post/1\n"
        "https://example.com/a\tauthor\thttps://example.com/post/2\n"
        "https://example.com/b\tauthor\thttps://example.com/post/1\n",
        encoding="utf-8",
    )

    assert actions.queue_all_clipboard(paths) == (2, 1)
    assert paths.queue.read_text(encoding="utf-8").splitlines() == [
        "https://example.com/a\tauthor",
        "https://example.com/b\tauthor",
    ]
    assert paths.clipboard.read_text(encoding="utf-8").strip() == ""


def test_delete_clipboard_drops_it_without_queueing(tmp_path):
    paths = root(tmp_path)
    paths.clipboard.write_text("https://example.com/a\n", encoding="utf-8")

    assert actions.delete_clipboard(paths, "https://example.com/a") is True
    assert actions.delete_clipboard(paths, "https://example.com/a") is False
    assert paths.clipboard.read_text(encoding="utf-8").strip() == ""
    assert not paths.queue.exists() or paths.queue.read_text(encoding="utf-8").strip() == ""


def test_probe_mega_offline_moves_dead_links(tmp_path, monkeypatch):
    paths = root(tmp_path)
    paths.fail.write_text(
        "https://mega.nz/file/dead#a\n"
        "https://mega.nz/file/live#b\n"
        "https://example.com/x\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        actions, "_mega_probe",
        lambda tool, url, timeout: "offline" if "dead" in url else "alive",
    )

    checked, moved = actions.probe_mega_offline(paths, "megatools")

    assert (checked, moved) == (2, 1)
    assert paths.offline.read_text(encoding="utf-8").strip() == "https://mega.nz/file/dead#a"
    assert paths.fail.read_text(encoding="utf-8").splitlines() == [
        "https://mega.nz/file/live#b",
        "https://example.com/x",
    ]


def test_retry_one_moves_only_that_line(tmp_path):
    paths = root(tmp_path)
    paths.fail.write_text(
        "https://example.com/f1\nhttps://example.com/f2\n", encoding="utf-8"
    )

    assert actions.retry_one(paths, "https://example.com/f2") is True
    assert paths.fail.read_text(encoding="utf-8").splitlines() == ["https://example.com/f1"]
    assert paths.queue.read_text(encoding="utf-8").strip() == "https://example.com/f2"
    assert actions.retry_one(paths, "https://example.com/f2") is False


def test_skip_one_takes_it_out_of_the_queue_or_the_failed_list(tmp_path):
    paths = root(tmp_path)
    paths.queue.write_text("https://example.com/q1\nhttps://example.com/q2\n", encoding="utf-8")
    paths.fail.write_text("https://example.com/f1\n", encoding="utf-8")

    assert actions.skip_one(paths, "https://example.com/q1") is True
    assert actions.skip_one(paths, "https://example.com/f1") is True
    assert actions.skip_one(paths, "https://example.com/nope") is False
    assert paths.queue.read_text(encoding="utf-8").splitlines() == ["https://example.com/q2"]
    assert paths.fail.read_text(encoding="utf-8").strip() == ""
    assert paths.skip.read_text(encoding="utf-8").splitlines() == [
        "https://example.com/q1", "https://example.com/f1",
    ]


def test_retry_line_moves_one_from_skip_or_offline(tmp_path):
    paths = root(tmp_path)
    paths.skip.write_text("https://example.com/s1\n", encoding="utf-8")
    paths.offline.write_text("https://example.com/o1\n", encoding="utf-8")

    assert actions.retry_line(paths, paths.skip, "https://example.com/s1") is True
    assert actions.retry_line(paths, paths.offline, "https://example.com/o1") is True
    assert actions.retry_line(paths, paths.offline, "https://example.com/missing") is False

    assert paths.skip.read_text(encoding="utf-8").strip() == ""
    assert paths.offline.read_text(encoding="utf-8").strip() == ""
    assert paths.queue.read_text(encoding="utf-8").splitlines() == [
        "https://example.com/s1", "https://example.com/o1",
    ]


def test_delete_line_drops_it_without_recording_it(tmp_path):
    paths = root(tmp_path)
    paths.queue.write_text(
        "https://example.com/q1\nhttps://example.com/q2\n", encoding="utf-8"
    )

    assert actions.delete_line(paths, paths.queue, "https://example.com/q1") is True
    assert actions.delete_line(paths, paths.queue, "https://example.com/gone") is False
    assert paths.queue.read_text(encoding="utf-8").splitlines() == ["https://example.com/q2"]
    assert not paths.skip.exists() or paths.skip.read_text(encoding="utf-8") == ""


def test_retry_one_works_while_a_pass_runs_but_removals_wait(tmp_path):
    """Appending is adopted; taking a queued link out needs a pause."""
    paths = root(tmp_path)
    paths.lock.write_bytes(b"0" + str(os.getpid()).encode("ascii"))
    paths.queue.write_text("https://example.com/q1\n", encoding="utf-8")
    paths.fail.write_text("https://example.com/f1\n", encoding="utf-8")

    assert actions.retry_one(paths, "https://example.com/f1") is True
    assert paths.queue.read_text(encoding="utf-8").splitlines() == [
        "https://example.com/q1", "https://example.com/f1",
    ]
    with pytest.raises(actions.PanelError):
        actions.skip_one(paths, "https://example.com/q1")


def test_record_rows_can_be_deleted_and_skipped_while_a_pass_runs(tmp_path):
    paths = root(tmp_path)
    paths.lock.write_bytes(b"0" + str(os.getpid()).encode("ascii"))
    paths.fail.write_text(
        "https://example.com/f1\nhttps://example.com/f2\n", encoding="utf-8"
    )

    assert actions.delete_line(paths, paths.fail, "https://example.com/f1") is True
    assert actions.skip_one(paths, "https://example.com/f2") is True

    assert paths.fail.read_text(encoding="utf-8").strip() == ""
    assert paths.skip.read_text(encoding="utf-8").strip() == "https://example.com/f2"


def test_start_engine_spawns_the_launcher_and_returns_its_pid(tmp_path, monkeypatch):
    paths = root(tmp_path)
    (paths.root / "start-dredge.cmd").write_text("@echo off\n", encoding="utf-8")
    spawned: list[list[str]] = []

    def fake_popen(argv, **kwargs):
        spawned.append(list(argv))
        return object()

    checks = {"n": 0}

    def fake_running(paths_arg):
        checks["n"] += 1
        return checks["n"] > 1          # not running on the first check, then yes

    monkeypatch.setattr(actions.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(actions.model, "running", fake_running)
    monkeypatch.setattr(actions.model, "lock_pid", lambda paths_arg: "4321")
    monkeypatch.setattr(actions.time, "sleep", lambda seconds: None)

    assert actions.start_engine(paths) == 4321
    assert spawned and spawned[0][1:] == ["/c", str(paths.root / "start-dredge.cmd")]


def test_start_engine_refuses_a_second_instance(tmp_path, monkeypatch):
    paths = root(tmp_path)
    monkeypatch.setattr(actions.model, "running", lambda paths_arg: True)

    with pytest.raises(actions.PanelError):
        actions.start_engine(paths)


def test_stop_engine_pauses_waits_and_kills(tmp_path, monkeypatch):
    paths = root(tmp_path)
    paths.lock.write_bytes(b"0" + str(os.getpid()).encode("ascii"))
    killed: list[str] = []
    monkeypatch.setattr(actions, "_extractors_running", lambda: 0)
    monkeypatch.setattr(actions, "_lane_writing", lambda paths_arg: False)
    monkeypatch.setattr(actions, "_terminate", lambda pid: killed.append(pid))

    assert actions.stop_engine(paths) == "stopped"
    assert killed == [str(os.getpid())]
    # the pause was only the stopping mechanism, so it is gone afterwards
    assert not paths.paused.exists()


def test_stop_engine_keeps_a_pause_the_user_set(tmp_path, monkeypatch):
    paths = root(tmp_path)
    paths.lock.write_bytes(b"0" + str(os.getpid()).encode("ascii"))
    actions.set_paused(paths, True)
    monkeypatch.setattr(actions, "_extractors_running", lambda: 0)
    monkeypatch.setattr(actions, "_lane_writing", lambda paths_arg: False)
    monkeypatch.setattr(actions, "_terminate", lambda pid: None)

    assert actions.stop_engine(paths) == "stopped"
    assert paths.paused.exists()


def test_stop_engine_reports_a_timeout_but_still_stops(tmp_path, monkeypatch):
    paths = root(tmp_path)
    paths.lock.write_bytes(b"0" + str(os.getpid()).encode("ascii"))
    killed: list[str] = []
    monkeypatch.setattr(actions, "_extractors_running", lambda: 1)
    monkeypatch.setattr(actions, "_lane_writing", lambda paths_arg: False)
    monkeypatch.setattr(actions, "_terminate", lambda pid: killed.append(pid))

    message = actions.stop_engine(paths, timeout=0.05, poll=0.01)

    assert "timeout" in message
    assert killed == [str(os.getpid())]


def test_stop_engine_on_a_stopped_instance_does_nothing(tmp_path, monkeypatch):
    paths = root(tmp_path)
    paths.lock.write_bytes(b"0" + b"0")
    killed: list[str] = []
    monkeypatch.setattr(actions, "_terminate", lambda pid: killed.append(pid))

    assert actions.stop_engine(paths) == "not running"
    assert killed == []
    assert not paths.paused.exists()


def test_reports_page_points_at_the_generated_file(tmp_path):
    paths = root(tmp_path)

    assert actions.reports_page(paths) is None

    page = paths.root / "reports" / "downloads.html"
    page.parent.mkdir()
    page.write_text("<html></html>", encoding="utf-8")

    assert actions.reports_page(paths) == page


def test_add_links_skips_a_url_already_staged(tmp_path):
    paths = root(tmp_path)
    paths.clipboard.write_text("https://example.com/a\n", encoding="utf-8")

    added = actions.add_links(paths, "https://example.com/a\nhttps://example.com/b\n")

    assert added == 1
    assert paths.clipboard.read_text(encoding="utf-8").splitlines() == [
        "https://example.com/a", "https://example.com/b",
    ]


def test_queue_all_clipboard_moves_every_line(tmp_path):
    paths = root(tmp_path)
    paths.clipboard.write_text(
        "https://example.com/a\nhttps://example.com/b\n", encoding="utf-8"
    )

    assert actions.queue_all_clipboard(paths) == (2, 0)
    assert paths.queue.read_text(encoding="utf-8").splitlines() == [
        "https://example.com/a", "https://example.com/b",
    ]
    assert paths.clipboard.read_text(encoding="utf-8").strip() == ""
    assert actions.queue_all_clipboard(paths) == (0, 0)


def test_queue_all_clipboard_skips_duplicates_and_lines_already_queued(tmp_path):
    """The toast must not count a second copy or a line that is already queued."""
    paths = root(tmp_path)
    paths.clipboard.write_text(
        "https://example.com/a\nhttps://example.com/a\nhttps://example.com/b\n",
        encoding="utf-8",
    )
    paths.queue.write_text("https://example.com/a\n", encoding="utf-8")

    assert actions.queue_all_clipboard(paths) == (1, 2)
    assert paths.queue.read_text(encoding="utf-8").splitlines() == [
        "https://example.com/a", "https://example.com/b",
    ]
    assert paths.clipboard.read_text(encoding="utf-8").strip() == ""


def test_delete_all_clipboard_clears_without_queueing(tmp_path):
    paths = root(tmp_path)
    paths.clipboard.write_text("https://example.com/a\n", encoding="utf-8")

    assert actions.delete_all_clipboard(paths) == 1
    assert paths.clipboard.read_text(encoding="utf-8").strip() == ""
    assert not paths.queue.exists() or paths.queue.read_text(encoding="utf-8") == ""
    assert actions.delete_all_clipboard(paths) == 0
