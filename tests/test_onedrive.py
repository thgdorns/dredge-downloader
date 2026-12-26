"""The built-in OneDrive engine: Badger share API, folder tree and paths."""

import sys

from dredge import onedrive


def test_share_url_is_base64url_encoded_without_padding():
    encoded = onedrive.encode_share_url("https://1drv.ms/f/c/abc?e=xyz")
    assert "=" not in encoded
    assert "/" not in encoded and "+" not in encoded
    assert encoded


def test_safe_component_strips_path_separators_and_dots():
    assert onedrive.safe_component('a/b:c*?"<>|') == "a_b_c______"
    assert onedrive.safe_component("  name. ") == "name"
    assert onedrive.safe_component("..") == "unnamed"


def test_folder_listing_walks_nested_folders(monkeypatch):
    encoded = "enc"
    root = {"id": "drv!root", "name": "Preview", "folder": {}}
    children = {
        None: [
            {"name": "Movies", "id": "drv!movies", "folder": {}},
            {"name": "root.mp4", "id": "drv!r", "size": 3,
             "@content.downloadUrl": "https://dl/root"},
        ],
        "drv!movies": [
            {"name": "Sub", "id": "drv!sub", "folder": {}},
            {"name": "clip.mp4", "id": "drv!c", "size": 4,
             "@content.downloadUrl": "https://dl/clip"},
        ],
        "drv!sub": [
            {"name": "deep.mp4", "id": "drv!d", "size": 5,
             "@content.downloadUrl": "https://dl/deep"},
        ],
    }
    calls = []

    def fake_children(token, share_encoded, drive_id, item_id=None):
        calls.append((token, share_encoded, drive_id, item_id))
        return children[item_id]

    monkeypatch.setattr(onedrive, "_children", fake_children)
    files = onedrive.list_folder("TOKEN", encoded, root)

    assert [rel for rel, _ in files] == [
        "Movies/clip.mp4",
        "Movies/Sub/deep.mp4",
        "root.mp4",
    ]
    assert all(call[2] == "drv" for call in calls)


def test_cli_list_only_reports_files(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(onedrive, "_token", lambda: "TOKEN")
    monkeypatch.setattr(
        onedrive, "resolve_share",
        lambda token, url: ("enc", {"id": "drv!root", "name": "Preview", "folder": {}}),
    )
    monkeypatch.setattr(
        onedrive, "list_folder",
        lambda token, encoded, root: [
            ("(ALL)Griseo/clip.mp4", {"size": 10}),
            ("root.jpg", {"size": 3}),
        ],
    )

    rc = onedrive.main(["--url", "https://1drv.ms/f/x", "--dest", str(tmp_path), "--list-only"])

    assert rc == 0
    output = capsys.readouterr().out
    assert "[onedrive] Preview: 2 file(s)" in output
    assert "[onedrive] file (ALL)Griseo/clip.mp4 10" in output


def test_cli_folder_download_writes_under_the_folder_name(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(onedrive, "_token", lambda: "TOKEN")
    monkeypatch.setattr(onedrive.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(
        onedrive, "resolve_share",
        lambda token, url: ("enc", {"id": "drv!root", "name": "Preview", "folder": {}}),
    )
    monkeypatch.setattr(
        onedrive, "list_folder",
        lambda token, encoded, root: [
            ("Sub/clip.mp4", {"size": 10, "@content.downloadUrl": "https://dl/clip"}),
        ],
    )
    targets = []

    def fake_download(token, drive_id, item, target, *, announce=True):
        targets.append(target)
        return True

    monkeypatch.setattr(onedrive, "_download_file", fake_download)

    rc = onedrive.main(["--url", "https://1drv.ms/f/x", "--dest", str(tmp_path)])

    assert rc == 0
    assert targets == [tmp_path / "Preview" / "Sub" / "clip.mp4"]
    output = capsys.readouterr().out
    assert f"To: {tmp_path / 'Preview'}\\" in output
    assert "[onedrive] saved Sub/clip.mp4" in output


def test_engines_discovery_includes_the_builtin_onedrive_engine(tmp_path):
    from dredge.config import Paths, Settings
    from dredge.engines import Engines

    engines = Engines.discover(Settings.load(Paths(tmp_path)))
    assert engines.onedrive == sys.executable
    assert engines.for_rule("onedrive") == sys.executable
