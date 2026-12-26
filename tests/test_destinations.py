import sys
from dataclasses import replace
from pathlib import Path

import pytest

from dredge import destinations
from dredge.config import Destination, Paths, Settings
from dredge.destinations import (
    destination_for,
    destination_override,
    filehost_folder,
    is_mega_folder_link,
    mega_folder_dir,
    mega_folder_name,
    mega_folder_path,
    mega_link_parts,
    mega_listing_entries,
)
from dredge.sites import MirrorTable, SiteRule, parse_rule
from dredge.urls import Knowledge

FILEHOSTS = ("mega.nz", "mediafire.com")


def knowledge() -> Knowledge:
    return Knowledge(
        rules={
            "mega.nz": parse_rule("mega.nz"),
        },
        global_rule=SiteRule(host="*"),
        mirrors=MirrorTable(),
    )


def settings_with(destinations=None, default="default"):
    return Settings(
        root=Path("."),
        destinations=destinations or {
            "default": Destination("default", Path("Z:/Downloads")),
            "flat": Destination("flat", Path("Z:/misc"), "flat"),
        },
        default_dest=default,
    )


def test_a_site_rule_chooses_a_named_destination():
    rules = {"example.com": parse_rule("example.com dest=flat")}
    knowledge_ = Knowledge(rules=rules, global_rule=SiteRule(host="*"), mirrors=MirrorTable())
    target = destination_for("https://example.com/x", knowledge_, settings_with())
    assert (target.name, target.layout) == ("flat", "flat")


def test_an_unknown_destination_falls_back_to_the_default():
    rules = {"example.com": parse_rule("example.com dest=nope")}
    knowledge_ = Knowledge(rules=rules, global_rule=SiteRule(host="*"), mirrors=MirrorTable())
    target = destination_for("https://example.com/x", knowledge_, settings_with())
    assert target.name == "default"


def test_folder_link_uses_the_collection_name():
    url = "https://www.mediafire.com/folder/abcd1234/My_Stuff"
    assert filehost_folder(url, knowledge(), FILEHOSTS) == "My_Stuff"


def test_single_file_link_has_no_folder():
    url = "https://www.mediafire.com/file/abc123/file.zip"
    assert filehost_folder(url, knowledge(), FILEHOSTS) == ""


def test_a_host_outside_filehosts_is_not_routed():
    assert filehost_folder("https://example.com/folder/abcd/Name", knowledge(), FILEHOSTS) == ""


def test_folder_rule_in_sites_txt_wins():
    knowledge_ = Knowledge(
        rules={"mediafire.com": parse_rule("mediafire.com folder=/folder/[^/]+/([^/?#]+)")},
        global_rule=SiteRule(host="*"),
        mirrors=MirrorTable(),
    )
    url = "https://www.mediafire.com/folder/abcd1234/Some%20Name"
    assert filehost_folder(url, knowledge_, FILEHOSTS) == "Some Name"


def test_folder_rule_that_does_not_match_means_single_file():
    knowledge_ = Knowledge(
        rules={"mediafire.com": parse_rule("mediafire.com folder=/folder/[^/]+/([^/?#]+)")},
        global_rule=SiteRule(host="*"),
        mirrors=MirrorTable(),
    )
    url = "https://www.mediafire.com/file/abc123/file.zip"
    assert filehost_folder(url, knowledge_, FILEHOSTS) == ""


def test_a_mega_folder_is_left_to_megatools_default():
    url = "https://mega.nz/folder/AbCdEf12#KeyPart"
    assert filehost_folder(url, knowledge(), FILEHOSTS) == ""


MEGA_KEY = "0123456789abcdefghijkl"


def test_mega_listing_reads_the_root_folder_name_and_handle():
    text = (
        "NOTICE: Using the configuration in ./mega.ini\n"
        f"https://mega.nz/folder/AbCdEf12#{MEGA_KEY} who is she/\n"
        f"https://mega.nz/folder/AbCdEf12#{MEGA_KEY}/folder/Sub12345 Extras/\n"
        f"https://mega.nz/folder/AbCdEf12#{MEGA_KEY}/file/JoMmDbwD "
        "who is she/clip.mp4\n"
    )
    assert mega_folder_name(text) == ("who is she", "AbCdEf12")


def test_mega_listing_uses_the_selected_subfolder_and_handle():
    text = (
        f"https://mega.nz/folder/AbCdEf12#{MEGA_KEY}/folder/Sub12345 Extras/\n"
        f"https://mega.nz/folder/AbCdEf12#{MEGA_KEY}/file/JoMmDbwD Extras/a.png\n"
    )
    assert mega_folder_name(text) == ("Extras", "Sub12345")


def test_mega_folder_path_goes_inside_the_queue_destination(tmp_path):
    base = tmp_path / "dest"
    folder = "who is she [AbCdEf12]"

    assert mega_folder_path(base / "Hurry-Workshop" / "176199106", base,
                            "who is she", "AbCdEf12") == (
        base / "Hurry-Workshop" / "176199106" / folder
    )
    assert mega_folder_path(base / "Ademar440", base,
                            "who is she", "AbCdEf12") == (
        base / "Ademar440" / folder
    )
    assert mega_folder_path(base, base, "who is she", "AbCdEf12") == base / folder
    explicit = tmp_path / "Elsewhere"
    assert mega_folder_path(explicit, base, "who is she", "AbCdEf12") == (
        explicit / folder
    )


def test_mega_folder_path_appends_a_subpath_and_does_not_duplicate_it(tmp_path):
    base = tmp_path / "dest"
    full = base / "Hurry-Workshop" / "who is she [AbCdEf12]" / "2022_04"

    assert mega_folder_path(
        base / "Hurry-Workshop", base, "who is she", "AbCdEf12", "2022_04"
    ) == full
    assert mega_folder_path(full, base, "who is she", "AbCdEf12", "2022_04/") == full
    assert mega_folder_path(
        full, base, "who is she", "AbCdEf12", "2022_04/nested/2023_01"
    ) == full / "nested" / "2023_01"


def test_mega_folder_name_is_windows_safe_and_refuses_empty(tmp_path):
    assert mega_folder_dir("A/B: C?", "AbCdEf12") == "A_B_ C_ [AbCdEf12]"
    assert mega_folder_dir("CON", "AbCdEf12") == "_CON [AbCdEf12]"
    assert mega_folder_dir("..", "AbCdEf12") == ""
    assert mega_folder_path(tmp_path, None, "..", "AbCdEf12") is None


def test_mega_folder_link_detection_needs_the_full_folder_key():
    url = f"https://mega.nz/folder/AbCdEf12#{MEGA_KEY}"
    assert is_mega_folder_link(url)
    assert is_mega_folder_link(
        f"https://mega.co.nz/#F!AbCdEf12!{MEGA_KEY}"
    )
    assert is_mega_folder_link(f"{url}/folder/Sub12345")
    assert not is_mega_folder_link("https://mega.nz/file/AbCdEf12#short")
    assert not is_mega_folder_link(f"{url}/file/JoMmDbwD")
    assert mega_link_parts(f"{url}/folder/Sub12345") == (
        "AbCdEf12", MEGA_KEY, "folder", "Sub12345"
    )
    assert mega_link_parts(f"{url}/file/JoMmDbwD") == (
        "AbCdEf12", MEGA_KEY, "file", "JoMmDbwD"
    )
    assert mega_link_parts("https://mega.nz/file/JoMmDbwD#short") is None


def test_mega_listing_entries_read_links_and_paths_with_spaces():
    text = (
        "NOTICE: Using the configuration in ./mega.ini\n"
        f"https://mega.nz/folder/AbCdEf12#{MEGA_KEY} who is she/\n"
        f"https://mega.nz/folder/AbCdEf12#{MEGA_KEY}/file/JoMmDbwD "
        "who is she/clip name.mp4\n"
    )
    assert mega_listing_entries(text) == [
        (f"https://mega.nz/folder/AbCdEf12#{MEGA_KEY}", "who is she/"),
        (f"https://mega.nz/folder/AbCdEf12#{MEGA_KEY}/file/JoMmDbwD",
         "who is she/clip name.mp4"),
    ]


def test_path_traversal_in_a_folder_name_is_neutralised():
    url = "https://www.mediafire.com/folder/abcd1234/..%2F..%2Fetc"
    name = filehost_folder(url, knowledge(), FILEHOSTS)
    assert Path(name).name == name


def test_a_plain_name_becomes_a_folder_under_the_destination(tmp_path):
    assert destination_override("Some Author", tmp_path) == tmp_path / "Some Author"
    assert destination_override("  Some Author  ", tmp_path) == tmp_path / "Some Author"


def test_a_relative_subpath_keeps_its_segments(tmp_path):
    expected = tmp_path / "bluethebone" / "38549292"

    assert destination_override("bluethebone\\38549292", tmp_path) == expected
    assert destination_override("bluethebone/38549292", tmp_path) == expected
    assert destination_override("bluethebone\\38549292\\", tmp_path) == expected


def test_a_relative_subpath_matches_the_absolute_form(tmp_path):
    absolute = tmp_path / "bluethebone" / "38549292"

    assert destination_override(str(absolute), tmp_path) == absolute
    assert destination_override("bluethebone\\38549292", tmp_path) == absolute


def test_a_segment_is_cleaned_but_the_path_is_kept(tmp_path):
    assert destination_override("author\\a:b", tmp_path) == tmp_path / "author" / "a_b"


def test_a_path_cannot_climb_out(tmp_path):
    assert destination_override("..", tmp_path) is None
    assert destination_override("author\\..\\..\\etc", tmp_path) is None


def test_an_absolute_path_is_used_as_it_is(tmp_path):
    target = tmp_path / "Elsewhere"
    assert destination_override(str(target), tmp_path) == target


def test_an_empty_or_dot_destination_is_none(tmp_path):
    assert destination_override("", tmp_path) is None
    assert destination_override("   ", tmp_path) is None
    assert destination_override(".", tmp_path) is None
    assert destination_override("..", tmp_path) is None


def test_a_url_in_the_tab_slot_is_not_a_destination(tmp_path):
    """A copied two-column row can put the URL in the destination slot.

    Taken literally it becomes <dest>/https_/n.sfw.video/video/<id>/<slug>/,
    which buries the files in nested folders that spell out the address.
    """
    assert destination_override(
        "https://n.sfw.video/video/281/sakamata-chloe-hakui-koyori-mesmerizer",
        tmp_path,
    ) is None
    assert destination_override("http://example.com/gallery", tmp_path) is None
    # a folder that merely mentions a URL is still a folder
    assert destination_override("https_copy", tmp_path) == tmp_path / "https_copy"


def fallback_settings(tmp_path, **overrides):
    settings = Settings.load(Paths(tmp_path))
    values = {
        "destinations": {
            "default": Destination("default", Path("Z:/Downloads")),
            "flat": Destination("flat", Path("Z:/misc"), "flat"),
            "music": Destination("music", Path("Y:/Music")),
        },
        "default_dest": "default",
        "dest_default": Path("Z:/Downloads"),
        "dest_flat": Path("Z:/misc"),
        "dest_fallback": ("D:", "G:"),
        "dest_fallback_below_gb": 20,
        **overrides,
    }
    return replace(settings, **values)


@pytest.mark.skipif(sys.platform != "win32", reason="drive letters are a Windows concept")
def test_fallback_moves_both_roots_when_the_primary_is_gone(tmp_path, monkeypatch):
    settings = fallback_settings(tmp_path)
    free = {"Z": -1.0, "D": 100.0, "G": 500.0}
    monkeypatch.setattr(destinations, "free_gb", lambda p: free[str(p)[0]])

    out = destinations.apply_fallback(settings)

    assert out.destinations["default"].path == Path("D:/Downloads")
    assert out.destinations["flat"].path == Path("D:/misc")
    assert out.destinations["music"].path == Path("Y:/Music")
    assert "not mounted" in out.fallback_note


@pytest.mark.skipif(sys.platform != "win32", reason="drive letters are a Windows concept")
def test_a_full_primary_moves_to_the_first_drive_above_the_bar(tmp_path, monkeypatch):
    settings = fallback_settings(tmp_path)
    free = {"Z": 5.0, "D": 10.0, "G": 500.0}
    monkeypatch.setattr(destinations, "free_gb", lambda p: free[str(p)[0]])

    out = destinations.apply_fallback(settings)

    assert out.destinations["flat"].path == Path("G:/misc")


@pytest.mark.skipif(sys.platform != "win32", reason="drive letters are a Windows concept")
def test_nothing_changes_when_the_primary_has_room(tmp_path, monkeypatch):
    settings = fallback_settings(tmp_path)
    monkeypatch.setattr(destinations, "free_gb", lambda p: 500.0)

    assert destinations.apply_fallback(settings) == settings
