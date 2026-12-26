from pathlib import Path

import pytest

from dredge.config import (
    Paths,
    Settings,
    read_mega_login,
    remove_custom_destination,
    save_custom_destination,
    save_destination_layout,
    save_destination_path,
    save_mega_login,
    save_setting,
    write_gallery_runtime,
)


def test_top_level_settings_after_destination_sections_are_read(tmp_path):
    paths = Paths(tmp_path)
    paths.ensure()
    paths.config.mkdir(parents=True, exist_ok=True)
    paths.settings.write_text(
        """# header
[dest:default]
path = D:/Downloads
layout = creator

[dest:porn]
path = D:/OTR/porn
layout = flat

max_downloads = 7
cookies_browser = test
""",
        encoding="utf-8",
    )

    settings = Settings.load(paths)

    assert settings.max_downloads == 7
    assert settings.cookies_browser == "test"


def test_custom_destination_can_be_added_updated_and_removed(tmp_path):
    paths = Paths(tmp_path)
    paths.ensure()
    paths.config.mkdir(parents=True, exist_ok=True)
    paths.settings.write_text(
        "[dest:default]\npath = E:\\Downloads\nlayout = creator\n\n"
        "destination_default = default\n",
        encoding="utf-8",
    )
    save_custom_destination(paths.settings, "Music", "E:\\Music")
    settings = Settings.load(paths)
    assert settings.destinations["music"].path == Path("E:\\Music")
    assert settings.destinations["music"].layout == "creator"

    save_custom_destination(paths.settings, "music", "E:\\Audio")
    settings = Settings.load(paths)
    assert settings.destinations["music"].path == Path("E:\\Audio")
    assert "destination_default = default" in paths.settings.read_text(encoding="utf-8")

    assert remove_custom_destination(paths.settings, "music") is True
    settings = Settings.load(paths)
    assert "music" not in settings.destinations
    assert "destination_default = default" in paths.settings.read_text(encoding="utf-8")
    assert remove_custom_destination(paths.settings, "missing") is False


def test_strict_generic_is_a_saved_setting(tmp_path):
    paths = Paths(tmp_path)
    paths.ensure()
    paths.config.mkdir(parents=True, exist_ok=True)
    paths.settings.write_text("strict_generic = on\n", encoding="utf-8")
    assert Settings.load(paths).strict_generic is True
    paths.settings.write_text("strict_generic = off\n", encoding="utf-8")
    assert Settings.load(paths).strict_generic is False


def test_records_check_is_a_saved_setting_on_by_default(tmp_path):
    paths = Paths(tmp_path)
    paths.ensure()
    paths.config.mkdir(parents=True, exist_ok=True)
    assert Settings.load(paths).records_check is True
    paths.settings.write_text("records_check = off\n", encoding="utf-8")
    assert Settings.load(paths).records_check is False
    paths.settings.write_text("records_check = on\n", encoding="utf-8")
    assert Settings.load(paths).records_check is True


def test_clipboard_probe_is_a_saved_setting_off_by_default(tmp_path):
    paths = Paths(tmp_path)
    paths.ensure()
    paths.config.mkdir(parents=True, exist_ok=True)
    assert Settings.load(paths).clipboard_probe == "off"
    paths.settings.write_text("clipboard_probe = on\n", encoding="utf-8")
    assert Settings.load(paths).clipboard_probe == "on"
    paths.settings.write_text("clipboard_probe = off\n", encoding="utf-8")
    assert Settings.load(paths).clipboard_probe == "off"


def test_save_setting_replaces_only_that_line(tmp_path):
    paths = Paths(tmp_path)
    paths.ensure()
    paths.config.mkdir(parents=True, exist_ok=True)
    paths.settings.write_text(
        """# header
[dest:default]
path = D:/Downloads

max_downloads = 4
idle_seconds = 3
""",
        encoding="utf-8",
    )

    save_setting(paths.settings, "max_downloads", "7")

    text = paths.settings.read_text(encoding="utf-8")
    assert "max_downloads = 7" in text
    assert text.count("max_downloads") == 1
    assert "# header" in text and "idle_seconds = 3" in text
    assert Settings.load(paths).max_downloads == 7


def test_mega_login_is_stored_in_megatools_ini(tmp_path):
    paths = Paths(tmp_path)
    assert paths.mega_ini == tmp_path / "mega.ini"
    assert read_mega_login(paths.mega_ini) == ("", "")

    save_mega_login(paths.mega_ini, "person@example.com", "p@ss\\word")
    assert read_mega_login(paths.mega_ini) == ("person@example.com", "p@ss\\word")
    text = paths.mega_ini.read_text(encoding="utf-8")
    assert "[Login]" in text
    assert "Username = person@example.com" in text
    assert "Password = p@ss\\\\word" in text

    paths.mega_ini.write_text(
        text + "\n[Network]\nProxy = socks5://127.0.0.1:9050\n",
        encoding="utf-8",
    )
    save_mega_login(paths.mega_ini, "other@example.com", "newpass")
    assert read_mega_login(paths.mega_ini) == ("other@example.com", "newpass")
    assert "[Network]" in paths.mega_ini.read_text(encoding="utf-8")


def test_mega_login_rejects_blank_fields_and_line_breaks(tmp_path):
    paths = Paths(tmp_path)
    for login, password in (
        ("", "secret"),
        ("user@example.com", ""),
        ("user@example.com", "a\nb"),
    ):
        with pytest.raises(ValueError):
            save_mega_login(paths.mega_ini, login, password)


def test_save_destination_path_edits_only_the_section_path(tmp_path):
    paths = Paths(tmp_path)
    paths.ensure()
    paths.config.mkdir(parents=True, exist_ok=True)
    paths.settings.write_text(
        """# header
[dest:default]
path = E:\\Downloads
layout = creator

[dest:porn]
path = E:\\OTR\\porn
layout = flat

max_downloads = 2
""",
        encoding="utf-8",
    )

    save_destination_path(paths.settings, "default", "F:\\Downloads")

    text = paths.settings.read_text(encoding="utf-8")
    assert "path = F:\\Downloads" in text
    assert "path = E:\\OTR\\porn" in text
    assert "max_downloads = 2" in text
    assert "# header" in text
    settings = Settings.load(paths)
    assert settings.destinations["default"].path == Path("F:\\Downloads")
    assert settings.destinations["porn"].path == Path("E:\\OTR\\porn")


def test_save_destination_path_falls_back_to_legacy_dest_default(tmp_path):
    paths = Paths(tmp_path)
    paths.ensure()
    paths.config.mkdir(parents=True, exist_ok=True)
    paths.settings.write_text("dest_default = E:/Downloads\n", encoding="utf-8")

    save_destination_path(paths.settings, "default", "F:/Downloads")

    assert "dest_default = F:/Downloads" in paths.settings.read_text(encoding="utf-8")


def test_save_destination_layout_edits_only_that_section_layout(tmp_path):
    paths = Paths(tmp_path)
    paths.ensure()
    paths.config.mkdir(parents=True, exist_ok=True)
    paths.settings.write_text(
        """# header
[dest:default]
path = E:\\Downloads
layout = creator

[dest:music]
path = E:\\Music
layout = creator

max_downloads = 2
""",
        encoding="utf-8",
    )

    save_destination_layout(paths.settings, "music", "flat")

    text = paths.settings.read_text(encoding="utf-8")
    assert "layout = flat" in text
    assert "path = E:\\Music" in text
    assert "max_downloads = 2" in text
    assert "# header" in text
    settings = Settings.load(paths)
    assert settings.destinations["music"].layout == "flat"
    assert settings.destinations["default"].layout == "creator"


def test_save_custom_destination_writes_and_keeps_layout(tmp_path):
    paths = Paths(tmp_path)
    paths.ensure()
    paths.config.mkdir(parents=True, exist_ok=True)
    paths.settings.write_text(
        "[dest:default]\npath = E:\\Downloads\nlayout = creator\n",
        encoding="utf-8",
    )

    save_custom_destination(
        paths.settings, "music", "E:\\Music", layout="flat"
    )
    assert Settings.load(paths).destinations["music"].layout == "flat"

    save_custom_destination(paths.settings, "music", "E:\\Audio")
    settings = Settings.load(paths)
    assert settings.destinations["music"].path == Path("E:\\Audio")
    assert settings.destinations["music"].layout == "flat"

    save_custom_destination(
        paths.settings, "music", "E:\\Audio", layout="creator"
    )
    assert Settings.load(paths).destinations["music"].layout == "creator"


def test_startup_switches_default_on_and_read_config(tmp_path):
    settings = Settings.load(Paths(tmp_path))
    assert settings.check_engine_updates == "on"
    assert settings.clipboard_monitor == "on"
    assert settings.max_per_site == 0

    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "dredge.conf").write_text(
        "check_engine_updates = off\nclipboard_monitor = off\n"
        "max_per_site = 4\n",
        encoding="utf-8",
    )
    settings = Settings.load(Paths(tmp_path))
    assert settings.check_engine_updates == "off"
    assert settings.clipboard_monitor == "off"
    assert settings.max_per_site == 4

    # the old toggle form still reads (on -> 1, off -> 0)
    (tmp_path / "config" / "dredge.conf").write_text(
        "one_per_site = on\n", encoding="utf-8"
    )
    assert Settings.load(Paths(tmp_path)).max_per_site == 1


def test_defaults_match_the_legacy_script(tmp_path):
    settings = Settings.load(Paths(tmp_path))
    assert settings.max_downloads == 4
    assert settings.idle_seconds == 3
    assert settings.progress_every_seconds == 15
    assert settings.cookies_browser == "floorp"
    assert settings.dest_default == Path("E:/Downloads")
    assert settings.dest_flat == Path("E:/Downloads/misc")


def test_conf_file_overrides_defaults(tmp_path):
    absolute = Path(tmp_path.anchor) / "misc"
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "dredge.conf").write_text(
        "# machine-specific values\nmax-downloads = 7\ntpl_flat = %(id)s.%(ext)s\n"
        f"dest_flat = {absolute}\nunknown = ignored\n",
        encoding="utf-8",
    )
    settings = Settings.load(Paths(tmp_path))
    assert settings.max_downloads == 7
    assert settings.tpl_flat == "%(id)s.%(ext)s"
    assert settings.dest_flat == absolute


def test_command_line_overrides_the_file(tmp_path):
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "dredge.conf").write_text("max_downloads = 7\n", encoding="utf-8")
    settings = Settings.load(Paths(tmp_path), max_downloads=2)
    assert settings.max_downloads == 2


def test_a_relative_destination_resolves_against_the_root(tmp_path):
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "dredge.conf").write_text("dest_default = media\n", encoding="utf-8")
    settings = Settings.load(Paths(tmp_path))
    assert settings.dest_default == tmp_path / "media"


def test_gallery_runtime_config_is_regenerated(tmp_path):
    paths = Paths(tmp_path)
    settings = Settings.load(paths)
    write_gallery_runtime(paths, settings)
    text = paths.gallery_runtime.read_text(encoding="utf-8")
    assert '"keywords-default": ""' in text
    assert settings.gdl_dir in text


def test_paths_are_relative_to_the_root(tmp_path):
    paths = Paths(tmp_path)
    assert paths.queue == tmp_path / "data" / "queue.txt"
    assert paths.lane_log(2) == tmp_path / "logs" / "lane2.log"
    assert paths.staged_queue == tmp_path / "data" / "state" / "queue-requeue.txt"


def test_named_destinations_from_sections(tmp_path):
    videos = tmp_path / "Videos"
    flat = tmp_path / "Flat"
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "dredge.conf").write_text(
        f"[dest:videos]\npath = {videos}\nlayout = creator\n"
        f"[dest:flat]\npath = {flat}\nlayout = flat\ntpl = %(id)s.%(ext)s\n"
        "destination_default = videos\n",
        encoding="utf-8",
    )
    settings = Settings.load(Paths(tmp_path))

    assert set(settings.destinations) == {"videos", "flat"}
    assert settings.default_dest == "videos"
    assert settings.destinations["flat"].path == flat
    assert settings.destinations["flat"].layout == "flat"
    assert settings.destinations["flat"].tpl == "%(id)s.%(ext)s"

