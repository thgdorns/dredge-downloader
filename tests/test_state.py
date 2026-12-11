from dredge import state


def test_wait_returns_as_soon_as_the_inbox_appears(tmp_path):
    queue = tmp_path / "queue.txt"
    queue.write_text("", encoding="utf-8")
    inbox = tmp_path / "clip-inbox.txt"
    ticks: list[int] = []

    def sleep(_seconds: float) -> None:
        ticks.append(1)
        if len(ticks) == 2:
            inbox.write_text("https://example.com/a\n", encoding="utf-8")

    state.wait_for_change(queue, inbox, 5, sleep=sleep)

    assert len(ticks) == 2


def test_wait_returns_when_the_queue_is_touched(tmp_path):
    import os

    queue = tmp_path / "queue.txt"
    queue.write_text("a\n", encoding="utf-8")
    inbox = tmp_path / "clip-inbox.txt"
    ticks: list[int] = []

    def sleep(_seconds: float) -> None:
        ticks.append(1)
        if len(ticks) == 2:
            os.utime(queue, (1_700_000_000, 1_700_000_000))

    state.wait_for_change(queue, inbox, 5, sleep=sleep)

    assert len(ticks) == 2


def test_migrate_clipboard_moves_the_old_inbox(tmp_path):
    from dredge.config import Paths

    paths = Paths(tmp_path)
    paths.ensure()
    (paths.state / "clip-inbox.txt").write_text("https://example.com/a\n", encoding="utf-8")

    state.migrate_clipboard(paths)

    assert paths.clipboard.read_text(encoding="utf-8").splitlines() == [
        "https://example.com/a"
    ]
    assert not (paths.state / "clip-inbox.txt").exists()


def test_wait_for_change_without_an_inbox_waits_for_the_queue(tmp_path):
    import os

    queue = tmp_path / "queue.txt"
    queue.write_text("a\n", encoding="utf-8")
    ticks: list[int] = []

    def sleep(_seconds: float) -> None:
        ticks.append(1)
        if len(ticks) == 2:
            os.utime(queue, (1_700_000_000, 1_700_000_000))

    state.wait_for_change(queue, None, 5, sleep=sleep)

    assert len(ticks) == 2


def test_edit_clipboard_queues_what_the_editor_left(tmp_path):
    from dredge.config import Paths

    paths = Paths(tmp_path)
    paths.ensure()

    def opener(path):
        path.write_text(
            "https://example.com/a\nhttps://example.com/b\n", encoding="utf-8"
        )

    moved = state.edit_clipboard(
        paths, opener=opener, ask=lambda prompt: "y", out=lambda message: None
    )

    assert moved == 2
    assert paths.queue.read_text(encoding="utf-8").splitlines() == [
        "https://example.com/a", "https://example.com/b",
    ]
    assert paths.clipboard.read_text(encoding="utf-8").strip() == ""


def test_edit_clipboard_keeps_the_lines_when_the_answer_is_no(tmp_path):
    from dredge.config import Paths

    paths = Paths(tmp_path)
    paths.ensure()
    paths.clipboard.write_text("https://example.com/a\n", encoding="utf-8")

    moved = state.edit_clipboard(
        paths, opener=lambda path: None, ask=lambda prompt: "n", out=lambda message: None
    )

    assert moved == 0
    assert paths.clipboard.read_text(encoding="utf-8").strip() == "https://example.com/a"
    assert not paths.queue.exists() or paths.queue.read_text(encoding="utf-8") == ""


def test_edit_clipboard_with_an_empty_file_does_not_ask(tmp_path):
    from dredge.config import Paths

    paths = Paths(tmp_path)
    paths.ensure()

    def ask(prompt):
        raise AssertionError("nothing to ask when the file is empty")

    moved = state.edit_clipboard(
        paths, opener=lambda path: None, ask=ask, out=lambda message: None
    )

    assert moved == 0


def test_the_clipboard_notice_round_trips(tmp_path):
    from dredge.config import Paths

    paths = Paths(tmp_path)
    paths.ensure()
    assert state.read_clipboard_notice(paths) == (0, "")

    state.write_clipboard_notice(paths, "clipboard: a is already in clipboard.txt.")
    stamp, text = state.read_clipboard_notice(paths)
    assert stamp > 0
    assert text == "clipboard: a is already in clipboard.txt."

    state.write_clipboard_notice(
        paths, "clipboard: 2 URL(s) are already in clipboard.txt."
    )
    assert state.read_clipboard_notice(paths)[1] == (
        "clipboard: 2 URL(s) are already in clipboard.txt."
    )




