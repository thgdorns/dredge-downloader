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

    assert state.read_live_options(paths) == {"when_done": "off"}
    state.set_live_option(paths, "when_done", "sleep")
    assert paths.live_options.exists()
    assert state.read_live_options(paths) == {"when_done": "sleep"}
    state.clear_live_options(paths)
    assert not paths.live_options.exists()


def test_broken_or_string_live_options_fall_back_safely(tmp_path):
    from dredge.config import Paths

    paths = Paths(tmp_path)
    paths.ensure()
    paths.live_options.write_text("not json", encoding="utf-8")
    assert state.read_live_options(paths) == {"when_done": "off"}

    paths.live_options.write_text(
        '{"records_check": "off", "strict_mode": "on", "when_done": "reboot"}',
        encoding="utf-8",
    )
    values = state.read_live_options(paths)
    assert "records_check" not in values
    assert "strict_mode" not in values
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


def test_strict_generic_reads_the_saved_config(tmp_path):
    from dredge.config import Paths

    paths = Paths(tmp_path)
    paths.ensure()
    paths.config.mkdir(parents=True, exist_ok=True)
    paths.settings.write_text(
        "[dest:default]\npath = E:\\Downloads\nstrict_generic = on\n",
        encoding="utf-8",
    )
    assert state.strict_generic_on(paths) is True

    paths.settings.write_text(
        "[dest:default]\npath = E:\\Downloads\nstrict_generic = off\n",
        encoding="utf-8",
    )
    assert state.strict_generic_on(paths) is False


def test_records_check_reads_the_saved_config(tmp_path):
    from dredge.config import Paths

    paths = Paths(tmp_path)
    paths.ensure()
    assert state.records_check_on(paths) is True

    paths.config.mkdir(parents=True, exist_ok=True)
    paths.settings.write_text("records_check = off\n", encoding="utf-8")
    assert state.records_check_on(paths) is False

    paths.settings.write_text("records_check = on\n", encoding="utf-8")
    assert state.records_check_on(paths) is True


def test_clipboard_probe_reads_the_saved_config(tmp_path):
    from dredge.config import Paths

    paths = Paths(tmp_path)
    paths.ensure()
    assert state.clipboard_probe_on(paths) is False

    paths.config.mkdir(parents=True, exist_ok=True)
    paths.settings.write_text("clipboard_probe = on\n", encoding="utf-8")
    assert state.clipboard_probe_on(paths) is True

    paths.settings.write_text("clipboard_probe = off\n", encoding="utf-8")
    assert state.clipboard_probe_on(paths) is False


def test_refresh_live_options_applies_the_panel_and_config(tmp_path):
    from dredge.config import Paths, Runtime, Settings

    paths = Paths(tmp_path)
    paths.ensure()
    runtime = Runtime(paths, Settings.load(paths))
    state.write_live_options(paths, {
        "when_done": "shutdown",
    })
    paths.config.mkdir(parents=True, exist_ok=True)
    paths.settings.write_text(
        "scan_links = on\nstrict_generic = on\nrecords_check = off\n",
        encoding="utf-8",
    )

    state.refresh_live_options(runtime)

    assert runtime.archive_check is False
    assert runtime.settings.records_check is False
    assert runtime.strict_generic is True
    assert runtime.when_done == "shutdown"
    assert runtime.settings.scan_links == "on"


def test_init_live_options_resets_the_run_only_switches(tmp_path):
    from dredge.config import Paths, Runtime, Settings

    paths = Paths(tmp_path)
    paths.ensure()
    paths.config.mkdir(parents=True, exist_ok=True)
    paths.settings.write_text("records_check = off\n", encoding="utf-8")
    runtime = Runtime(paths, Settings.load(paths, strict_generic=True))
    runtime.archive_check = True
    runtime.when_done = "shutdown"

    state.init_live_options(runtime)

    assert runtime.archive_check is False
    assert runtime.settings.records_check is False
    assert runtime.strict_generic is True
    assert runtime.when_done == "off"
    assert state.read_live_options(paths) == {"when_done": "off"}


def test_init_live_options_defaults_records_check_on(tmp_path):
    from dredge.config import Paths, Runtime, Settings

    paths = Paths(tmp_path)
    paths.ensure()
    runtime = Runtime(paths, Settings.load(paths))
    runtime.archive_check = False
    runtime.when_done = "shutdown"

    state.init_live_options(runtime)

    assert runtime.archive_check is True
    assert runtime.settings.records_check is True
    assert runtime.when_done == "off"
    assert state.read_live_options(paths) == {"when_done": "off"}


def test_reload_settings_applies_config_changes_and_keeps_cli_overrides(tmp_path):
    from dredge.config import Paths, Runtime, Settings

    paths = Paths(tmp_path)
    paths.ensure()
    paths.config.mkdir(parents=True, exist_ok=True)
    paths.settings.write_text(
        "max_downloads = 2\nmax_per_site = 0\ndest_fallback_below_gb = 10\n"
        "scan_links = on\n",
        encoding="utf-8",
    )
    runtime = Runtime(paths, Settings.load(paths))
    runtime.load_overrides = {"max_downloads": 5, "dry_run": True}
    runtime.archive_check = True
    runtime.strict_generic = True
    runtime.when_done = "sleep"
    original_settings = runtime.settings

    paths.settings.write_text(
        "max_downloads = 6\nmax_per_site = 3\ndest_fallback_below_gb = 15\n"
        "exhentai_quality = low\nscan_links = off\nrecords_check = off\n",
        encoding="utf-8",
    )
    state.reload_settings(runtime)

    # same object identity for references held by closures/watchdog
    assert runtime.settings is original_settings
    assert runtime.settings.max_per_site == 3
    assert runtime.settings.dest_fallback_below_gb == 15
    assert runtime.settings.exhentai_quality == "low"
    assert runtime.settings.scan_links == "off"
    assert runtime.settings.records_check is False
    # CLI override wins over the saved value; when_done survives the reload
    assert runtime.settings.max_downloads == 5
    assert runtime.settings.dry_run is True
    assert runtime.max_downloads == 5
    assert runtime.archive_check is False
    assert runtime.strict_generic is True
    assert runtime.when_done == "sleep"


def test_reload_settings_updates_lanes_without_a_cli_override(tmp_path):
    from dredge.config import Paths, Runtime, Settings

    paths = Paths(tmp_path)
    paths.ensure()
    paths.config.mkdir(parents=True, exist_ok=True)
    paths.settings.write_text("max_downloads = 2\n", encoding="utf-8")
    runtime = Runtime(paths, Settings.load(paths))
    assert runtime.max_downloads == 2

    paths.settings.write_text("max_downloads = 8\n", encoding="utf-8")
    state.reload_settings(runtime)

    assert runtime.settings.max_downloads == 8
    assert runtime.max_downloads == 8


def test_reload_knowledge_applies_sites_and_mirrors_in_place(tmp_path):
    from dredge.config import Paths, Runtime, Settings
    from dredge.sites import MirrorTable, SiteRule
    from dredge.urls import Knowledge

    paths = Paths(tmp_path)
    paths.ensure()
    paths.config.mkdir(parents=True, exist_ok=True)
    paths.sites.write_text("old.example keep=all\n", encoding="utf-8")
    paths.mirrors.write_text("old.example mirror.example\n", encoding="utf-8")
    runtime = Runtime(paths, Settings.load(paths))
    knowledge = Knowledge.load(paths.config)
    assert knowledge.rule("https://old.example/x") is not None

    paths.sites.write_text(
        "* keepfrag=^keep\nnew.example serial=2 also=alias.example\n",
        encoding="utf-8",
    )
    paths.mirrors.write_text("new.example sibling.example\n", encoding="utf-8")
    state.reload_knowledge(runtime, knowledge)

    assert knowledge.rule("https://old.example/x") is None
    rule = knowledge.rule("https://alias.example/x")
    assert rule is not None
    assert rule.host == "new.example"
    assert rule.serial is True and rule.lanes == 2
    assert knowledge.canon("https://new.example/post/1#keep") == (
        "new.example/post/1#keep"
    )
    assert knowledge.dl_url("https://new.example/post/1") == (
        "https://sibling.example/post/1"
    )
    assert isinstance(knowledge, Knowledge)
    assert isinstance(knowledge.mirrors, MirrorTable)
    assert isinstance(knowledge.global_rule, SiteRule)


def test_reload_knowledge_keeps_rules_when_config_load_fails(tmp_path, monkeypatch):
    from dredge.config import Paths, Runtime, Settings
    from dredge.urls import Knowledge

    paths = Paths(tmp_path)
    paths.ensure()
    paths.config.mkdir(parents=True, exist_ok=True)
    paths.sites.write_text("old.example keep=all\n", encoding="utf-8")
    runtime = Runtime(paths, Settings.load(paths))
    knowledge = Knowledge.load(paths.config)

    def failing_load(cls, config_dir):
        raise OSError("file in use")

    monkeypatch.setattr(Knowledge, "load", classmethod(failing_load))
    state.reload_knowledge(runtime, knowledge)

    assert knowledge.rule("https://old.example/x") is not None


def test_reload_settings_regenerates_gallery_runtime(tmp_path):
    from dredge.config import Paths, Runtime, Settings, write_gallery_runtime

    paths = Paths(tmp_path)
    paths.ensure()
    paths.config.mkdir(parents=True, exist_ok=True)
    paths.settings.write_text("gdl_dir = old-folder\n", encoding="utf-8")
    runtime = Runtime(paths, Settings.load(paths))
    write_gallery_runtime(paths, runtime.settings)
    assert '"old-folder"' in paths.gallery_runtime.read_text(encoding="utf-8")

    paths.settings.write_text("gdl_dir = new-folder\n", encoding="utf-8")
    state.reload_settings(runtime)

    assert '"new-folder"' in paths.gallery_runtime.read_text(encoding="utf-8")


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
