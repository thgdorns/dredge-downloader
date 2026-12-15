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


def test_edit_clipboard_drops_the_referrer_on_the_way_to_the_queue(tmp_path):
    from dredge.config import Paths

    paths = Paths(tmp_path)
    paths.ensure()
    paths.clipboard.write_text(
        "https://example.com/a\tauthor\\post\thttps://example.com/post/1\n",
        encoding="utf-8",
    )

    moved = state.edit_clipboard(
        paths, opener=lambda path: None, ask=lambda prompt: "y",
        out=lambda message: None,
    )

    assert moved == 1
    assert paths.queue.read_text(encoding="utf-8").splitlines() == [
        "https://example.com/a\tauthor\\post"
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






def test_live_options_round_trip_and_defaults(tmp_path):
    from dredge.config import Paths

    paths = Paths(tmp_path)
    paths.ensure()

    assert state.read_live_options(paths) == {
        "records_check": True,
        "strict_mode": False,
        "when_done": "off",
    }
    state.set_live_option(paths, "strict_mode", True)
    state.set_live_option(paths, "records_check", False)
    state.set_live_option(paths, "when_done", "sleep")
    assert paths.live_options.exists()
    assert state.read_live_options(paths) == {
        "records_check": False,
        "strict_mode": True,
        "when_done": "sleep",
    }
    state.clear_live_options(paths)
    assert not paths.live_options.exists()


def test_broken_or_string_live_options_fall_back_safely(tmp_path):
    from dredge.config import Paths

    paths = Paths(tmp_path)
    paths.ensure()
    paths.live_options.write_text("not json", encoding="utf-8")
    assert state.read_live_options(paths)["records_check"] is True

    paths.live_options.write_text(
        '{"records_check": "off", "strict_mode": "on", "when_done": "reboot"}',
        encoding="utf-8",
    )
    values = state.read_live_options(paths)
    assert values["records_check"] is False
    assert values["strict_mode"] is True
    # A value that is not one of the four actions falls back to off.
    assert values["when_done"] == "off"


def test_scan_links_reads_the_saved_config(tmp_path):
    from dredge.config import Paths

    paths = Paths(tmp_path)
    paths.ensure()
    paths.config.mkdir(parents=True, exist_ok=True)
    paths.settings.write_text(
        "[dest:default]\npath = E:\\Downloads\n\nscan_links = on\n",
        encoding="utf-8",
    )

    assert state.config_value(paths, "scan_links") == "on"
    assert state.scan_links_on(paths) is True

    paths.settings.write_text(
        "[dest:default]\npath = E:\\Downloads\nscan_links = off\n",
        encoding="utf-8",
    )
    assert state.scan_links_on(paths) is False


def test_refresh_live_options_applies_the_panel_and_config(tmp_path):
    from dredge.config import Paths, Runtime, Settings

    paths = Paths(tmp_path)
    paths.ensure()
    runtime = Runtime(paths, Settings.load(paths))
    state.write_live_options(paths, {
        "records_check": False,
        "strict_mode": True,
        "when_done": "shutdown",
    })
    paths.config.mkdir(parents=True, exist_ok=True)
    paths.settings.write_text("scan_links = on\n", encoding="utf-8")

    state.refresh_live_options(runtime)

    assert runtime.archive_check is False
    assert runtime.strict_generic is True
    assert runtime.when_done == "shutdown"
    assert runtime.settings.scan_links == "on"


def test_init_live_options_resets_the_run_only_switches(tmp_path):
    from dredge.config import Paths, Runtime, Settings

    paths = Paths(tmp_path)
    paths.ensure()
    runtime = Runtime(paths, Settings.load(paths, strict_generic=True))
    runtime.archive_check = False
    runtime.when_done = "shutdown"

    state.init_live_options(runtime)

    assert runtime.archive_check is True
    assert runtime.strict_generic is True
    assert runtime.when_done == "off"
    assert state.read_live_options(paths) == {
        "records_check": True,
        "strict_mode": True,
        "when_done": "off",
    }


def test_update_failed_set_keeps_the_failed_lines_destination(tmp_path):
    from dredge import records
    from dredge.config import Paths, Runtime, Settings
    from dredge.sites import MirrorTable, SiteRule
    from dredge.urls import Knowledge

    paths = Paths(tmp_path)
    paths.ensure()
    records.write_lines(paths.fail, ["https://example.com/a\tHurry-Workshop"])
    knowledge = Knowledge(
        rules={}, global_rule=SiteRule(host="*"), mirrors=MirrorTable()
    )
    runtime = Runtime(paths, Settings.load(paths))

    state.update_failed_set(runtime, knowledge)

    assert runtime.failed_specs["https://example.com/a"] == "Hurry-Workshop"
