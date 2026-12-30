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


def test_add_links_normalizes_bare_links_and_keeps_the_author(tmp_path):
    paths = root(tmp_path)

    added = actions.add_links(
        paths,
        "mega.nz/folder/abc#key\n"
        "mediafire.com/folder/xyz\tAdemar440\n",
    )

    assert added == 2
    assert paths.clipboard.read_text(encoding="utf-8").splitlines() == [
        "https://mega.nz/folder/abc#key",
        "https://mediafire.com/folder/xyz\tAdemar440",
    ]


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


def test_queue_clipboard_drops_a_line_already_in_the_queue(tmp_path):
    paths = root(tmp_path)
    paths.clipboard.write_text("https://example.com/a\n", encoding="utf-8")
    paths.queue.write_text("https://example.com/a\n", encoding="utf-8")

    assert actions.queue_clipboard(paths, "https://example.com/a") == "already queued"
    assert paths.clipboard.read_text(encoding="utf-8").strip() == ""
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

    assert actions.queue_all_clipboard(paths) == (2, 1, 0)
    assert paths.queue.read_text(encoding="utf-8").splitlines() == [
        "https://example.com/a\tauthor",
        "https://example.com/b\tauthor",
    ]
    assert paths.clipboard.read_text(encoding="utf-8").strip() == ""


def test_sort_clipboard_sorts_alphabetically(tmp_path):
    paths = root(tmp_path)
    paths.clipboard.write_text(
        "https://example.com/c\tFolder C\n"
        "https://example.com/a\tFolder A\n"
        "https://example.com/B\tFolder B\n",
        encoding="utf-8",
    )

    assert actions.sort_clipboard(paths) == 3
    assert paths.clipboard.read_text(encoding="utf-8").splitlines() == [
        "https://example.com/a\tFolder A",
        "https://example.com/B\tFolder B",
        "https://example.com/c\tFolder C",
    ]


def test_delete_clipboard_drops_it_without_queueing(tmp_path):
    paths = root(tmp_path)
    paths.clipboard.write_text("https://example.com/a\n", encoding="utf-8")

    assert actions.delete_clipboard(paths, "https://example.com/a") is True
    assert actions.delete_clipboard(paths, "https://example.com/a") is False
    assert paths.clipboard.read_text(encoding="utf-8").strip() == ""
    assert not paths.queue.exists() or paths.queue.read_text(encoding="utf-8").strip() == ""


def test_mega_probe_reads_the_list_output(monkeypatch):
    class Done:
        returncode = 1
        stdout = ""
        stderr = (
            "ERROR: Download failed for 'https://mega.nz/file/x#k': "
            "Can't determine file size"
        )

    monkeypatch.setattr(actions.subprocess, "run", lambda *a, **k: Done())
    assert actions._mega_probe("megatools", "https://mega.nz/file/x#k", 5) == "offline"

    Done.returncode = 0
    Done.stdout = "https://mega.nz/file/abc#key clip.mp4\n"
    Done.stderr = ""
    assert actions._mega_probe("megatools", "https://mega.nz/file/abc#key", 5) == "alive"

    Done.returncode = 0
    Done.stdout = ""
    Done.stderr = "WARNING: Skipping FS node abc because it has malformed attributes"
    assert actions._mega_probe("megatools", "https://mega.nz/folder/abc#bad", 5) == "unknown"

    Done.stderr = (
        "WARNING: Skipping FS node abc because it has malformed attributes\n"
        "ERROR: EXP folder fs has multiple toplevel nodes? Weird!"
    )
    assert actions._mega_probe("megatools", "https://mega.nz/folder/abc#key", 5) == "offline"

    Done.stderr = (
        "ERROR: Can't open folder 'https://mega.nz/folder/mdJmFZ7J#key': "
        "API call 'f' failed: Unexpected response"
    )
    assert actions._mega_probe("megatools", "https://mega.nz/folder/mdJmFZ7J#key", 5) == "offline"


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


def test_edit_line_changes_url_and_folder_columns_in_place(tmp_path):
    paths = root(tmp_path)
    paths.lock.write_bytes(b"0" + str(os.getpid()).encode("ascii"))
    paths.fail.write_text(
        "https://example.com/f1\told author\nhttps://example.com/f2\n",
        encoding="utf-8",
    )
    paths.skip.write_text("https://example.com/s1\n", encoding="utf-8")
    paths.clipboard.write_text(
        "https://example.com/c1\told\thttps://example.com/post/1\n", encoding="utf-8"
    )

    # Fail/skip/clipboard edits are locked writes and safe while a pass runs.
    assert actions.edit_line(
        paths, paths.fail, "https://example.com/f1\told author",
        "https://example.com/fixed\tnew author",
    ) is True
    assert actions.edit_line(
        paths, paths.skip, "https://example.com/s1",
        "https://example.com/s1\tKept Author\thttps://example.com/post/2",
    ) is True
    assert actions.edit_line(
        paths, paths.clipboard, "https://example.com/c1\told\thttps://example.com/post/1",
        "https://example.com/c1\tnew folder\thttps://example.com/post/3",
    ) is True

    assert paths.fail.read_text(encoding="utf-8").splitlines() == [
        "https://example.com/fixed\tnew author",
        "https://example.com/f2",
    ]
    assert paths.skip.read_text(encoding="utf-8").strip() == (
        "https://example.com/s1\tKept Author\thttps://example.com/post/2"
    )
    assert paths.clipboard.read_text(encoding="utf-8").strip() == (
        "https://example.com/c1\tnew folder\thttps://example.com/post/3"
    )


def test_edit_line_on_queue_needs_pause_and_handles_missing_lines(tmp_path):
    paths = root(tmp_path)
    paths.lock.write_bytes(b"0" + str(os.getpid()).encode("ascii"))
    paths.queue.write_text("https://example.com/q1\n", encoding="utf-8")

    with pytest.raises(actions.PanelError):
        actions.edit_line(
            paths, paths.queue, "https://example.com/q1", "https://example.com/q2"
        )

    actions.set_paused(paths, True)
    assert actions.edit_line(
        paths, paths.queue, "https://example.com/q1",
        "https://example.com/q2\tAuthor",
    ) is True
    assert actions.edit_line(
        paths, paths.queue, "https://example.com/q1", "https://example.com/q3"
    ) is False
    assert paths.queue.read_text(encoding="utf-8").splitlines() == [
        "https://example.com/q2\tAuthor",
    ]


def test_edit_line_rejects_invalid_lines(tmp_path):
    paths = root(tmp_path)
    paths.fail.write_text("https://example.com/f1\n", encoding="utf-8")

    with pytest.raises(actions.PanelError):
        actions.edit_line(paths, paths.fail, "https://example.com/f1", "")
    with pytest.raises(actions.PanelError):
        actions.edit_line(
            paths, paths.fail, "https://example.com/f1", "https://example.com/f2\nmore"
        )
    with pytest.raises(actions.PanelError):
        actions.edit_line(
            paths, paths.fail, "https://example.com/f1", "not a url\tAuthor"
        )
    assert paths.fail.read_text(encoding="utf-8").strip() == "https://example.com/f1"


def test_delete_line_drops_it_without_recording_it(tmp_path):
    paths = root(tmp_path)
    paths.queue.write_text(
        "https://example.com/q1\nhttps://example.com/q2\n", encoding="utf-8"
    )

    assert actions.delete_line(paths, paths.queue, "https://example.com/q1") is True
    assert actions.delete_line(paths, paths.queue, "https://example.com/gone") is False
    assert paths.queue.read_text(encoding="utf-8").splitlines() == ["https://example.com/q2"]
    assert not paths.skip.exists() or paths.skip.read_text(encoding="utf-8") == ""


def test_cancel_lane_writes_the_marker(tmp_path):
    paths = root(tmp_path)

    assert actions.cancel_lane(paths, 3, "https://example.com/v") is True
    assert (paths.state / "cancel-lane-3").read_text(encoding="utf-8") == "https://example.com/v"
    assert actions.cancel_lane(paths, None, "https://example.com/v") is False
    assert actions.cancel_lane(paths, 2, "") is False


def test_delete_queued_url_removes_matching_lines_without_touching_others(tmp_path):
    paths = root(tmp_path)
    paths.queue.write_text(
        "https://example.com/v\tAuthor\n"
        "https://example.com/other\tOther\n"
        "https://example.com/v\n",
        encoding="utf-8",
    )

    assert actions.delete_queued_url(paths, "https://example.com/v") is True
    assert paths.queue.read_text(encoding="utf-8").splitlines() == [
        "https://example.com/other\tOther",
    ]
    assert actions.delete_queued_url(paths, "https://example.com/v") is False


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
    options: list[dict] = []
    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.setenv("TERM", "dumb")

    def fake_popen(argv, **kwargs):
        spawned.append(list(argv))
        options.append(kwargs)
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
    env = options[0]["env"]
    assert "NO_COLOR" not in env
    assert env["TERM"] == "xterm-256color"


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


def test_queue_clipboard_checks_records_by_default(tmp_path):
    paths = root(tmp_path)
    paths.queue.write_text("https://example.com/a\n", encoding="utf-8")
    paths.archive.write_text(
        "2026-01-01 00:00:00\thttps://example.com/b\tfile.mp4\t1\n",
        encoding="utf-8",
    )
    paths.clipboard.write_text(
        "https://example.com/a\nhttps://example.com/b\n", encoding="utf-8"
    )

    assert actions.queue_clipboard(paths, "https://example.com/a") == "already queued"
    assert actions.queue_clipboard(paths, "https://example.com/b") == (
        "already downloaded"
    )
    assert paths.queue.read_text(encoding="utf-8").splitlines() == [
        "https://example.com/a",
    ]
    assert paths.clipboard.read_text(encoding="utf-8").strip() == ""


def test_queue_clipboard_skips_record_check_when_disabled(tmp_path):
    paths = root(tmp_path)
    paths.settings.parent.mkdir(parents=True, exist_ok=True)
    paths.settings.write_text("records_check = off\n", encoding="utf-8")
    paths.queue.write_text("https://example.com/a\n", encoding="utf-8")
    paths.archive.write_text(
        "2026-01-01 00:00:00\thttps://example.com/b\tfile.mp4\t1\n",
        encoding="utf-8",
    )
    paths.clipboard.write_text(
        "https://example.com/a\nhttps://example.com/b\n", encoding="utf-8"
    )

    assert actions.queue_clipboard(paths, "https://example.com/a") == "queued"
    assert actions.queue_clipboard(paths, "https://example.com/b") == "queued"
    assert paths.queue.read_text(encoding="utf-8").splitlines() == [
        "https://example.com/a",
        "https://example.com/a",
        "https://example.com/b",
    ]


def test_queue_clipboard_checks_downloads_when_records_check_is_on(tmp_path):
    paths = root(tmp_path)
    paths.archive.write_text(
        "2026-01-01 00:00:00\thttps://www.example.com/a\tfile.mp4\t1\n",
        encoding="utf-8",
    )
    paths.clipboard.write_text("https://example.com/a\n", encoding="utf-8")

    assert actions.queue_clipboard(paths, "https://example.com/a") == (
        "already downloaded"
    )
    assert paths.clipboard.read_text(encoding="utf-8").strip() == ""
    assert not paths.queue.exists() or paths.queue.read_text(encoding="utf-8") == ""


def test_queue_all_clipboard_checks_downloads_in_one_batch(tmp_path):
    paths = root(tmp_path)
    paths.archive.write_text(
        "2026-01-01 00:00:00\thttps://example.com/old\tfile.mp4\t1\n",
        encoding="utf-8",
    )
    paths.clipboard.write_text(
        "https://example.com/old\nhttps://example.com/new\n", encoding="utf-8"
    )

    assert actions.queue_all_clipboard(paths) == (1, 1, 0)
    assert paths.queue.read_text(encoding="utf-8").splitlines() == [
        "https://example.com/new",
    ]
    assert paths.clipboard.read_text(encoding="utf-8").strip() == ""


def test_queue_all_clipboard_collapses_its_own_duplicates_without_records_check(tmp_path):
    paths = root(tmp_path)
    paths.settings.parent.mkdir(parents=True, exist_ok=True)
    paths.settings.write_text("records_check = off\n", encoding="utf-8")
    paths.clipboard.write_text(
        "https://example.com/a\nhttps://example.com/a\nhttps://example.com/b\n",
        encoding="utf-8",
    )

    assert actions.queue_all_clipboard(paths) == (2, 1, 0)
    assert paths.queue.read_text(encoding="utf-8").splitlines() == [
        "https://example.com/a",
        "https://example.com/b",
    ]


def test_remove_duplicates_clears_queue_duplicates_and_downloads(tmp_path):
    paths = root(tmp_path)
    paths.archive.write_text(
        "2026-01-01 00:00:00\thttps://example.com/old\tfile.mp4\t1\n",
        encoding="utf-8",
    )
    paths.queue.write_text(
        "https://example.com/old\n"
        "https://example.com/a\n"
        "https://www.example.com/a\tAuthor\n"
        "https://example.com/b\n",
        encoding="utf-8",
    )

    removed = actions.remove_duplicates(paths)

    assert removed == 2
    assert paths.queue.read_text(encoding="utf-8").splitlines() == [
        "https://example.com/a\tAuthor",
        "https://example.com/b",
    ]


def test_remove_duplicates_keeps_a_partial_parked_post(tmp_path):
    """Fantia/pawchive partial posts sit in later.txt and downloads.tsv."""
    paths = root(tmp_path)
    partial = "https://pawchive.pw/patreon/user/100/post/147340591"
    paths.archive.write_text(
        "2026-01-01 00:00:00\tpawchive.pw/patreon/user/100/post/147340591"
        "\tone.jpg\t10\tArtist\n"
        "2026-01-01 00:00:00\texample.com/completely-downloaded"
        "\tfile.mp4\t20\tOther\n",
        encoding="utf-8",
    )
    paths.skip.write_text(partial + "\tArtist\n", encoding="utf-8")
    paths.queue.write_text(
        partial + "\tArtist\n"
        "https://example.com/completely-downloaded\n",
        encoding="utf-8",
    )

    removed = actions.remove_duplicates(paths)

    assert removed == 1
    assert paths.queue.read_text(encoding="utf-8").splitlines() == [
        partial + "\tArtist",
    ]


def test_remove_duplicates_checks_later_offline_and_fail_records(tmp_path):
    paths = root(tmp_path)
    paths.skip.write_text("https://example.com/parked\n", encoding="utf-8")
    paths.offline.write_text("https://example.com/gone\n", encoding="utf-8")
    paths.fail.write_text("https://example.com/failed\n", encoding="utf-8")
    paths.queue.write_text(
        "https://example.com/parked\n"
        "https://example.com/gone\n"
        "https://example.com/failed\n"
        "https://example.com/new\n",
        encoding="utf-8",
    )

    assert actions.remove_duplicates(paths) == 3
    assert paths.queue.read_text(encoding="utf-8").splitlines() == [
        "https://example.com/new",
    ]


def test_retry_line_keeps_a_recorded_partial_in_later(tmp_path):
    paths = root(tmp_path)
    partial = "https://fantia.jp/posts/123456"
    paths.archive.write_text(
        "2026-01-01 00:00:00\tfantia.jp/posts/123456\tone.jpg\t10\tArtist\n",
        encoding="utf-8",
    )
    paths.skip.write_text(partial + "\tArtist\n", encoding="utf-8")

    assert actions.retry_line(paths, paths.skip, partial + "\tArtist") is True

    assert paths.queue.read_text(encoding="utf-8").splitlines() == [
        partial + "\tArtist",
    ]
    assert paths.skip.read_text(encoding="utf-8").splitlines() == [
        partial + "\tArtist",
    ]
    assert actions.remove_duplicates(paths) == 0
    assert paths.queue.read_text(encoding="utf-8").splitlines() == [
        partial + "\tArtist",
    ]


def test_remove_duplicates_keeps_a_partial_fantia_post_parked_in_later(tmp_path):
    paths = root(tmp_path)
    partial = "https://fantia.jp/posts/123456"
    paths.archive.write_text(
        "2026-01-01 00:00:00\tfantia.jp/posts/123456\tone.jpg\t10\tArtist\n",
        encoding="utf-8",
    )
    paths.skip.write_text(partial + "\tArtist\n", encoding="utf-8")
    paths.queue.write_text(partial + "\n", encoding="utf-8")

    assert actions.remove_duplicates(paths) == 0
    assert paths.queue.read_text(encoding="utf-8").splitlines() == [partial]


def test_remove_duplicates_keeps_a_recorded_listing_page(tmp_path):
    paths = root(tmp_path)
    paths.config.mkdir(parents=True, exist_ok=True)
    paths.sites.write_text(
        "youtube.com keep=all min=0 key=v list=^/(?:playlist|@[^/]+(?:/videos)?)/?$\n",
        encoding="utf-8",
    )
    playlist = "https://www.youtube.com/playlist?list=PL123"
    video = "https://www.youtube.com/watch?v=abc123"
    paths.archive.write_text(
        "2026-01-01 00:00:00\tyoutube.com/playlist?list=PL123\tone.mp4\t10\n"
        "2026-01-01 00:00:00\tyoutube.com/watch?v=abc123\ttwo.mp4\t20\n",
        encoding="utf-8",
    )
    paths.queue.write_text(f"{playlist}\n{video}\n", encoding="utf-8")

    assert actions.remove_duplicates(paths) == 1
    assert paths.queue.read_text(encoding="utf-8").splitlines() == [playlist]


def test_queue_clipboard_batch_queues_only_selected_lines(tmp_path):
    paths = root(tmp_path)
    paths.clipboard.write_text(
        "https://example.com/a\nhttps://example.com/b\nhttps://example.com/c\n",
        encoding="utf-8",
    )

    assert actions.queue_clipboard_batch(
        paths, ["https://example.com/a", "https://example.com/c"]
    ) == (2, 0, 0)
    assert paths.queue.read_text(encoding="utf-8").splitlines() == [
        "https://example.com/a",
        "https://example.com/c",
    ]
    assert paths.clipboard.read_text(encoding="utf-8").splitlines() == [
        "https://example.com/b",
    ]


def test_queue_clipboard_batch_checks_records_once_for_the_batch(tmp_path):
    paths = root(tmp_path)
    paths.archive.write_text(
        "2026-01-01 00:00:00\thttps://example.com/old\tfile.mp4\t1\n",
        encoding="utf-8",
    )
    paths.clipboard.write_text(
        "https://example.com/old\nhttps://example.com/new\nhttps://example.com/new\n"
        "https://example.com/keep\n",
        encoding="utf-8",
    )

    assert actions.queue_clipboard_batch(
        paths,
        [
            "https://example.com/old",
            "https://example.com/new",
            "https://example.com/new",
        ],
    ) == (1, 2, 0)
    assert paths.queue.read_text(encoding="utf-8").splitlines() == [
        "https://example.com/new",
    ]
    assert paths.clipboard.read_text(encoding="utf-8").splitlines() == [
        "https://example.com/keep",
    ]


def test_queue_all_clipboard_moves_every_line(tmp_path):
    paths = root(tmp_path)
    paths.clipboard.write_text(
        "https://example.com/a\nhttps://example.com/b\n", encoding="utf-8"
    )

    assert actions.queue_all_clipboard(paths) == (2, 0, 0)
    assert paths.queue.read_text(encoding="utf-8").splitlines() == [
        "https://example.com/a", "https://example.com/b",
    ]
    assert paths.clipboard.read_text(encoding="utf-8").strip() == ""
    assert actions.queue_all_clipboard(paths) == (0, 0, 0)


def test_queue_all_clipboard_skips_duplicates_and_lines_already_queued(tmp_path):
    """The toast must not count a second copy or a line that is already queued."""
    paths = root(tmp_path)
    paths.clipboard.write_text(
        "https://example.com/a\nhttps://example.com/a\nhttps://example.com/b\n",
        encoding="utf-8",
    )
    paths.queue.write_text("https://example.com/a\n", encoding="utf-8")

    assert actions.queue_all_clipboard(paths) == (1, 2, 0)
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


def test_delete_all_waits_for_a_clipboard_line_being_checked(tmp_path, monkeypatch):
    import threading

    paths = root(tmp_path)
    paths.clipboard.write_text(
        "https://example.com/a\nhttps://example.com/b\n", encoding="utf-8"
    )
    entered = threading.Event()
    release = threading.Event()

    class SlowKnown:
        @classmethod
        def load(cls, *_args, **_kwargs):
            entered.set()
            assert release.wait(2)
            return cls()

        def status(self, _url):
            return ""

    monkeypatch.setattr(actions, "records_check_on", lambda _paths: True)
    monkeypatch.setattr(actions, "KnownLinks", SlowKnown)

    queued: dict[str, str] = {}

    def queue_one() -> None:
        queued["a"] = actions.queue_clipboard(paths, "https://example.com/a")

    checker = threading.Thread(target=queue_one)
    checker.start()
    assert entered.wait(2)

    deleted: dict[str, int] = {}

    def clear() -> None:
        deleted["n"] = actions.delete_all_clipboard(paths)

    clearer = threading.Thread(target=clear)
    clearer.start()
    clearer.join(0.1)
    assert clearer.is_alive()                       # waits behind the check
    assert "https://example.com/a" in paths.clipboard.read_text(encoding="utf-8")

    release.set()
    checker.join(2)
    clearer.join(2)
    assert queued["a"] == "queued"
    assert paths.queue.read_text(encoding="utf-8").splitlines() == [
        "https://example.com/a",
    ]
    assert paths.clipboard.read_text(encoding="utf-8") == ""
    assert deleted["n"] == 1                        # only b was still waiting


def test_restart_panel_spawns_the_detached_relauncher(tmp_path, monkeypatch):
    paths = root(tmp_path)
    calls: dict[str, object] = {}

    class FakeProc:
        pass

    def fake_popen(argv, **kwargs):
        calls["argv"] = argv
        calls["kwargs"] = kwargs
        return FakeProc()

    monkeypatch.setattr(actions.subprocess, "Popen", fake_popen)
    actions.restart_panel(paths, port=8899)

    argv = calls["argv"]
    assert argv[1:3] == ["-m", "dredge.panel.relaunch"]
    assert argv[argv.index("--root") + 1] == str(paths.root)
    assert argv[argv.index("--port") + 1] == "8899"
    assert argv[argv.index("--pid") + 1] == str(os.getpid())
    assert calls["kwargs"]["cwd"] == str(paths.root)


def test_relaunch_helpers(tmp_path):
    from dredge.panel import relaunch

    assert relaunch._pid_alive(os.getpid()) is True
    assert relaunch._pid_alive(0) is False
    command = relaunch._panel_command(tmp_path, 8899)
    assert command[1:3] == ["-m", "dredge.panel.app"]
    assert command[command.index("--root") + 1] == str(tmp_path)
    assert command[command.index("--port") + 1] == "8899"
    assert "--no-browser" in command


def test_mark_done_moves_each_record_list_into_downloads_with_a_note(tmp_path):
    from dredge.archive import read_rows

    paths = root(tmp_path)
    for index, path in enumerate(
        (paths.queue, paths.fail, paths.skip, paths.offline)
    ):
        line = f"https://example.com/page-{index}\tAuthor Folder"
        path.write_text(line + "\n", encoding="utf-8")
        assert actions.mark_done(paths, path, line) is True
        assert path.read_text(encoding="utf-8").strip() == ""
    rows = list(read_rows(paths.archive))
    assert len(rows) == 4
    assert {row.url for row in rows} == {
        "example.com/page-0", "example.com/page-1",
        "example.com/page-2", "example.com/page-3",
    }
    for row in rows:
        assert row.folder == "Author Folder"
        assert row.note == "Marked as done by the user"
        assert row.names == () and row.sizes == ()
        assert len(row.timestamp) == 19


def test_mark_done_adds_a_duplicate_when_the_url_is_already_recorded(tmp_path):
    from dredge.archive import read_rows

    paths = root(tmp_path)
    paths.archive.write_text(
        "2026-01-01 00:00:00\texample.com/already\told.mp4\t10\tOld Author\n",
        encoding="utf-8",
    )
    paths.skip.write_text("https://example.com/already\tNew Folder\n", encoding="utf-8")

    assert actions.mark_done(paths, paths.skip, "https://example.com/already\tNew Folder") is True

    rows = list(read_rows(paths.archive))
    assert len(rows) == 2
    assert rows[0].url == "example.com/already"
    assert rows[0].folder == "New Folder"
    assert rows[0].note == "Marked as done by the user"
    assert rows[1].timestamp == "2026-01-01 00:00:00"
    assert rows[1].names == ("old.mp4",)
    assert rows[1].folder == "Old Author"
    assert rows[1].note == ""
    assert paths.skip.read_text(encoding="utf-8").strip() == ""


def test_redownload_queues_the_history_url_and_keeps_the_archive(tmp_path):
    paths = root(tmp_path)
    archived = "2026-01-01 00:00:00\texample.com/already\told.mp4\t10\tAuthor Folder\n"
    paths.archive.write_text(archived, encoding="utf-8")

    assert actions.redownload(paths, "example.com/already", "Author Folder") is True
    assert actions.redownload(paths, "https://example.com/other") is True
    assert actions.redownload(paths, "") is False

    assert paths.queue.read_text(encoding="utf-8").splitlines() == [
        "https://example.com/already\tAuthor Folder",
        "https://example.com/other",
    ]
    assert paths.archive.read_text(encoding="utf-8") == archived


def test_mark_done_on_the_queue_needs_a_pause_and_missing_line_does_nothing(tmp_path):
    paths = root(tmp_path)
    paths.lock.write_bytes(b"0" + str(os.getpid()).encode("ascii"))
    paths.queue.write_text("https://example.com/q1\n", encoding="utf-8")

    with pytest.raises(actions.PanelError):
        actions.mark_done(paths, paths.queue, "https://example.com/q1")
    assert actions.mark_done(paths, paths.fail, "https://example.com/missing") is False

    actions.set_paused(paths, True)
    assert actions.mark_done(paths, paths.queue, "https://example.com/q1") is True
    assert paths.queue.read_text(encoding="utf-8").strip() == ""
    assert paths.archive.read_text(encoding="utf-8").strip()


def _probe_on(paths: Paths) -> None:
    paths.config.mkdir(parents=True, exist_ok=True)
    paths.settings.write_text("clipboard_probe = on\n", encoding="utf-8")


def test_probe_mode_expands_a_queued_container_line_into_the_clipboard(
    tmp_path, monkeypatch
):
    paths = root(tmp_path)
    _probe_on(paths)
    container = "https://mega.nz/folder/AbCdEf12#key\tAuthor\tpost"
    child = "https://mega.nz/folder/AbCdEf12#key/file/JoMmDbwD\tAuthor/MMD_upload [AbCdEf12]\tMMD_upload/clip.mp4"
    paths.clipboard.write_text(container + "\n", encoding="utf-8")
    monkeypatch.setattr(actions, "expand_line", lambda *a, **k: [child])

    assert actions.queue_clipboard(paths, container) == "expanded"
    assert not paths.queue.exists() or paths.queue.read_text(encoding="utf-8").strip() == ""
    assert paths.clipboard.read_text(encoding="utf-8").splitlines() == [child]


def test_probe_mode_refreshes_existing_child_rows_on_expansion(
    tmp_path, monkeypatch
):
    paths = root(tmp_path)
    _probe_on(paths)
    container = "https://mega.nz/folder/AbCdEf12#key\tAuthor"
    old_child = "https://mega.nz/folder/AbCdEf12#key/file/JoMmDbwD\tAuthor\told"
    new_child = "https://mega.nz/folder/AbCdEf12#key/file/JoMmDbwD\tAuthor/MMD_upload [AbCdEf12]\tMMD_upload/clip.mp4"
    paths.clipboard.write_text(
        old_child + "\n" + container + "\n", encoding="utf-8"
    )
    monkeypatch.setattr(actions, "expand_line", lambda *a, **k: [new_child])

    assert actions.queue_clipboard(paths, container) == "expanded"
    assert paths.clipboard.read_text(encoding="utf-8").splitlines() == [new_child]


def test_probe_mode_queues_a_leaf_line_normally(tmp_path, monkeypatch):
    paths = root(tmp_path)
    _probe_on(paths)
    line = "https://example.com/file/1\tAuthor\tAuthor/file.mp4"
    paths.clipboard.write_text(line + "\n", encoding="utf-8")
    monkeypatch.setattr(actions, "expand_line", lambda *a, **k: [])

    assert actions.queue_clipboard(paths, line) == "queued"
    assert paths.queue.read_text(encoding="utf-8").splitlines() == [
        "https://example.com/file/1\tAuthor"
    ]


def test_queue_all_with_probe_mode_expands_containers_and_queues_leaves(
    tmp_path, monkeypatch
):
    paths = root(tmp_path)
    _probe_on(paths)
    container = "https://example.com/folder\tAuthor"
    leaf = "https://example.com/file.jpg\tAuthor\tfile.jpg"
    child = "https://example.com/child.jpg\tAuthor/Server\tServer/child.jpg"
    paths.clipboard.write_text(container + "\n" + leaf + "\n", encoding="utf-8")

    def fake_expand(_paths, _knowledge, _engines, line, **kwargs):
        return [child] if line == container else []

    monkeypatch.setattr(actions, "expand_line", fake_expand)

    assert actions.queue_all_clipboard(paths) == (1, 0, 1)
    assert paths.queue.read_text(encoding="utf-8").splitlines() == [
        "https://example.com/file.jpg\tAuthor"
    ]
    assert paths.clipboard.read_text(encoding="utf-8").splitlines() == [child]


def test_queue_batch_with_probe_mode_expands_and_skips_child_duplicates(
    tmp_path, monkeypatch
):
    paths = root(tmp_path)
    _probe_on(paths)
    container = "https://example.com/folder\tAuthor"
    child = "https://example.com/child.jpg\tAuthor/Server\tServer/child.jpg"
    paths.clipboard.write_text(container + "\n" + child + "\n", encoding="utf-8")

    def fake_expand(_paths, _knowledge, _engines, line, **kwargs):
        return [child] if line == container else []

    monkeypatch.setattr(actions, "expand_line", fake_expand)

    assert actions.queue_clipboard_batch(paths, [container, child]) == (0, 0, 1)
    assert not paths.queue.exists() or paths.queue.read_text(encoding="utf-8").strip() == ""
    assert paths.clipboard.read_text(encoding="utf-8").splitlines() == [child]
