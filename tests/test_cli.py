import io
import json
import zipfile
from pathlib import Path

from dredge import __version__, cli, records
from dredge.cli import build_parser, sort_records
from dredge.config import Paths, Settings


def test_legacy_flags_are_accepted():
    args = build_parser().parse_args(
        ["--once", "--dry-run", "--retry-failed", "--max-downloads", "6", "--root", "."]
    )
    assert args.once and args.dry_run and args.retry_failed
    assert args.max_downloads == 6
    assert args.root == "."


def test_worker_flags():
    args = build_parser().parse_args(
        ["--worker", "--url", "https://example.com/a", "--dest", "out",
         "--lane-log", "l.log", "--result", "r.txt", "--archive", "a.tsv"]
    )
    assert args.worker
    assert args.url == "https://example.com/a"
    assert args.archive == "a.tsv"


def test_refresh_takes_one_or_more_post_urls():
    args = build_parser().parse_args(
        ["--refresh", "https://example.com/post/1",
         "--refresh", "https://example.com/post/2"]
    )

    assert args.refresh == [
        "https://example.com/post/1",
        "https://example.com/post/2",
    ]


def test_console_replaces_unencodable_filenames(monkeypatch):
    class Stream:
        def __init__(self):
            self.options = {}

        def reconfigure(self, **kwargs):
            self.options.update(kwargs)

    out, err = Stream(), Stream()
    monkeypatch.setattr(cli.sys, "stdout", out)
    monkeypatch.setattr(cli.sys, "stderr", err)

    cli._safe_console()

    assert out.options == {"errors": "replace"}
    assert err.options == {"errors": "replace"}


def test_version_is_reported():
    assert __version__


def test_startup_sorts_the_record_lists(tmp_path):
    paths = Paths(tmp_path)
    paths.ensure()
    records.write_lines(paths.queue, ["https://b", "https://a"])
    records.write_lines(paths.fail, ["https://d", "https://c"])
    records.write_lines(paths.offline, ["https://f", "https://e"])
    paths.skip.write_text(
        "# keep this\n\nhttps://z\nhttps://A\n", encoding="utf-8"
    )

    sort_records(paths)

    assert records.read_lines(paths.queue) == ["https://a", "https://b"]
    assert records.read_lines(paths.fail) == ["https://c", "https://d"]
    assert records.read_lines(paths.offline) == ["https://e", "https://f"]
    assert records.read_lines(paths.skip) == ["https://A", "https://z"]
    assert paths.skip.read_bytes().startswith(b"# keep this\r\n")


def test_startup_sort_puts_a_destination_before_its_plain_duplicate(tmp_path):
    paths = Paths(tmp_path)
    paths.ensure()
    records.write_lines(
        paths.queue, ["https://x/a", "https://x/a\tHurry-Workshop"]
    )

    sort_records(paths)

    assert records.read_lines(paths.queue) == [
        "https://x/a\tHurry-Workshop",
        "https://x/a",
    ]


def _link(url: str) -> str:
    return f"\x1b]8;;{url}\x1b\\{url}\x1b]8;;\x1b\\"


def test_an_engine_update_prints_a_clickable_changelog_link(
    tmp_path, monkeypatch, capsys
):
    paths = Paths(tmp_path)
    paths.ensure()
    versions = {
        "yt-dlp": ["2026.01.01", "2026.02.02"],
        "gallery-dl": ["1.30.0", "1.30.0"],
    }
    updates: list[list[str]] = []

    def fake_run(args, *, cwd=None, sink=None, timeout=None, stop_on=None):
        name = Path(str(args[0])).stem
        if "--version" in args:
            return 0, versions[name].pop(0) + "\n"
        updates.append(list(args))
        return 0, ""

    monkeypatch.setattr(cli, "run", fake_run)
    monkeypatch.setattr(cli.paint, "enabled", lambda: True)

    cli.update_engines(paths, cli.Engines(yt="yt-dlp", gdl="gallery-dl"))
    out = capsys.readouterr().out

    assert [update[0] for update in updates] == ["yt-dlp", "gallery-dl"]
    assert "yt-dlp 2026.01.01 -> 2026.02.02" in out
    assert _link("https://github.com/yt-dlp/yt-dlp/releases") in out


def _zip_bytes(top: str, files: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(top + "/", b"")
        for name, data in files.items():
            archive.writestr(f"{top}/{name}", data)
    return buffer.getvalue()


def test_a_megatools_update_replaces_the_old_version(tmp_path, monkeypatch, capsys):
    paths = Paths(tmp_path)
    paths.ensure()
    root = tmp_path / "megatools"
    old = root / "megatools-1.11.5.20250706-win64" / "megatools.exe"
    old.parent.mkdir(parents=True)
    old.write_bytes(b"old")
    payload = _zip_bytes(
        "megatools-1.12.3.20261204-win64",
        {"megatools.exe": b"new", "ca-certificates.crt": b"ca"},
    )

    def fake_http(url, *, timeout=30.0, headers=None):
        if url == cli.MEGATOOLS_LATEST:
            return b"megatools-1.12.3.20261204\n"
        if url.endswith("-win64.zip"):
            return payload
        raise AssertionError(url)

    def fake_run(args, *, cwd=None, sink=None, timeout=None, stop_on=None):
        exe = str(args[0])
        if exe.endswith("megatools.exe"):
            version = "1.12.3" if Path(exe).read_bytes() == b"new" else "1.11.5"
            return 0, f"megatools {version} - command line tools for Mega.nz\n"
        return 0, ""

    monkeypatch.setattr(cli, "_http_get", fake_http)
    monkeypatch.setattr(cli, "run", fake_run)
    monkeypatch.setattr(cli.paint, "enabled", lambda: True)
    monkeypatch.setattr(cli.sys, "platform", "win32")
    monkeypatch.setattr(cli, "_update_winget_tools", lambda _paths: None)

    updated = cli.update_engines(
        paths, cli.Engines(megadl=str(old)),
        Settings(root=tmp_path, megatools=str(root)),
    )
    out = capsys.readouterr().out

    new_exe = root / "megatools-1.12.3.20261204-win64" / "megatools.exe"
    assert updated.megadl == str(new_exe)
    assert new_exe.read_bytes() == b"new"
    assert not old.parent.exists()
    assert _link(cli.ENGINE_CHANGELOG["megatools"]) in out


def test_a_mediafire_update_replaces_the_old_binary(tmp_path, monkeypatch, capsys):
    paths = Paths(tmp_path)
    paths.ensure()
    root = tmp_path / "mediafire_rs"
    old = root / "mdrs-windows-x64" / "mdrs.exe"
    old.parent.mkdir(parents=True)
    old.write_bytes(b"old")
    payload = _zip_bytes("mdrs-windows-x64", {"mdrs.exe": b"new"})
    release = json.dumps({
        "tag_name": "v0.2.3",
        "assets": [{
            "name": "mdrs-windows-x64.zip",
            "browser_download_url": "https://example.invalid/mdrs.zip",
        }],
    }).encode()

    def fake_http(url, *, timeout=30.0, headers=None):
        if url == cli.MDRS_RELEASE_API:
            return release
        if url == "https://example.invalid/mdrs.zip":
            return payload
        raise AssertionError(url)

    def fake_run(args, *, cwd=None, sink=None, timeout=None, stop_on=None):
        exe = str(args[0])
        if exe.endswith("mdrs.exe"):
            version = "0.2.3" if Path(exe).read_bytes() == b"new" else "0.2.2"
            return 0, f"mediafire_rs {version}\n"
        return 0, ""

    monkeypatch.setattr(cli, "_http_get", fake_http)
    monkeypatch.setattr(cli, "run", fake_run)
    monkeypatch.setattr(cli.paint, "enabled", lambda: True)
    monkeypatch.setattr(cli.sys, "platform", "win32")
    monkeypatch.setattr(cli, "_update_winget_tools", lambda _paths: None)

    updated = cli.update_engines(
        paths, cli.Engines(mdrs=str(old)),
        Settings(root=tmp_path, mediafire=str(root)),
    )
    out = capsys.readouterr().out

    assert updated.mdrs == str(old)
    assert old.read_bytes() == b"new"
    assert _link(cli.ENGINE_CHANGELOG["mediafire_rs"]) in out


def test_a_gdown_update_runs_pip_and_announces(tmp_path, monkeypatch, capsys):
    paths = Paths(tmp_path)
    paths.ensure()
    state = {"version": "6.5.1"}
    calls: list[list[str]] = []

    def fake_http(url, *, timeout=30.0, headers=None):
        if url == cli.GDOWN_PYPI_API:
            return json.dumps({"info": {"version": "7.0.0"}}).encode()
        raise AssertionError(url)

    def fake_run(args, *, cwd=None, sink=None, timeout=None, stop_on=None):
        calls.append(list(args))
        if str(args[0]).endswith("gdown") and "--version" in args:
            return 0, f"gdown {state['version']} at C:\\Python\\site-packages\n"
        if "-m" in args and "pip" in args:
            state["version"] = "7.0.0"
            return 0, ""
        return 0, ""

    monkeypatch.setattr(cli, "_http_get", fake_http)
    monkeypatch.setattr(cli, "run", fake_run)
    monkeypatch.setattr(cli.paint, "enabled", lambda: True)

    updated = cli.update_engines(paths, cli.Engines(gdown="gdown"))
    out = capsys.readouterr().out

    assert updated.gdown == "gdown"
    assert any("-m" in call and "pip" in call and call[-1] == "gdown" for call in calls)
    assert _link(cli.ENGINE_CHANGELOG["gdown"]) in out


def test_winget_updates_user_scope_ffmpeg_but_skips_elevated_node(
    tmp_path, monkeypatch, capsys
):
    paths = Paths(tmp_path)
    paths.ensure()
    monkeypatch.setattr(cli.sys, "platform", "win32")
    monkeypatch.setattr(cli, "_is_admin", lambda: False)
    monkeypatch.setattr(
        cli.shutil, "which", lambda name: "winget" if name == "winget" else None
    )
    exes = {
        "ffmpeg.exe": r"C:\Users\me\AppData\Local\WinGet\Links\ffmpeg.exe",
        "node.exe": r"C:\Program Files\nodejs\node.exe",
    }
    monkeypatch.setattr(cli, "resolve_engine", lambda name, override="": exes.get(name))
    monkeypatch.setattr(
        cli, "_needs_elevation", lambda exe: "Program Files" in exe
    )
    versions = {"ffmpeg": "9.0.2"}
    calls: list[list[str]] = []

    def fake_run(args, *, cwd=None, sink=None, timeout=None, stop_on=None):
        calls.append(list(args))
        if str(args[0]).endswith("ffmpeg.exe"):
            return 0, f"ffmpeg version {versions['ffmpeg']}-full_build\n"
        if isinstance(args[0], str) and args[0] == "winget":
            versions["ffmpeg"] = "9.1"
            return 0, ""
        return 0, ""

    monkeypatch.setattr(cli, "run", fake_run)
    monkeypatch.setattr(cli.paint, "enabled", lambda: True)

    cli._update_winget_tools(paths)
    out = capsys.readouterr().out

    winget_calls = [call for call in calls if call and call[0] == "winget"]
    assert len(winget_calls) == 1
    assert "Gyan.FFmpeg" in winget_calls[0]
    assert _link(cli.ENGINE_CHANGELOG["ffmpeg"]) in out


def test_an_unchanged_engine_prints_nothing(tmp_path, monkeypatch, capsys):
    paths = Paths(tmp_path)
    paths.ensure()

    def fake_run(args, *, cwd=None, sink=None, timeout=None, stop_on=None):
        return 0, "1.30.0\n"

    monkeypatch.setattr(cli, "run", fake_run)
    monkeypatch.setattr(cli.paint, "enabled", lambda: True)

    cli.update_engines(paths, cli.Engines(yt="yt-dlp", gdl="gallery-dl"))

    assert "changelog" not in capsys.readouterr().out


def test_a_staged_copy_names_the_url():
    url = "https://pawchive.pw/patreon/user/207417458/post/176508105#?page=243"

    assert cli._stage_message([url]) == f"{url} added to clipboard.txt."


def test_a_staged_line_keeps_only_its_url():
    assert cli._stage_message(["https://example.com/a\tRicerice"]) == (
        "https://example.com/a added to clipboard.txt."
    )


def test_a_staged_batch_reports_the_count():
    assert cli._stage_message(
        ["https://example.com/a", "https://example.com/b"]
    ) == "2 URL(s) added to clipboard.txt."