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
    assert paths.clip_inbox.read_text(encoding="utf-8").splitlines()[:2] == [
        "https://example.com/a",
        "https://example.com/b",
    ]


def test_add_links_keeps_a_tab_destination(tmp_path):
    paths = root(tmp_path)

    added = actions.add_links(paths, "https://example.com/a\tE:\\OTR\\porn\n")

    assert added == 1
    assert "\tE:\\OTR\\porn" in paths.clip_inbox.read_text(encoding="utf-8")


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


def test_retry_failed_refuses_while_a_pass_is_running(tmp_path):
    paths = root(tmp_path)
    paths.fail.write_text("https://example.com/f1\n", encoding="utf-8")
    paths.lock.write_bytes(b"0" + str(os.getpid()).encode("ascii"))

    with pytest.raises(actions.PanelError):
        actions.retry_failed(paths)

    assert paths.fail.read_text(encoding="utf-8").strip() == "https://example.com/f1"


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


def test_retry_with_nothing_to_move_changes_nothing(tmp_path):
    paths = root(tmp_path)

    assert actions.retry_failed(paths) == 0
    assert actions.retry_skipped(paths) == 0
    assert not paths.queue.exists() or paths.queue.read_text(encoding="utf-8") == ""


def test_reports_page_points_at_the_generated_file(tmp_path):
    paths = root(tmp_path)

    assert actions.reports_page(paths) is None

    page = paths.root / "reports" / "downloads.html"
    page.parent.mkdir()
    page.write_text("<html></html>", encoding="utf-8")

    assert actions.reports_page(paths) == page
