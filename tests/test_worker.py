import json
import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import dredge.worker as worker_module
from dredge import records
from dredge.config import Paths, Settings
from dredge.engines import Engines
from dredge.sites import MirrorTable, SiteRule, parse_rule
from dredge.urls import Knowledge
from dredge.worker import (
    Worker,
    _existing_file_conflicts,
    _no_formats_extractor,
    gallery_key,
    gp_peak_until,
)
from dredge.worker_workarounds import peak_ends


def knowledge(rule: SiteRule | None = None) -> Knowledge:
    rules = {rule.host: rule} if rule else {}
    return Knowledge(rules=rules, global_rule=SiteRule(host="*"), mirrors=MirrorTable())


def make_runner(behaviour: dict[str, dict]):
    """Fake engine call: writes the "downloaded" files and the manifest."""

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None, watch=None):
        engine = "gdl" if Path(str(args[0])).stem.lower() in ("gdl", "gallery-dl") else "yt"
        spec = behaviour.get(engine, {})
        if "--dump-json" in args:
            text = spec.get("dump", spec.get("text", ""))
            if sink and text:
                for line in text.splitlines():
                    sink(line)
            return spec.get("dump_rc", 0), text
        dest = None
        for flag in ("-d", "-D", "-P"):
            if flag in args:
                dest = Path(args[args.index(flag) + 1])
                break
        manifest = None
        for index, arg in enumerate(args):
            if arg in ("--Print-to-file", "--print-to-file") and index + 2 < len(args):
                template = str(args[index + 1])
                # after_move:filepath / after:{_path} is the "what was written"
                # manifest; before_dl/prepare-after is the lane's target path and
                # after_move:extractor belongs to the extractor file
                if template.startswith(("after_move:filepath", "after:{_path}")):
                    manifest = Path(args[index + 2])
        names = spec.get("files") or ([spec["file"]] if spec.get("file") else [])
        contents = spec.get("contents") or {}
        saved: list[str] = []
        if dest:
            dest.mkdir(parents=True, exist_ok=True)
            for name in names:
                path = dest / name
                path.parent.mkdir(parents=True, exist_ok=True)
                if name in contents:
                    path.write_text(contents[name], encoding="utf-8")
                else:
                    path.write_bytes(b"x" * spec.get("size", 200_000))
                saved.append(str(path))
            # A sidecar is written next to the media but is not part of the
            # download manifest, exactly as the engines report it.
            for name, body in contents.items():
                if name in names:
                    continue
                path = dest / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(body, encoding="utf-8")
        if manifest and saved:
            manifest.parent.mkdir(parents=True, exist_ok=True)
            manifest.write_text("\n".join(saved), encoding="utf-8")
        extractor_file = None
        for index, arg in enumerate(args):
            if (arg in ("--Print-to-file", "--print-to-file") and index + 2 < len(args)
                    and str(args[index + 1]).endswith("extractor")):
                extractor_file = Path(args[index + 2])
        if extractor_file and spec.get("extractor"):
            extractor_file.parent.mkdir(parents=True, exist_ok=True)
            extractor_file.write_text(spec["extractor"], encoding="utf-8")
        text = spec.get("text", "")
        if sink and text:
            for line in text.splitlines():
                sink(line)
        return spec.get("rc", 1), text

    return fake


def run(tmp_path, monkeypatch, behaviour, rule=None, url="https://example.com/post/1",
        strict: bool | None = None, **setting_overrides):
    paths = Paths(tmp_path)
    settings = Settings.load(
        paths, dest_default=tmp_path / "dest", dry_run=False, **setting_overrides
    )
    monkeypatch.setattr(worker_module, "run", make_runner(behaviour))
    worker = Worker(paths, settings, Engines(yt="yt-dlp", gdl="gallery-dl"),
                    knowledge(rule), strict_generic=strict)
    verdict = worker.download(
        url,
        dest=tmp_path / "dest",
        lane_log=tmp_path / "lane1.log",
        result=tmp_path / "lane1.result",
        archive=tmp_path / "lane1.archive",
    )
    return verdict, tmp_path


def test_a_preview_only_post_is_offline_without_fetching_the_text(
    tmp_path, monkeypatch
):
    """Only previews and no incomplete-import warning: the full files are gone.

    gallery-dl skips every file, exits 0 and never mentions a pending import, so
    the archive considers the post complete. Nothing can fetch the originals, so
    the post is dead - like a kemono post whose file URLs answer 404. No text
    sidecar is written: the description postprocessor was abandoned.
    """
    behaviour = {"gdl": {
        "rc": 0,
        "text": "[pawchive][info] 1: Skipping abc.jpg ('preview only')",
        "files": [],
    }}

    verdict, root = run(
        tmp_path, monkeypatch, behaviour, url="https://example.com/post/1"
    )

    assert verdict == "OFFLINE"
    assert not list((root / "dest").rglob("*.description"))
    assert not list((root / "dest").rglob("info.json"))


def test_a_missing_gallery_dl_token_asks_the_pass_to_authorize(tmp_path, monkeypatch):
    """A pinned gallery-dl site without a token hands the login to the pass.

    gallery-dl is the only engine that can fetch pixiv, so a token-less run
    must not look like a dead link: the worker reports AUTH and the pass runs
    ``gallery-dl oauth:<site>`` once, then retries.
    """
    verdict, _ = run(
        tmp_path, monkeypatch,
        {"gdl": {"rc": 1, "text": "[pixiv][error] AuthenticationError: "
                                 "'refresh-token' required."}},
        rule=parse_rule("pixiv.net engine=gdl oauth=pixiv"),
        url="https://www.pixiv.net/artworks/1",
    )

    assert verdict == "AUTH|pixiv"


def test_a_missing_token_without_an_oauth_rule_is_a_plain_failure(
    tmp_path, monkeypatch
):
    verdict, _ = run(
        tmp_path, monkeypatch,
        {"gdl": {"rc": 1, "text": "[pixiv][error] AuthenticationError: "
                                 "'refresh-token' required."}},
        rule=parse_rule("pixiv.net engine=gdl"),
        url="https://www.pixiv.net/artworks/1",
    )

    assert verdict == "FAILED"


def test_an_incomplete_mega_folder_link_is_parked(tmp_path, monkeypatch):
    """megatools refuses a folder link with no #key before asking MEGA anything.

    Nothing can be said about the folder then - not even whether it exists - so
    the link is parked (later.txt), not failed: the same folder with its key is
    the same archive key and stays fetchable.
    """
    rule = parse_rule('mega.nz engine=megadl')
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / 'dest', dry_run=False)

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None, watch=None):
        return 0, (
            "WARNING: Skipping invalid Mega download link: "
            "https://mega.nz/folder/P90Hya7a"
        )

    monkeypatch.setattr(worker_module, 'run', fake)
    worker = Worker(paths, settings, Engines(megadl='megatools'), knowledge(rule))
    verdict = worker.download(
        'https://mega.nz/folder/P90Hya7a',
        dest=tmp_path / 'dest',
        lane_log=tmp_path / 'lane1.log',
        result=tmp_path / 'lane1.result',
        archive=tmp_path / 'lane1.archive',
    )

    assert verdict == 'INVALID|megadl'
    log = (tmp_path / 'lane1.log').read_text(encoding='utf-8')
    assert '#key' in log


def test_an_unsupported_url_follows_its_redirect_once(tmp_path, monkeypatch):
    """pawchive answers /patreon/post/<id> with 302 to the canonical post URL.

    gallery-dl matches the URL it was given, so the short shape came out
    "Unsupported URL" and went to fail.txt although it opens in a browser.
    """
    rule = parse_rule('pawchive.pw engine=gdl redirect=1')
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / 'dest', dry_run=False)
    calls: list[list[str]] = []

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None, watch=None):
        calls.append(list(args))
        text = "Unsupported URL: https://pawchive.pw/patreon/post/166153284"
        if sink:
            for line in text.splitlines():
                sink(line)
        return 1, text

    monkeypatch.setattr(worker_module, 'run', fake)
    worker = Worker(paths, settings, Engines(gdl='gallery-dl'), knowledge(rule))
    canonical = 'https://pawchive.pw/patreon/user/179582398/post/166153284'
    monkeypatch.setattr(worker_module, 'redirect_target', lambda url, **kwargs: canonical)

    verdict = worker.download(
        'https://pawchive.pw/patreon/post/166153284',
        dest=tmp_path / 'dest',
        lane_log=tmp_path / 'lane1.log',
        result=tmp_path / 'lane1.result',
        archive=tmp_path / 'lane1.archive',
    )

    assert verdict == 'FAILED'
    assert len(calls) == 2
    assert canonical in calls[1]
    log = (tmp_path / 'lane1.log').read_text(encoding='utf-8')
    assert '[redirect]' in log
    assert canonical in log


def test_no_redirect_means_no_second_attempt(tmp_path, monkeypatch):
    rule = parse_rule('pawchive.pw engine=gdl redirect=1')
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / 'dest', dry_run=False)
    calls: list[list[str]] = []

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None, watch=None):
        calls.append(list(args))
        return 1, 'Unsupported URL: https://pawchive.pw/patreon/post/1'

    monkeypatch.setattr(worker_module, 'run', fake)
    worker = Worker(paths, settings, Engines(gdl='gallery-dl'), knowledge(rule))
    monkeypatch.setattr(worker_module, 'redirect_target', lambda url, **kwargs: None)

    verdict = worker.download(
        'https://pawchive.pw/patreon/post/1',
        dest=tmp_path / 'dest',
        lane_log=tmp_path / 'lane1.log',
        result=tmp_path / 'lane1.result',
        archive=tmp_path / 'lane1.archive',
    )

    assert verdict == 'FAILED'
    assert len(calls) == 1


def test_eblocked_names_a_link_not_the_ip(tmp_path, monkeypatch):
    """One link blocked, the next downloads: EBLOCKED is not a host quota.

    Measured 2026-12-08: of three MEGA links from the same IP, two answered
    EBLOCKED and the third downloaded (over IPv4 and IPv6). Parking the whole
    host for an hour blocked the working link too.
    """
    rule = parse_rule('mega.nz engine=megadl')
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / 'dest', dry_run=False)

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None, watch=None):
        return 1, (
            "ERROR: Download failed for 'https://mega.nz/file/x#k': "
            "API call 'g' failed: Server returned error EBLOCKED"
        )

    monkeypatch.setattr(worker_module, 'run', fake)
    worker = Worker(paths, settings, Engines(megadl='megatools'), knowledge(rule))
    verdict = worker.download(
        'https://mega.nz/file/x#k',
        dest=tmp_path / 'dest',
        lane_log=tmp_path / 'lane1.log',
        result=tmp_path / 'lane1.result',
        archive=tmp_path / 'lane1.archive',
    )

    assert verdict == 'OFFLINE'
    log = (tmp_path / 'lane1.log').read_text(encoding='utf-8')
    assert 'blocked this link' in log
    assert 'other MEGA links are unaffected' in log
    assert 'blocked this IP' not in log


def test_a_mega_missing_size_is_offline(tmp_path, monkeypatch):
    """megatools 1.12.3 shows MEGA's object-form ETOOMANY as a missing size."""
    rule = parse_rule('mega.nz engine=megadl')
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / 'dest', dry_run=False)

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None, watch=None):
        return 1, (
            "ERROR: Download failed for 'https://mega.nz/file/x#k': "
            "Can't determine file size"
        )

    monkeypatch.setattr(worker_module, 'run', fake)
    worker = Worker(paths, settings, Engines(megadl='megatools'), knowledge(rule))
    verdict = worker.download(
        'https://mega.nz/file/x#k',
        dest=tmp_path / 'dest',
        lane_log=tmp_path / 'lane1.log',
        result=tmp_path / 'lane1.result',
        archive=tmp_path / 'lane1.archive',
    )

    assert verdict == 'OFFLINE'
    log = (tmp_path / 'lane1.log').read_text(encoding='utf-8')
    assert 'ETOOMANY' in log
    assert 'offline.txt' in log


def test_a_mega_folder_with_multiple_toplevel_nodes_is_offline(tmp_path, monkeypatch):
    rule = parse_rule('mega.nz engine=megadl')
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / 'dest', dry_run=False)

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None, watch=None):
        return 1, (
            "WARNING: Skipping FS node abc because it has malformed attributes\n"
            "ERROR: EXP folder fs has multiple toplevel nodes? Weird!"
        )

    monkeypatch.setattr(worker_module, 'run', fake)
    worker = Worker(paths, settings, Engines(megadl='megatools'), knowledge(rule))
    verdict = worker.download(
        'https://mega.nz/folder/abc#key',
        dest=tmp_path / 'dest',
        lane_log=tmp_path / 'lane1.log',
        result=tmp_path / 'lane1.result',
        archive=tmp_path / 'lane1.archive',
    )

    assert verdict == 'OFFLINE'
    log = (tmp_path / 'lane1.log').read_text(encoding='utf-8')
    assert 'multiple toplevel nodes' in log
    assert 'offline.txt' in log


def test_a_mega_folder_with_unexpected_response_is_offline(tmp_path, monkeypatch):
    rule = parse_rule('mega.nz engine=megadl')
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / 'dest', dry_run=False)

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None, watch=None):
        return 1, (
            "ERROR: Can't open folder 'https://mega.nz/folder/mdJmFZ7J#key': "
            "API call 'f' failed: Unexpected response"
        )

    monkeypatch.setattr(worker_module, 'run', fake)
    worker = Worker(paths, settings, Engines(megadl='megatools'), knowledge(rule))
    verdict = worker.download(
        'https://mega.nz/folder/mdJmFZ7J#key',
        dest=tmp_path / 'dest',
        lane_log=tmp_path / 'lane1.log',
        result=tmp_path / 'lane1.result',
        archive=tmp_path / 'lane1.archive',
    )

    assert verdict == 'OFFLINE'
    log = (tmp_path / 'lane1.log').read_text(encoding='utf-8')
    assert 'Unexpected response' in log
    assert 'offline.txt' in log


def test_a_mega_file_with_a_wrong_key_is_invalid_not_offline(tmp_path, monkeypatch):
    rule = parse_rule('mega.nz engine=megadl')
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / 'dest', dry_run=False)

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None, watch=None):
        return 1, (
            "ERROR: Download failed for 'https://mega.nz/file/x#bad': Invalid key"
        )

    monkeypatch.setattr(worker_module, 'run', fake)
    worker = Worker(paths, settings, Engines(megadl='megatools'), knowledge(rule))
    verdict = worker.download(
        'https://mega.nz/file/x#bad',
        dest=tmp_path / 'dest',
        lane_log=tmp_path / 'lane1.log',
        result=tmp_path / 'lane1.result',
        archive=tmp_path / 'lane1.archive',
    )

    assert verdict == 'INVALID|megadl'
    assert 'wrong key' in (tmp_path / 'lane1.log').read_text(encoding='utf-8')


def test_megatools_1_12_existing_file_error_names_the_file(tmp_path):
    existing = tmp_path / 'clip.mp4'
    existing.write_bytes(b'old')
    text = f'ERROR: File already exists at {existing}'

    assert _existing_file_conflicts(text, tmp_path) == [existing]


def test_a_wrong_mega_key_is_parked_not_failed(tmp_path, monkeypatch):
    """A 22-character key from another folder decrypts nothing.

    megatools answers "Skipping FS node … malformed attributes", which means the
    folder answered but the key is wrong - not that the folder is gone. Retrying
    the same link cannot help, so it is parked like an incomplete one.
    """
    rule = parse_rule('mega.nz engine=megadl')
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / 'dest', dry_run=False)

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None, watch=None):
        return 1, (
            "WARNING: Skipping FS node sx5SgIDS because it has malformed attributes\n"
            "WARNING: Skipping FS node UhIR0ZrJ because it has malformed attributes"
        )

    monkeypatch.setattr(worker_module, 'run', fake)
    worker = Worker(paths, settings, Engines(megadl='megatools'), knowledge(rule))
    verdict = worker.download(
        'https://mega.nz/folder/o1pinCpC#wrongwrongwrongwrongwr',
        dest=tmp_path / 'dest',
        lane_log=tmp_path / 'lane1.log',
        result=tmp_path / 'lane1.result',
        archive=tmp_path / 'lane1.archive',
    )

    assert verdict == 'INVALID|megadl'
    log = (tmp_path / 'lane1.log').read_text(encoding='utf-8')
    assert 'wrong key' in log


def test_a_deleted_mega_file_is_offline_not_failed(tmp_path, monkeypatch):
    """ENOENT from MEGA's 'g' call means the node is gone, not throttled."""
    rule = parse_rule('mega.nz engine=megadl')
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / 'dest', dry_run=False)

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None, watch=None):
        return 1, (
            "ERROR: Download failed for 'https://mega.nz/file/78sCWSjC#x': API "
            "call 'g' failed: Server returned error ENOENT"
        )

    monkeypatch.setattr(worker_module, 'run', fake)
    worker = Worker(paths, settings, Engines(megadl='megatools'), knowledge(rule))
    verdict = worker.download(
        'https://mega.nz/file/78sCWSjC#x',
        dest=tmp_path / 'dest',
        lane_log=tmp_path / 'lane1.log',
        result=tmp_path / 'lane1.result',
        archive=tmp_path / 'lane1.archive',
    )

    assert verdict == 'OFFLINE'
    log = (tmp_path / 'lane1.log').read_text(encoding='utf-8')
    assert 'ENOENT' in log


def test_a_folderview_link_is_rewritten_for_gdown(tmp_path, monkeypatch):
    """gdown only auto-detects /drive/folders/<id>, so sites.txt rewrites it.

    No engine flag is needed: the URL the worker hands to gdown is already the
    folder shape, and the archive key follows the same rewrite.
    """
    rule = parse_rule(
        r"drive.google.com engine=gdown "
        r"rewrite=^https?://drive\.google\.com/(?:folderview\?id=|"
        r"drive/u/[0-9]+/folders/)([A-Za-z0-9_-]+).*$"
        r"=>https://drive.google.com/drive/folders/\1"
    )
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / "dest", dry_run=False)
    calls: list[list[str]] = []

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None, watch=None):
        calls.append(list(args))
        folder = Path(args[args.index("-O") + 1]) / "aih kob"
        folder.mkdir(parents=True, exist_ok=True)
        clip = folder / "clip.mp4"
        if sink:
            sink(f"To: {clip}")
        clip.write_bytes(b"x" * 200_000)
        return 0, ""

    monkeypatch.setattr(worker_module, "run", fake)
    worker = Worker(paths, settings, Engines(gdown="gdown"), knowledge(rule))

    verdict = worker.download(
        "https://drive.google.com/folderview?id=0B6mvlPjq2f4UbW1xNkdWSnQ0NHc&usp=sharing",
        dest=tmp_path / "dest",
        lane_log=tmp_path / "lane1.log",
        result=tmp_path / "lane1.result",
        archive=tmp_path / "lane1.archive",
    )

    assert verdict == "OK|gdown"
    assert "--folder" not in calls[0]
    assert (
        "https://drive.google.com/drive/folders/0B6mvlPjq2f4UbW1xNkdWSnQ0NHc"
        in calls[0]
    )


def test_a_deleted_drive_file_is_offline_not_failed(tmp_path, monkeypatch):
    """gdown says the same thing for a deleted file and a throttled one."""
    rule = parse_rule("drive.google.com engine=gdown")
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / "dest", dry_run=False)

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None, watch=None):
        return 1, (
            "Failed to retrieve file url: Cannot retrieve the public link of the "
            "file. You may need to change the permission to 'Anyone with the "
            "link', or have had many accesses."
        )

    monkeypatch.setattr(worker_module, "run", fake)
    monkeypatch.setattr(
        worker_module, "file_gone", lambda url, rule=None, timeout=15.0: True
    )
    worker = Worker(paths, settings, Engines(gdown="gdown"), knowledge(rule))

    verdict = worker.download(
        "https://drive.google.com/file/d/1TmWmG2cE_BjpE25JZVwfjAlj4pnOLaaA/view",
        dest=tmp_path / "dest",
        lane_log=tmp_path / "lane1.log",
        result=tmp_path / "lane1.result",
        archive=tmp_path / "lane1.archive",
    )

    assert verdict == "OFFLINE"


def test_a_throttled_drive_file_is_failed_not_offline(tmp_path, monkeypatch):
    """The download limit is temporary, so the link must stay retryable."""
    rule = parse_rule("drive.google.com engine=gdown")
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / "dest", dry_run=False)

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None, watch=None):
        return 1, (
            "Cannot retrieve the public link of the file. You may need to change "
            "the permission to 'Anyone with the link', or have had many accesses."
        )

    monkeypatch.setattr(worker_module, "run", fake)
    monkeypatch.setattr(
        worker_module, "file_gone", lambda url, rule=None, timeout=15.0: False
    )
    worker = Worker(paths, settings, Engines(gdown="gdown"), knowledge(rule))

    verdict = worker.download(
        "https://drive.google.com/file/d/1S2k_njWCvtU0QvPOYmxG-F-YuyPpZTrc/view",
        dest=tmp_path / "dest",
        lane_log=tmp_path / "lane1.log",
        result=tmp_path / "lane1.result",
        archive=tmp_path / "lane1.archive",
    )

    assert verdict == "FAILED"


def test_file_gone_uses_the_rules_range_probe(monkeypatch):
    from dredge.worker import file_gone

    rule = parse_rule(
        "drive.google.com goneid=/file/d/([A-Za-z0-9_-]+) "
        "goneurl=https://drive.google.com/uc?id={id}&export=download"
    )
    seen: list[str] = []

    class Response:
        status = 206

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def fake(request, timeout=15.0):
        seen.append(request.full_url)
        return Response()

    monkeypatch.setattr(worker_module.urllib.request, "urlopen", fake)
    url = "https://drive.google.com/file/d/ABC123/view"
    assert file_gone(url, rule) is False
    assert seen == ["https://drive.google.com/uc?id=ABC123&export=download"]
    assert file_gone(url, None) is False


def test_site_banned_reads_the_notice_regex_from_the_rule(monkeypatch):
    from dredge.worker import site_banned

    rule = parse_rule(
        r"exhentai.org banprobe=https://e-hentai.org/ "
        r"banregex=temporarily\s+banned"
    )

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self, limit=-1):
            return b"This IP address has been temporarily banned"

    monkeypatch.setattr(
        worker_module.urllib.request, "urlopen",
        lambda request, timeout=15.0: Response(),
    )
    assert site_banned("https://exhentai.org/g/1/0123456789/", rule) is True
    assert site_banned("https://exhentai.org/g/1/0123456789/", None) is False


def test_a_drive_folder_404_error_is_failed_not_offline(tmp_path, monkeypatch):
    """gdown's folder-listing 404 is a permission/throttle answer, not death."""
    rule = parse_rule("drive.google.com engine=gdown")
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / "dest", dry_run=False)

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None,
             stall=None, watch=None):
        return 1, (
            "Failed to retrieve folder contents for folder ID: FOLDERID "
            "(status code 404). You may need to change the permission to "
            "'Anyone with the link', or have had many accesses."
        )

    monkeypatch.setattr(worker_module, "run", fake)
    worker = Worker(paths, settings, Engines(gdown="gdown"), knowledge(rule))
    verdict = worker.download(
        "https://drive.google.com/drive/folders/FOLDERID?usp=sharing",
        dest=tmp_path / "dest",
        lane_log=tmp_path / "lane1.log",
        result=tmp_path / "lane1.result",
        archive=tmp_path / "lane1.archive",
    )

    assert verdict == "FAILED"


def test_a_drive_folder_takes_the_name_gdown_gives_it(tmp_path, monkeypatch):
    rule = parse_rule('drive.google.com engine=gdown')
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / 'dest', dry_run=False)
    calls: list[list[str]] = []

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None, watch=None):
        calls.append(list(args))
        folder = Path(args[args.index('-O') + 1]) / '加长HMV'
        folder.mkdir(parents=True, exist_ok=True)
        clip = folder / 'clip.mp4'
        if sink:
            sink(f'To: {clip}')
        clip.write_bytes(b'x' * 10)
        return 0, 'Download completed'

    monkeypatch.setattr(worker_module, 'run', fake)
    worker = Worker(paths, settings, Engines(gdown='gdown'), knowledge(rule))
    verdict = worker.download(
        'https://drive.google.com/drive/folders/FOLDERID?usp=sharing',
        dest=tmp_path / 'dest',
        lane_log=tmp_path / 'lane1.log',
        result=tmp_path / 'lane1.result',
        archive=tmp_path / 'lane1.archive',
    )

    assert verdict == 'OK|gdown'
    assert calls[0][calls[0].index('-O') + 1].endswith(os.sep)
    assert (tmp_path / 'dest' / '加长HMV' / 'clip.mp4').is_file()
    row = (tmp_path / 'lane1.archive').read_text(encoding='utf-8')
    assert 'clip.mp4' in row


def test_a_gdown_to_line_names_the_folder_under_the_destination():
    dest = Path(r'E:\Downloads\post')
    assert worker_module._gdown_watch(
        rf'To: {dest}\Folder\01.png', dest
    ) == dest / 'Folder'
    # a Google native export's To: line is the directory itself
    assert worker_module._gdown_watch(
        str(dest) + '\\Folder\\', dest
    ) == dest / 'Folder'
    # a single-file link lands directly in the destination
    assert worker_module._gdown_watch(rf'To: {dest}\clip.mp4', dest) == dest
    assert worker_module._gdown_watch(r'To: E:\elsewhere\x', dest) is None


def _listing_html(gid: str, first: int, count: int = 20) -> str:
    cells = "".join(
        f'<a href="https://e-hentai.org/s/{n:010x}/{gid}-{n}"><img></a>'
        for n in range(first, first + count)
    )
    return f"<html>{cells}</html>"


class _FakeOpener:
    def __init__(self, pages: dict[str, str]):
        self.pages = pages
        self.opened: list[str] = []

    def open(self, request, timeout=None):
        url = request.full_url
        self.opened.append(url)
        if url not in self.pages:
            raise OSError("no such listing")
        return _Body(self.pages[url])


class _Body:
    def __init__(self, text: str):
        self.text = text

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return self.text.encode("utf-8")


def test_expand_pages_reads_lists_and_ranges():
    from dredge.worker import expand_pages

    assert expand_pages("3,459,461-463") == [3, 459, 461, 462, 463]
    assert expand_pages("5,5,4") == [5, 4]
    assert expand_pages("5-3") is None
    assert expand_pages("1-900") is None
    assert expand_pages("abc") is None


def test_listing_links_take_one_request_per_twenty_pages(tmp_path, monkeypatch):
    from dredge.worker import listing_page_links

    gallery = "https://e-hentai.org/g/4291178/30d5d03979/"
    pages = {
        "https://e-hentai.org/g/4291178/30d5d03979/?p=0": _listing_html("4291178", 1),
        "https://e-hentai.org/g/4291178/30d5d03979/?p=22": _listing_html("4291178", 441),
        "https://e-hentai.org/g/4291178/30d5d03979/?p=23": _listing_html("4291178", 461),
    }
    opener = _FakeOpener(pages)
    monkeypatch.setattr(
        worker_module.urllib.request, "build_opener", lambda *handlers: opener,
    )

    rule = parse_rule(
        r"e-hentai.org gallerykey=/(?:g|mpv)/(\d+)/([0-9a-f]{10}) "
        r"listpage=https://{host}/g/{gid}/{token}/?p={page} "
        r"listitem=/s/([0-9a-f]+)/{gid}-(\d+) "
        r"imageurl=https://{host}/s/{hash}/{gid}-{page}"
    )
    links = listing_page_links(gallery, None, [3, 459, 461, 462], rule=rule)

    assert links == [
        f"https://e-hentai.org/s/{3:010x}/4291178-3",
        f"https://e-hentai.org/s/{459:010x}/4291178-459",
        f"https://e-hentai.org/s/{461:010x}/4291178-461",
        f"https://e-hentai.org/s/{462:010x}/4291178-462",
    ]
    assert opener.opened == [
        "https://e-hentai.org/g/4291178/30d5d03979/?p=0",
        "https://e-hentai.org/g/4291178/30d5d03979/?p=22",
        "https://e-hentai.org/g/4291178/30d5d03979/?p=23",
    ]


def test_listing_links_give_up_when_a_page_is_missing(tmp_path, monkeypatch):
    from dredge.worker import listing_page_links

    gallery = "https://e-hentai.org/g/4291178/30d5d03979/"
    opener = _FakeOpener({
        "https://e-hentai.org/g/4291178/30d5d03979/?p=0": _listing_html("4291178", 1, 5),
    })
    monkeypatch.setattr(
        worker_module.urllib.request, "build_opener", lambda *handlers: opener,
    )

    rule = parse_rule(
        r"e-hentai.org gallerykey=/(?:g|mpv)/(\d+)/([0-9a-f]{10}) "
        r"listpage=https://{host}/g/{gid}/{token}/?p={page} "
        r"listitem=/s/([0-9a-f]+)/{gid}-(\d+) "
        r"imageurl=https://{host}/s/{hash}/{gid}-{page}"
    )
    assert listing_page_links(gallery, None, [3, 12], rule=rule) is None


def test_a_page_list_on_a_gallery_is_fetched_as_image_page_links(tmp_path, monkeypatch):
    """The page list becomes /s/ links, one gallery-dl call with --range 1 each."""
    rule = parse_rule("e-hentai.org engine=gdl itempage=/s/[0-9a-f]{6,}/\\d+-\\d+")
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / "dest", dry_run=False)
    calls: list[list[str]] = []

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None, watch=None):
        calls.append(list(args))
        return 0, ""

    monkeypatch.setattr(worker_module, "run", fake)
    monkeypatch.setattr(
        worker_module, "listing_page_links",
        lambda url, cookies, pages, rule=None, timeout=20.0: [
            f"https://e-hentai.org/s/{p:010x}/4291178-{p}" for p in pages
        ],
    )
    worker = Worker(paths, settings, Engines(gdl="gallery-dl"), knowledge(rule))
    worker.download(
        "https://e-hentai.org/g/4291178/30d5d03979/#?page=459,461",
        dest=tmp_path / "dest",
        lane_log=tmp_path / "lane1.log",
        result=tmp_path / "lane1.result",
        archive=tmp_path / "lane1.archive",
    )

    assert calls
    argv = calls[0]
    assert argv[argv.index("--range") + 1] == "1"
    assert f"https://e-hentai.org/s/{459:010x}/4291178-459" in argv
    assert f"https://e-hentai.org/s/{461:010x}/4291178-461" in argv
    assert not any(a.startswith("https://e-hentai.org/g/") for a in argv)


def _page_run(tmp_path, monkeypatch, *, write_numbers: bool):
    rule = parse_rule("e-hentai.org engine=gdl itempage=/s/[0-9a-f]{6,}/\\d+-\\d+")
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / "dest", dry_run=False)
    hashes = {459: "c339d6c4b6", 461: "52f2b498fb"}

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None, watch=None):
        dest = Path(args[args.index("-d") + 1])
        folder = dest / "Artist" / "Title"
        folder.mkdir(parents=True, exist_ok=True)
        files_manifest = Path(args[args.index("after:{_path}") + 1])
        numbers = Path(args[args.index("after:{num} {_path}") + 1])
        links = [a for a in args if a.startswith("https://e-hentai.org/s/")]
        file_lines, number_lines = [], []
        # Written in reverse, and named by hash: nothing may depend on order or names.
        for link in reversed(links):
            page = int(link.rsplit("-", 1)[1])
            saved = folder / f"{hashes[page]}.jpg"
            saved.write_bytes(b"x" * 200_000)
            file_lines.append(str(saved))
            number_lines.append(f"{page} {saved}")
        files_manifest.write_text("\n".join(file_lines) + "\n", encoding="utf-8")
        if write_numbers:
            numbers.write_text("\n".join(number_lines) + "\n", encoding="utf-8")
        return 0, ""

    monkeypatch.setattr(worker_module, "run", fake)
    monkeypatch.setattr(
        worker_module, "listing_page_links",
        lambda url, cookies, pages, rule=None, timeout=20.0: [
            f"https://e-hentai.org/s/{hashes[p]}/4291178-{p}" for p in pages
        ],
    )
    worker = Worker(paths, settings, Engines(gdl="gallery-dl"), knowledge(rule))
    worker.download(
        "https://e-hentai.org/g/4291178/30d5d03979/#?page=459,461",
        dest=tmp_path / "dest",
        lane_log=tmp_path / "lane1.log",
        result=tmp_path / "lane1.result",
        archive=tmp_path / "lane1.archive",
    )
    return knowledge(rule), (tmp_path / "lane1.archive").read_text(encoding="utf-8")


def test_a_page_list_writes_one_row_per_page_keyed_by_its_url(tmp_path, monkeypatch):
    kb, text = _page_run(tmp_path, monkeypatch, write_numbers=True)
    rows = [line.split("\t") for line in text.splitlines() if line.strip()]

    urls = {row[1]: row for row in rows}
    assert set(urls) == {
        kb.canon("https://e-hentai.org/s/c339d6c4b6/4291178-459"),
        kb.canon("https://e-hentai.org/s/52f2b498fb/4291178-461"),
    }
    assert urls[kb.canon("https://e-hentai.org/s/c339d6c4b6/4291178-459")][2] == "c339d6c4b6.jpg"
    assert urls[kb.canon("https://e-hentai.org/s/52f2b498fb/4291178-461")][2] == "52f2b498fb.jpg"
    assert all(url.rsplit("-", 1)[1].isdigit() for url in urls)
    assert not any(row[1].endswith("#?page=459,461") or "/g/" in row[1] for row in rows)


def test_files_without_a_page_stay_on_the_gallery_row(tmp_path, monkeypatch):
    _, text = _page_run(tmp_path, monkeypatch, write_numbers=False)
    rows = [line.split("\t") for line in text.splitlines() if line.strip()]

    assert len(rows) == 1
    assert set(rows[0][2].split(";")) == {"c339d6c4b6.jpg", "52f2b498fb.jpg"}


def test_without_a_listing_the_page_list_is_still_a_range(tmp_path, monkeypatch):
    rule = parse_rule("e-hentai.org engine=gdl itempage=/s/[0-9a-f]{6,}/\\d+-\\d+")
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / "dest", dry_run=False)
    calls: list[list[str]] = []

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None, watch=None):
        calls.append(list(args))
        return 0, ""

    monkeypatch.setattr(worker_module, "run", fake)
    monkeypatch.setattr(
        worker_module, "listing_page_links",
        lambda url, cookies, pages, rule=None, timeout=20.0: None,
    )
    worker = Worker(paths, settings, Engines(gdl="gallery-dl"), knowledge(rule))
    worker.download(
        "https://e-hentai.org/g/4291178/30d5d03979/#?page=459,461",
        dest=tmp_path / "dest",
        lane_log=tmp_path / "lane1.log",
        result=tmp_path / "lane1.result",
        archive=tmp_path / "lane1.archive",
    )

    argv = calls[0]
    assert argv[argv.index("--range") + 1] == "459,461"
    assert "https://e-hentai.org/g/4291178/30d5d03979/#?page=459,461" in argv


def test_a_ppixiv_page_in_the_fragment_becomes_a_range(tmp_path, monkeypatch):
    """#ppixiv?page=5 means the fifth picture, and --range is 1-based too."""
    from dredge.worker import page_from_fragment

    assert page_from_fragment("https://www.pixiv.net/artworks/1#ppixiv?page=5") == "5"
    assert page_from_fragment("https://www.pixiv.net/artworks/1#ppixiv?page=0") == "0"
    assert page_from_fragment("https://www.pixiv.net/artworks/1#ppixiv") is None
    assert page_from_fragment("https://www.pixiv.net/artworks/1") is None
    # e-hentai pages are the -12 suffix; one gallery line can name several.
    assert page_from_fragment("https://e-hentai.org/g/1/abcdef1234/#?page=12,34-36") == "12,34-36"

    rule = parse_rule('pixiv.net engine=gdl')
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / 'dest', dry_run=False)
    calls: list[list[str]] = []

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None, watch=None):
        calls.append(list(args))
        dest = Path(args[args.index('-d') + 1])
        dest.mkdir(parents=True, exist_ok=True)
        (dest / 'page5.png').write_bytes(b'x' * 200_000)
        return 0, ''

    monkeypatch.setattr(worker_module, 'run', fake)
    worker = Worker(paths, settings, Engines(gdl='gallery-dl'), knowledge(rule))
    verdict = worker.download(
        'https://www.pixiv.net/artworks/151761889#ppixiv?page=5',
        dest=tmp_path / 'dest',
        lane_log=tmp_path / 'lane1.log',
        result=tmp_path / 'lane1.result',
        archive=tmp_path / 'lane1.archive',
    )

    assert verdict == 'OK|gallery-dl'
    argv = calls[0]
    assert '--range' in argv
    assert argv[argv.index('--range') + 1] == '5'


def test_a_link_without_a_page_uses_the_rule_default(tmp_path, monkeypatch):
    """pixiv's rule says page=1: a bare artwork link means the first picture."""
    rule = parse_rule('pixiv.net engine=gdl page=1')
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / 'dest', dry_run=False)
    calls: list[list[str]] = []

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None, watch=None):
        calls.append(list(args))
        dest = Path(args[args.index('-d') + 1])
        dest.mkdir(parents=True, exist_ok=True)
        (dest / 'p0.png').write_bytes(b'x' * 200_000)
        return 0, ''

    monkeypatch.setattr(worker_module, 'run', fake)
    worker = Worker(paths, settings, Engines(gdl='gallery-dl'), knowledge(rule))
    verdict = worker.download(
        'https://www.pixiv.net/artworks/151761889',
        dest=tmp_path / 'dest',
        lane_log=tmp_path / 'lane1.log',
        result=tmp_path / 'lane1.result',
        archive=tmp_path / 'lane1.archive',
    )

    assert verdict == 'OK|gallery-dl'
    argv = calls[0]
    assert argv[argv.index('--range') + 1] == '1'


def test_gallery_dl_success_writes_a_row(tmp_path, monkeypatch):
    verdict, root = run(tmp_path, monkeypatch, {"gdl": {"rc": 0, "file": "clip.mp4"}})

    assert verdict == "OK|gallery-dl"
    row = (root / "lane1.archive").read_text(encoding="utf-8").strip()
    fields = row.split("\t")
    assert fields[1] == "example.com/post/1"
    assert fields[2] == "clip.mp4"
    assert int(fields[3]) == 200_000
    assert (root / "lane1.result").read_text(encoding="utf-8") == "OK|gallery-dl"


def test_yt_dlp_takes_over_when_gallery_dl_fails(tmp_path, monkeypatch):
    verdict, root = run(tmp_path, monkeypatch, {
        "gdl": {"rc": 1, "text": "[gallery-dl][error] Unsupported URL"},
        "yt": {"rc": 0, "file": "video.mp4"},
    })

    assert verdict == "OK|yt-dlp"
    assert "video.mp4" in (root / "lane1.archive").read_text(encoding="utf-8")


def test_every_tier_failing_is_failed(tmp_path, monkeypatch):
    verdict, _ = run(tmp_path, monkeypatch, {
        "gdl": {"rc": 1, "text": "boom"},
        "yt": {"rc": 1, "text": "boom"},
    })
    assert verdict == "FAILED"


def test_a_dead_post_is_offline_not_failed(tmp_path, monkeypatch):
    dead = "ERROR: This video is no longer available"
    verdict, _ = run(tmp_path, monkeypatch, {
        "gdl": {"rc": 1, "text": dead},
        "yt": {"rc": 1, "text": dead},
    })
    assert verdict == "OFFLINE"


def test_a_file_already_on_disk_is_a_success(tmp_path, monkeypatch):
    """Without the download archive, yt-dlp skips by noticing the file.

    That line must count as a download, not as a tier that produced nothing:
    otherwise every re-queued URL whose file exists would land in fail.txt.
    """
    dest = tmp_path / "dest"
    dest.mkdir()
    target = dest / "already.mp4"
    target.write_bytes(b"x" * 200_000)
    text = f"[download] {target} has already been downloaded"

    verdict, _ = run(tmp_path, monkeypatch, {"yt": {"rc": 0, "text": text}})

    assert verdict == "OK|yt-dlp"


def test_a_pending_import_is_parked(tmp_path, monkeypatch):
    """The archive has the post but not its files yet: park it.

    gallery-dl answers every file URL with 404 while it warns "Incomplete/Missing
    file import ('pending')". Retrying that is pointless until the mirror
    imports the post, so the link goes to later.txt. No text sidecar is written.
    """
    behaviour = {"gdl": {
        "rc": 1,
        "text": (
            "[pawchive][warning] 1: Incomplete/Missing file import ('pending')\n"
            "[download][error] Failed to download 1_title_01_001.jpg"
        ),
        "files": [],
    }}

    verdict, root = run(
        tmp_path, monkeypatch, behaviour, url="https://example.com/post/1",
    )

    assert verdict == "PENDING|gallery-dl"
    assert not list((root / "dest").rglob("*.description"))


def test_a_scraped_import_with_only_previews_is_parked(tmp_path, monkeypatch):
    """The size-limit note in gallery-dl's own words: retryable, not dead.

    A post whose full files exceed pawchive's archive size limit answers with
    "Incomplete/Missing file import ('scraped')" and preview-only skips. The
    site says the files can arrive later (favorite the creator), so the link is
    parked in later.txt - unlike a preview-only post with no such warning.
    """
    behaviour = {"gdl": {
        "rc": 0,
        "text": (
            "[pawchive][warning] 1: Incomplete/Missing file import ('scraped')\n"
            "[pawchive][info] 1: Skipping abc.jpg ('preview only')"
        ),
        "files": [],
    }}

    verdict, root = run(
        tmp_path, monkeypatch, behaviour, url="https://example.com/post/1",
    )

    assert verdict == "PENDING|gallery-dl"
    assert not list((root / "dest").rglob("*.description"))


def test_a_private_video_is_parked_not_failed(tmp_path, monkeypatch):
    """yt-dlp names the condition, and no retry can change it: later.txt, not fail.txt."""
    text = "ERROR: [iwara] abc: Private video. Login if you have permissions to watch."
    verdict, _ = run(tmp_path, monkeypatch, {
        "gdl": {"rc": 1, "text": text},
        "yt": {"rc": 1, "text": text},
    })
    assert verdict == "PRIVATE|yt-dlp"


def test_a_maintenance_page_is_failed_not_offline(tmp_path, monkeypatch):
    text = "[gallery-dl][error] HttpError: 503 Service Unavailable (down for maintenance)"
    verdict, _ = run(tmp_path, monkeypatch, {
        "gdl": {"rc": 1, "text": text},
        "yt": {"rc": 1, "text": text},
    })
    assert verdict == "FAILED"


def test_a_pending_file_import_is_parked(tmp_path, monkeypatch):
    """The post is alive; the mirror has not imported its file yet."""
    text = (
        "[pawchive][warning] 121114557: Incomplete/Missing file import ('pending')\n"
        "[downloader.http][warning] '404 Not Found' for "
        "'https://file.pawchive.pw/data/f1/x.jpg'\n"
        "[download][error] Failed to download 121114557_Image.jpg"
    )
    verdict, _ = run(tmp_path, monkeypatch, {
        "gdl": {"rc": 4, "text": text},
        "yt": {"rc": 1, "text": text},
    })
    assert verdict == "PENDING|gallery-dl"


def test_a_cloudflare_challenge_is_failed_not_offline(tmp_path, monkeypatch):
    text = "[gallery-dl][error] 403 Forbidden: Just a moment..."
    verdict, _ = run(tmp_path, monkeypatch, {
        "gdl": {"rc": 1, "text": text},
        "yt": {"rc": 1, "text": text},
    })
    assert verdict == "FAILED"


def test_a_site_min_rule_drops_the_file_and_its_row(tmp_path, monkeypatch):
    rule = parse_rule("example.com min=1M")
    verdict, root = run(
        tmp_path, monkeypatch,
        {"gdl": {"rc": 0, "file": "preview.mp4", "size": 200_000}},
        rule=rule,
    )

    assert verdict == "OK|gallery-dl"
    assert not (root / "dest" / "preview.mp4").exists()
    assert not (root / "lane1.archive").exists()


def test_a_dry_run_never_writes_a_row(tmp_path, monkeypatch):
    paths = Paths(tmp_path)
    settings = Settings.load(
        paths, dest_default=tmp_path / "dest", dry_run=True, no_update=True
    )
    calls: list[list[str]] = []

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None, watch=None):
        calls.append(list(args))
        return 0, ""

    monkeypatch.setattr(worker_module, "run", fake)
    worker = Worker(paths, settings, Engines(yt="yt-dlp", gdl="gallery-dl"),
                    knowledge())
    verdict = worker.download(
        "https://example.com/post/1",
        dest=tmp_path / "dest",
        lane_log=tmp_path / "lane1.log",
        result=tmp_path / "lane1.result",
        archive=tmp_path / "lane1.archive",
    )

    assert verdict.startswith("OK|")
    assert not (tmp_path / "lane1.archive").exists()
    assert any("--simulate" in call for call in calls)


def test_a_page_asset_is_not_a_download(tmp_path, monkeypatch):
    verdict, root = run(tmp_path, monkeypatch, {
        "gdl": {"rc": 1, "text": "[gallery-dl][error] Unsupported URL"},
        "yt": {"rc": 0, "files": ["adv_vert.js"]},
    })

    assert verdict == "FAILED"
    assert not (root / "lane1.archive").exists()
    # the file is left where the engine wrote it; it is simply not a download
    assert (root / "dest" / "adv_vert.js").exists()


def test_a_small_video_is_a_download(tmp_path, monkeypatch):
    verdict, root = run(tmp_path, monkeypatch, {
        "gdl": {"rc": 0, "file": "short.mp4", "size": 50_000},
    })

    assert verdict == "OK|gallery-dl"
    row = (root / "lane1.archive").read_text(encoding="utf-8")
    assert "short.mp4" in row and "50000" in row


def test_strict_mode_blocks_a_generic_result_from_an_unknown_host(tmp_path, monkeypatch):
    verdict, root = run(tmp_path, monkeypatch, {
        "gdl": {"rc": 1, "text": "Unsupported URL"},
        "yt": {"rc": 0, "file": "clip.mp4", "extractor": "generic"},
    }, strict=True)

    assert verdict == "FAILED"
    log = (root / "lane1.log").read_text(encoding="utf-8")
    assert "[strict]" in log and "generic-sites.txt" in log


def test_strict_mode_allows_a_listed_host(tmp_path, monkeypatch):
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "generic-sites.txt").write_text("example.com\n", encoding="utf-8")
    verdict, _ = run(tmp_path, monkeypatch, {
        "gdl": {"rc": 1, "text": "Unsupported URL"},
        "yt": {"rc": 0, "file": "clip.mp4", "extractor": "generic"},
    }, strict=True)

    assert verdict == "OK|yt-dlp"


def test_the_extractor_that_found_no_formats_is_the_one_to_exclude():
    assert _no_formats_extractor(
        "[Rule34Video] 4714072: No video formats found!"
    ) == "Rule34Video"
    assert _no_formats_extractor(
        "[XHamster] xh5itE4: No video formats found!"
    ) == "XHamster"
    # "[generic]" and "[html5]" name a tier, not an extractor: nothing to exclude
    assert _no_formats_extractor("[generic] abc: No video formats found!") == ""
    assert _no_formats_extractor("[html5] abc: No video formats found!") == ""
    assert _no_formats_extractor("ERROR: Unsupported URL: https://x/1") == ""


def test_a_broken_extractor_is_excluded_on_a_second_generic_run(tmp_path, monkeypatch):
    """yt-dlp dispatches by URL, so one extractor can hide a readable page.

    Rule34Video's extractor matches the link and answers "No video formats
    found" while the same page has 1080p for the generic extractor. The only
    lever yt-dlp leaves is a second run with that name excluded, which is what
    recovered 4/4 rule34video links in the 2026-12-09 audit.
    """
    failing = make_runner({
        "gdl": {"rc": 1, "text": "[gallery-dl][error] Unsupported URL"},
        "yt": {"rc": 1, "text": "[Rule34Video] 4714072: No video formats found!"},
    })
    working = make_runner({
        "yt": {"rc": 0, "file": "clip.mp4", "extractor": "generic"},
    })
    retries: list[list[str]] = []

    def fake(args, **kwargs):
        if "all,-Rule34Video" in args:
            retries.append(list(args))
            return working(args, **kwargs)
        return failing(args, **kwargs)

    monkeypatch.setattr(worker_module, "run", fake)
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / "dest", dry_run=False)
    worker = Worker(paths, settings, Engines(yt="yt-dlp", gdl="gallery-dl"),
                    knowledge())
    verdict = worker.download(
        "https://rule34video.com/video/4714072/waki-no-hito/",
        dest=tmp_path / "dest",
        lane_log=tmp_path / "lane1.log",
        result=tmp_path / "lane1.result",
        archive=tmp_path / "lane1.archive",
    )

    assert verdict == "OK|yt-dlp-generic"
    assert len(retries) == 1
    log = (tmp_path / "lane1.log").read_text(encoding="utf-8")
    assert "retry without Rule34Video" in log


def test_a_failure_without_an_extractor_name_is_not_retried(tmp_path, monkeypatch):
    """A 403 has no extractor to exclude, so no second run is spent on it."""
    calls: list[list[str]] = []

    def fake(args, **kwargs):
        calls.append(list(args))
        if Path(str(args[0])).stem.lower() in ("gdl", "gallery-dl"):
            return 1, "[gallery-dl][error] Unsupported URL"
        return 1, "[generic] abc: Unable to download webpage: HTTP Error 403"

    monkeypatch.setattr(worker_module, "run", fake)
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / "dest", dry_run=False)
    worker = Worker(paths, settings, Engines(yt="yt-dlp", gdl="gallery-dl"),
                    knowledge())
    verdict = worker.download(
        "https://example.com/post/1",
        dest=tmp_path / "dest",
        lane_log=tmp_path / "lane1.log",
        result=tmp_path / "lane1.result",
        archive=tmp_path / "lane1.archive",
    )

    assert verdict == "FAILED"
    assert not [call for call in calls if "--ies" in call]


def test_a_creator_page_is_one_row_per_post(tmp_path, monkeypatch):
    rule = parse_rule(
        "example.com playlist=user postid=^(\\d+)_ "
        "posturl=https://{host}/{service}/user/{user}/post/{id}"
    )
    verdict, root = run(
        tmp_path, monkeypatch,
        {"gdl": {"rc": 0, "files": ["111_A.jpg", "111_B.jpg", "222_C.jpg"]}},
        rule=rule,
        url="https://example.com/patreon/user/someone",
    )

    rows = [row for row in (root / "lane1.archive").read_text(encoding="utf-8").splitlines()
            if row]
    assert verdict == "OK|gallery-dl"
    assert len(rows) == 2
    first, second = (row.split("\t") for row in rows)
    assert first[1].endswith("/post/111")
    assert first[2] == "111_A.jpg;111_B.jpg"
    assert second[1].endswith("/post/222")
    assert second[2] == "222_C.jpg"
    assert b"\r\r\n" not in (root / "lane1.archive").read_bytes()


def test_keep_rule_keeps_only_the_first_file(tmp_path, monkeypatch):
    rule = parse_rule("example.com keep=1")
    verdict, root = run(
        tmp_path, monkeypatch,
        {"gdl": {"rc": 0, "file": "first.jpg"}},
        rule=rule,
    )

    assert verdict == "OK|gallery-dl"
    row = (root / "lane1.archive").read_text(encoding="utf-8").strip()
    assert row.split("\t")[2] == "first.jpg"


def test_min_and_keep_are_gallery_dl_pre_filters(tmp_path, monkeypatch):
    """The engine should skip what Dredge used to download and delete."""
    rule = parse_rule("example.com engine=gdl min=1M keep=2")
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / "dest", dry_run=False)
    calls: list[list[str]] = []

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None, watch=None):
        calls.append(list(args))
        dest = Path(args[args.index("-d") + 1])
        dest.mkdir(parents=True, exist_ok=True)
        (dest / "clip.mp4").write_bytes(b"x" * 200_000)
        return 0, ""

    monkeypatch.setattr(worker_module, "run", fake)
    worker = Worker(paths, settings, Engines(yt="yt-dlp", gdl="gallery-dl"),
                    knowledge(rule))
    verdict = worker.download(
        "https://example.com/post/1",
        dest=tmp_path / "dest",
        lane_log=tmp_path / "lane1.log",
        result=tmp_path / "lane1.result",
        archive=tmp_path / "lane1.archive",
    )

    assert verdict == "OK|gallery-dl"
    args = calls[0]
    assert args[args.index("--filesize-min") + 1] == str(1024 * 1024)
    assert args[args.index("--range") + 1] == "1-2"


def test_min_and_keep_are_yt_dlp_pre_filters(tmp_path, monkeypatch):
    rule = parse_rule("example.com engine=yt-dlp min=1M keep=2")
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / "dest", dry_run=False)
    calls: list[list[str]] = []
    inner = make_runner({"yt": {"rc": 0, "file": "clip.mp4"}})

    def fake(args, **kwargs):
        calls.append(list(args))
        return inner(args, **kwargs)

    monkeypatch.setattr(worker_module, "run", fake)
    worker = Worker(paths, settings, Engines(yt="yt-dlp", gdl="gallery-dl"),
                    knowledge(rule))
    verdict = worker.download(
        "https://example.com/post/1",
        dest=tmp_path / "dest",
        lane_log=tmp_path / "lane1.log",
        result=tmp_path / "lane1.result",
        archive=tmp_path / "lane1.archive",
    )

    assert verdict.startswith("OK|yt-dlp")
    args = calls[0]
    assert args[args.index("--min-filesize") + 1] == str(1024 * 1024)
    assert args[args.index("--playlist-items") + 1] == "1-2"


def test_a_public_drive_folder_never_touches_the_cookie_jar(tmp_path, monkeypatch):
    """Drive is for public folders, so the anonymous run is the only one.

    A folder not shared with the logged-in account comes back empty when the
    request carries that account's cookies, so the jar must not be used first.
    """
    rule = parse_rule('drive.google.com engine=gdown')
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / 'dest', dry_run=False)
    paths.cookies.parent.mkdir(parents=True, exist_ok=True)
    paths.cookies.write_text('# Netscape HTTP Cookie File\n', encoding='utf-8')
    calls: list[list[str]] = []

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None, watch=None):
        calls.append(list(args))
        folder = Path(args[args.index('-O') + 1]) / 'Folder'
        folder.mkdir(parents=True, exist_ok=True)
        clip = folder / 'clip.mp4'
        if sink:
            sink(f'To: {clip}')
        clip.write_bytes(b'x' * 200_000)
        return 0, 'Download completed'

    monkeypatch.setattr(worker_module, 'run', fake)
    worker = Worker(paths, settings, Engines(gdown='gdown'), knowledge(rule))
    verdict = worker.download(
        'https://drive.google.com/drive/folders/FOLDERID?usp=sharing',
        dest=tmp_path / 'dest',
        lane_log=tmp_path / 'lane1.log',
        result=tmp_path / 'lane1.result',
        archive=tmp_path / 'lane1.archive',
    )

    assert verdict == 'OK|gdown'
    assert len(calls) == 1
    assert '--no-cookies' in calls[0]


def test_a_gdown_folder_stops_a_run_of_refusals_and_retries_with_cookies(
    tmp_path, monkeypatch
):
    """Six concurrent folders used to grind through every refused file first."""
    rule = parse_rule('drive.google.com engine=gdown refusals=8')
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / 'dest', dry_run=False)
    paths.cookies.parent.mkdir(parents=True, exist_ok=True)
    paths.cookies.write_text('# Netscape HTTP Cookie File\n', encoding='utf-8')
    calls: list[str] = []
    watched: list[int] = []

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None,
             stall=None, watch=None):
        calls.append('cookies' if '--cookies' in args else 'anonymous')
        if '--no-cookies' in args:
            for _ in range(20):
                refused = (
                    r"Failed to download E:\Downloads\x\1.png: "
                    "Failed to retrieve file url:"
                )
                watched.append(1)
                if watch is not None and watch(refused):
                    return 1, 'repeated refusals'
            return 1, 'repeated refusals'
        target = Path(args[args.index('-O') + 1]) / 'Folder'
        target.mkdir(parents=True, exist_ok=True)
        clip = target / 'clip.mp4'
        if sink:
            sink(f'To: {clip}')
        clip.write_bytes(b'x' * 200_000)
        return 0, 'Download completed'

    monkeypatch.setattr(worker_module, 'run', fake)
    worker = Worker(paths, settings, Engines(gdown='gdown'), knowledge(rule))
    verdict = worker.download(
        'https://drive.google.com/drive/folders/FOLDERID',
        dest=tmp_path / 'dest',
        lane_log=tmp_path / 'lane1.log',
        result=tmp_path / 'lane1.result',
        archive=tmp_path / 'lane1.archive',
    )

    assert verdict == 'OK|gdown'
    assert calls == ['anonymous', 'cookies']
    # The watcher stopped the anonymous run at the eighth refusal.
    assert len(watched) == 8


def test_a_private_drive_link_falls_back_to_the_cookie_jar(tmp_path, monkeypatch):
    rule = parse_rule('drive.google.com engine=gdown')
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / 'dest', dry_run=False)
    paths.cookies.parent.mkdir(parents=True, exist_ok=True)
    paths.cookies.write_text('# Netscape HTTP Cookie File\n', encoding='utf-8')
    calls: list[list[str]] = []

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None, watch=None):
        calls.append(list(args))
        if '--no-cookies' not in args:
            target = Path(args[args.index('-O') + 1]) / 'Folder'
            target.mkdir(parents=True, exist_ok=True)
            clip = target / 'clip.mp4'
            if sink:
                sink(f'To: {clip}')
            clip.write_bytes(b'x' * 200_000)
            return 0, 'Download completed'
        return 1, "Cannot retrieve the public link of the file."

    monkeypatch.setattr(worker_module, 'run', fake)
    worker = Worker(paths, settings, Engines(gdown='gdown'), knowledge(rule))
    verdict = worker.download(
        'https://drive.google.com/drive/folders/PRIVATEID',
        dest=tmp_path / 'dest',
        lane_log=tmp_path / 'lane1.log',
        result=tmp_path / 'lane1.result',
        archive=tmp_path / 'lane1.archive',
    )

    assert verdict == 'OK|gdown'
    assert len(calls) == 2
    assert '--no-cookies' in calls[0]
    assert '--cookies' in calls[1]


def test_filehost_engine_downloads_into_the_destination(tmp_path, monkeypatch):
    rule = parse_rule('mega.nz engine=megadl')
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / 'dest', dry_run=False)
    targets: list[Path] = []
    stops: list[str | None] = []

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None, watch=None):
        stops.append(stop_on)
        target = Path(args[args.index('--path') + 1])
        targets.append(target)
        (target / 'clip.mp4').write_bytes(b'x' * 200_000)
        return 0, ''

    monkeypatch.setattr(worker_module, 'run', fake)
    worker = Worker(
        paths, settings, Engines(megadl='megatools'), knowledge(rule)
    )
    verdict = worker.download(
        'https://mega.nz/file/abc#key',
        dest=tmp_path / 'dest',
        lane_log=tmp_path / 'lane1.log',
        result=tmp_path / 'lane1.result',
        archive=tmp_path / 'lane1.archive',
    )

    assert verdict == 'OK|megadl'
    assert targets == [tmp_path / 'dest']
    assert stops == [worker_module._QUOTA_STOP]
    assert (tmp_path / 'dest' / 'clip.mp4').exists()
    assert not (paths.state / 'stage').exists()
    assert not (tmp_path / 'dest' / '~fh-lane1').exists()


def test_megadl_lets_megatools_read_mega_ini(tmp_path, monkeypatch):
    rule = parse_rule('mega.nz engine=megadl')
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / 'dest', dry_run=False)
    calls: list[tuple[list[str], object]] = []

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None, watch=None):
        calls.append((list(args), cwd))
        target = Path(args[args.index('--path') + 1])
        target.mkdir(parents=True, exist_ok=True)
        (target / 'clip.mp4').write_bytes(b'x' * 200_000)
        return 0, ''

    monkeypatch.setattr(worker_module, 'run', fake)
    worker = Worker(
        paths, settings, Engines(megadl='megatools'), knowledge(rule)
    )
    verdict = worker.download(
        'https://mega.nz/file/abc#key',
        dest=tmp_path / 'dest',
        lane_log=tmp_path / 'lane1.log',
        result=tmp_path / 'lane1.result',
        archive=tmp_path / 'lane1.archive',
    )

    assert verdict == 'OK|megadl'
    args, cwd = calls[0]
    assert '--ignore-config-file' not in args
    assert '--no-ask-password' in args
    assert cwd == paths.root
    assert paths.mega_ini.parent == cwd


def test_a_mega_login_failure_is_retryable_not_offline(tmp_path, monkeypatch):
    rule = parse_rule('mega.nz engine=megadl')
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / 'dest', dry_run=False)

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None, watch=None):
        return 1, (
            "ERROR: Can't login to mega.nz: API call 'us' failed: "
            "Server returned error ENOENT"
        )

    monkeypatch.setattr(worker_module, 'run', fake)
    worker = Worker(
        paths, settings, Engines(megadl='megatools'), knowledge(rule)
    )
    verdict = worker.download(
        'https://mega.nz/file/abc#key',
        dest=tmp_path / 'dest',
        lane_log=tmp_path / 'lane1.log',
        result=tmp_path / 'lane1.result',
        archive=tmp_path / 'lane1.archive',
    )

    assert verdict == 'FAILED'
    assert 'MEGA rejected the login from mega.ini' in (
        tmp_path / 'lane1.log'
    ).read_text(encoding='utf-8')


def test_mega_existing_file_downloads_new_copy_under_a_free_name(
    tmp_path, monkeypatch
):
    rule = parse_rule('mega.nz engine=megadl')
    paths = Paths(tmp_path)
    dest = tmp_path / 'dest'
    dest.mkdir()
    existing = dest / 'clip.mp4'
    existing.write_bytes(b'old')
    settings = Settings.load(paths, dest_default=dest, dry_run=False)
    calls: list[list[str]] = []

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None, watch=None):
        calls.append(list(args))
        target = Path(args[args.index('--path') + 1])
        if target.is_dir():
            out_file = target / 'clip.mp4'
            if out_file.exists():
                return 1, (
                    "ERROR: Download failed for 'https://mega.nz/file/abc#key': "
                    f"Local file already exists: {out_file}"
                )
            out_file.write_bytes(b'n' * 200_000)
            return 0, ''
        if target.exists():
            return 1, (
                "ERROR: Download failed for 'https://mega.nz/file/abc#key': "
                f"File already exists: {target}"
            )
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b'n' * 200_000)
        return 0, ''

    monkeypatch.setattr(worker_module, 'run', fake)
    worker = Worker(
        paths, settings, Engines(megadl='megatools'), knowledge(rule)
    )
    verdict = worker.download(
        'https://mega.nz/file/abc#key',
        dest=dest,
        lane_log=tmp_path / 'lane1.log',
        result=tmp_path / 'lane1.result',
        archive=tmp_path / 'lane1.archive',
    )

    assert verdict == 'OK|megadl'
    assert len(calls) == 2
    assert calls[1][calls[1].index('--path') + 1] == str(dest / 'clip (1).mp4')
    assert existing.read_bytes() == b'old'
    assert (dest / 'clip (1).mp4').read_bytes() == b'n' * 200_000
    row = (tmp_path / 'lane1.archive').read_text(encoding='utf-8')
    assert 'clip (1).mp4' in row
    assert 'clip.mp4' not in row
    log = (tmp_path / 'lane1.log').read_text(encoding='utf-8')
    assert '[auto-rename] new copy will be saved as clip (1).mp4' in log


def test_mega_folder_existing_files_are_skipped_by_the_engine(
    tmp_path, monkeypatch
):
    """megatools skips existing files, downloads the rest and exits 1.

    Dredge records both the skipped existing files and the new files and
    concludes the link; it must not move files aside or retry the folder.
    """
    rule = parse_rule('mega.nz engine=megadl')
    paths = Paths(tmp_path)
    dest = tmp_path / 'dest'
    dest.mkdir()
    existing = dest / 'clip.mp4'
    existing.write_bytes(b'old')
    settings = Settings.load(paths, dest_default=dest, dry_run=False)
    calls: list[list[str]] = []

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None, watch=None):
        calls.append(list(args))
        target = Path(args[args.index('--path') + 1])
        out_file = target / 'clip.mp4'
        fresh = target / 'new.png'
        assert out_file.exists()
        if not fresh.exists():
            fresh.write_bytes(b'n' * 200_000)
        return 1, f"ERROR: File already exists at {out_file}"

    monkeypatch.setattr(worker_module, 'run', fake)
    worker = Worker(
        paths, settings, Engines(megadl='megatools'), knowledge(rule)
    )
    verdict = worker.download(
        'https://mega.nz/folder/abc#key',
        dest=dest,
        lane_log=tmp_path / 'lane1.log',
        result=tmp_path / 'lane1.result',
        archive=tmp_path / 'lane1.archive',
    )

    assert verdict == 'OK|megadl'
    assert len(calls) == 1
    assert existing.read_bytes() == b'old'
    assert not (dest / 'clip (1).mp4').exists()
    row = (tmp_path / 'lane1.archive').read_text(encoding='utf-8')
    assert 'clip.mp4' in row and 'new.png' in row
    log = (tmp_path / 'lane1.log').read_text(encoding='utf-8')
    assert '1 existing file(s) skipped by megatools' in log
    assert '[auto-rename]' not in log


def test_a_mega_folder_of_existing_files_still_concludes_the_link(
    tmp_path, monkeypatch
):
    rule = parse_rule('mega.nz engine=megadl')
    paths = Paths(tmp_path)
    dest = tmp_path / 'dest'
    dest.mkdir()
    existing = dest / 'clip.mp4'
    existing.write_bytes(b'old')
    settings = Settings.load(paths, dest_default=dest, dry_run=False)
    calls: list[list[str]] = []

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None, watch=None):
        calls.append(list(args))
        target = Path(args[args.index('--path') + 1])
        return 1, f"ERROR: File already exists at {target / 'clip.mp4'}"

    monkeypatch.setattr(worker_module, 'run', fake)
    worker = Worker(
        paths, settings, Engines(megadl='megatools'), knowledge(rule)
    )
    verdict = worker.download(
        'https://mega.nz/folder/abc#key',
        dest=dest,
        lane_log=tmp_path / 'lane1.log',
        result=tmp_path / 'lane1.result',
        archive=tmp_path / 'lane1.archive',
    )

    assert verdict == 'OK|megadl'
    assert len(calls) == 1
    assert existing.read_bytes() == b'old'
    assert 'clip.mp4' in (tmp_path / 'lane1.archive').read_text(encoding='utf-8')


def test_a_mega_folder_records_existing_files_in_subfolders(tmp_path, monkeypatch):
    """A folder tree's existing files live below the destination root.

    The single-file direct-child guard must not drop them: that made every
    pass of a fully downloaded MEGA folder fail and retry forever.
    """
    rule = parse_rule("mega.nz engine=megadl")
    paths = Paths(tmp_path)
    base = tmp_path / "dest"
    override = base / "ONIKU123"
    settings = Settings.load(paths, dest_default=base, dry_run=False)
    key = "0123456789abcdefghijkl"
    url = f"https://mega.nz/folder/AbCdEf12#{key}"
    listing = (
        f"{url} sample/\n"
        f"{url}/file/JoMmDbwD sample/WIP/homhikaWIP3.png\n"
    )
    expected = override / "sample [AbCdEf12]"
    existing = expected / "WIP" / "homhikaWIP3.png"
    existing.parent.mkdir(parents=True)
    existing.write_bytes(b"old")

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None,
             stall=None, watch=None):
        if "--list" in args:
            return 0, listing
        assert Path(args[args.index("--path") + 1]) == expected
        return 1, f"ERROR: File already exists at {existing}"

    monkeypatch.setattr(worker_module, "run", fake)
    worker = Worker(
        paths, settings, Engines(megadl="megatools"), knowledge(rule),
    )
    verdict = worker.download(
        url,
        dest=override,
        base_dest=base,
        lane_log=tmp_path / "lane1.log",
        result=tmp_path / "lane1.result",
        archive=tmp_path / "lane1.archive",
    )

    assert verdict == "OK|megadl"
    assert existing.read_bytes() == b"old"
    log = (tmp_path / "lane1.log").read_text(encoding="utf-8")
    assert "1 existing file(s) skipped by megatools" in log
    fields = (tmp_path / "lane1.archive").read_text(encoding="utf-8").strip().split("\t")
    assert fields[2] == "homhikaWIP3.png"


def test_single_file_auto_rename_stops_at_the_watchdog(tmp_path, monkeypatch):
    rule = parse_rule('mega.nz engine=megadl')
    paths = Paths(tmp_path)
    dest = tmp_path / 'dest'
    dest.mkdir()
    (dest / 'clip.mp4').write_bytes(b'old')
    settings = Settings.load(paths, dest_default=dest, dry_run=False)
    calls: list[list[str]] = []

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None, watch=None):
        calls.append(list(args))
        target = Path(args[args.index('--path') + 1])
        conflict = target / 'clip.mp4' if target.is_dir() else target
        conflict.parent.mkdir(parents=True, exist_ok=True)
        conflict.write_bytes(b'x')
        return 1, (
            "ERROR: Download failed for 'https://mega.nz/file/abc#key': "
            f"File already exists: {conflict}"
        )

    monkeypatch.setattr(worker_module, 'run', fake)
    worker = Worker(
        paths, settings, Engines(megadl='megatools'), knowledge(rule)
    )
    verdict = worker.download(
        'https://mega.nz/file/abc#key',
        dest=dest,
        lane_log=tmp_path / 'lane1.log',
        result=tmp_path / 'lane1.result',
        archive=tmp_path / 'lane1.archive',
    )

    assert verdict == 'FAILED'
    assert len(calls) == 1 + worker_module._AUTO_RENAME_WATCHDOG
    log = (tmp_path / 'lane1.log').read_text(encoding='utf-8')
    assert '[auto-rename watchdog] stopped after 3 retries' in log


def test_a_mega_file_link_records_only_its_own_file(tmp_path, monkeypatch):
    """A concurrent lane's file in the destination root is not this link's."""
    rule = parse_rule('mega.nz engine=megadl')
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / 'dest', dry_run=False)

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None, watch=None):
        target = Path(args[args.index('--path') + 1])
        (target / 'clip.mp4').write_bytes(b'x' * 200_000)
        other = target / 'other_lane'
        other.mkdir()
        (other / 'photo.jpg').write_bytes(b'y' * 1_000)
        return 0, ''

    monkeypatch.setattr(worker_module, 'run', fake)
    worker = Worker(
        paths, settings, Engines(megadl='megatools'), knowledge(rule)
    )
    verdict = worker.download(
        'https://mega.nz/file/abc#key',
        dest=tmp_path / 'dest',
        lane_log=tmp_path / 'lane1.log',
        result=tmp_path / 'lane1.result',
        archive=tmp_path / 'lane1.archive',
    )

    assert verdict == 'OK|megadl'
    row = (tmp_path / 'lane1.archive').read_text(encoding='utf-8')
    assert 'clip.mp4' in row
    assert 'photo.jpg' not in row


def test_a_killed_mega_download_keeps_its_partial_file(tmp_path, monkeypatch):
    rule = parse_rule('mega.nz engine=megadl')
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / 'dest', dry_run=False)

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None, watch=None):
        target = Path(args[args.index('--path') + 1])
        (target / '.megatmp.ABC123').write_bytes(b'x' * 4096)
        return 1, 'WARNING: chunk download failed (Server returned 509 (over quota))'

    monkeypatch.setattr(worker_module, 'run', fake)
    worker = Worker(
        paths, settings, Engines(megadl='megatools'), knowledge(rule)
    )
    verdict = worker.download(
        'https://mega.nz/file/abc#key',
        dest=tmp_path / 'dest',
        lane_log=tmp_path / 'lane1.log',
        result=tmp_path / 'lane1.result',
        archive=tmp_path / 'lane1.archive',
    )

    assert verdict == 'QUOTA|mega.nz'
    assert (tmp_path / 'dest' / '.megatmp.ABC123').exists()
    log = (tmp_path / 'lane1.log').read_text(encoding='utf-8')
    assert 'partial data kept' in log


def test_gallery_dl_skip_lines_are_not_a_download(tmp_path, monkeypatch):
    """A file the engine skipped is not recorded: downloads.tsv is the record."""
    dest = tmp_path / 'dest'
    dest.mkdir()
    clip = dest / 'clip.mp4'
    clip.write_bytes(b'x' * 200_000)

    verdict, root = run(tmp_path, monkeypatch, {
        'gdl': {'rc': 0, 'text': f'# {clip}'},
    })

    assert verdict == 'OK|gallery-dl'
    record = root / 'lane1.archive'
    assert not record.exists() or 'clip.mp4' not in record.read_text(encoding='utf-8')


def test_gallery_dl_reported_file_is_recorded_despite_a_nonzero_exit(
    tmp_path, monkeypatch
):
    """A file the engine reported is a download even if the process failed.

    A pixiv ugoira is fetched as a zip and converted to .webm afterwards; the
    conversion prints nothing, so a stall kill leaves a clean log, a finished
    file and a non-zero exit code. The engine's own report is the record.
    """
    verdict, root = run(tmp_path, monkeypatch, {
        'gdl': {'rc': 1, 'files': ['clip.webm'], 'size': 4096},
    })

    assert verdict == 'OK|gallery-dl'
    row = (root / 'lane1.archive').read_text(encoding='utf-8')
    assert 'clip.webm' in row
    assert '4096' in row


def test_gallery_dl_archived_file_missing_here_is_not_recorded(
    tmp_path, monkeypatch
):
    """An archive row whose file is gone must not mark the post as downloaded."""
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / "dest", dry_run=False)
    calls: list[list[str]] = []

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None, watch=None):
        calls.append(list(args))
        text = "# G:\\Downloads\\old\\clip.mp4"
        if sink:
            sink(text)
        return 0, text

    monkeypatch.setattr(worker_module, "run", fake)
    worker = Worker(paths, settings, Engines(gdl="gallery-dl"), knowledge())
    verdict = worker.download(
        "https://example.com/post/1",
        dest=tmp_path / "dest",
        lane_log=tmp_path / "lane1.log",
        result=tmp_path / "lane1.result",
        archive=tmp_path / "lane1.archive",
    )

    assert len(calls) == 1          # no retry: the record, not the disk, decides
    assert "archive=null" in calls[0]
    assert verdict == "OK|gallery-dl"   # handled, nothing written, nothing recorded
    record = tmp_path / "lane1.archive"
    assert not record.exists() or not record.read_text(encoding="utf-8").strip()


def test_a_mega_folder_uses_megatools_default_layout(tmp_path, monkeypatch):
    """A MEGA folder drops into the destination, so the queue line names the author."""
    rule = parse_rule("mega.nz engine=megadl")
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / "dest", dry_run=False)
    targets: list[Path] = []
    author_dir = tmp_path / "dest" / "Some Author"

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None, watch=None):
        target = Path(args[args.index("--path") + 1])
        targets.append(target)
        (target / "clip.mp4").write_bytes(b"x" * 200_000)
        return 0, ""

    monkeypatch.setattr(worker_module, "run", fake)
    worker = Worker(
        paths, settings, Engines(megadl="megatools"), knowledge(rule),
        filehosts=("mega.nz",),
    )
    verdict = worker.download(
        "https://mega.nz/folder/AbCdEf12#key",
        dest=author_dir,
        lane_log=tmp_path / "lane1.log",
        result=tmp_path / "lane1.result",
        archive=tmp_path / "lane1.archive",
    )

    assert verdict == "OK|megadl"
    assert targets == [author_dir]
    assert (author_dir / "clip.mp4").exists()


def test_a_mega_folder_uses_its_server_name_and_handle(tmp_path, monkeypatch):
    rule = parse_rule("mega.nz engine=megadl")
    paths = Paths(tmp_path)
    base = tmp_path / "dest"
    override = base / "Hurry-Workshop" / "176199106"
    settings = Settings.load(paths, dest_default=base, dry_run=False)
    key = "0123456789abcdefghijkl"
    url = f"https://mega.nz/folder/AbCdEf12#{key}"
    listing = (
        f"https://mega.nz/folder/AbCdEf12#{key} who is she/\n"
        f"https://mega.nz/folder/AbCdEf12#{key}/file/JoMmDbwD "
        "who is she/who is she ntl.mp4\n"
    )
    calls: list[tuple[list[str], object]] = []
    expected = override / "who is she [AbCdEf12]"

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None,
             stall=None, watch=None):
        calls.append((list(args), cwd))
        if "--list" in args:
            assert args[-1] == url
            return 0, listing
        target = Path(args[args.index("--path") + 1])
        assert target == expected
        (target / "clip.mp4").write_bytes(b"x" * 200_000)
        return 0, ""

    monkeypatch.setattr(worker_module, "run", fake)
    worker = Worker(
        paths, settings, Engines(megadl="megatools"), knowledge(rule),
    )
    verdict = worker.download(
        url,
        dest=override,
        base_dest=base,
        lane_log=tmp_path / "lane1.log",
        result=tmp_path / "lane1.result",
        archive=tmp_path / "lane1.archive",
    )

    assert verdict == "OK|megadl"
    assert (expected / "clip.mp4").exists()
    assert not (override / "clip.mp4").exists()
    assert calls[0][0] == ["megatools", "dl", "--list", "--no-ask-password", url]
    assert calls[0][1] == paths.root
    log = (tmp_path / "lane1.log").read_text(encoding="utf-8")
    assert "[mega-name] who is she [AbCdEf12]" in log
    fields = (tmp_path / "lane1.archive").read_text(encoding="utf-8").strip().split("\t")
    assert fields[2] == "clip.mp4"
    assert fields[4] == "Hurry-Workshop\\176199106\\who is she [AbCdEf12]"


def test_a_mega_subfolder_uses_the_root_name_and_its_subfolder_path(
    tmp_path, monkeypatch
):
    rule = parse_rule("mega.nz engine=megadl")
    paths = Paths(tmp_path)
    base = tmp_path / "dest"
    override = base / "Hurry-Workshop"
    settings = Settings.load(paths, dest_default=base, dry_run=False)
    key = "0123456789abcdefghijkl"
    root_url = f"https://mega.nz/folder/AbCdEf12#{key}"
    sub_url = f"{root_url}/folder/Sub12345"
    root_listing = (
        f"{root_url} who is she/\n"
        f"{sub_url} who is she/Extras/\n"
        f"{root_url}/file/JoMmDbwD who is she/Extras/clip.mp4\n"
    )
    sub_listing = (
        f"{sub_url} Extras/\n"
        f"{root_url}/file/JoMmDbwD Extras/clip.mp4\n"
    )
    calls: list[list[str]] = []
    expected = override / "who is she [AbCdEf12]" / "Extras"

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None,
             stall=None, watch=None):
        calls.append(list(args))
        if "--list" in args:
            return 0, (root_listing if args[-1] == root_url else sub_listing)
        target = Path(args[args.index("--path") + 1])
        assert target == expected
        (target / "clip.mp4").write_bytes(b"x" * 200_000)
        return 0, ""

    monkeypatch.setattr(worker_module, "run", fake)
    worker = Worker(
        paths, settings, Engines(megadl="megatools"), knowledge(rule),
    )
    verdict = worker.download(
        sub_url,
        dest=override,
        base_dest=base,
        lane_log=tmp_path / "lane1.log",
        result=tmp_path / "lane1.result",
        archive=tmp_path / "lane1.archive",
    )

    assert verdict == "OK|megadl"
    assert (expected / "clip.mp4").exists()
    assert calls[0][-1] == sub_url
    assert calls[1][-1] == root_url
    assert calls[2][-1] == sub_url
    fields = (
        (tmp_path / "lane1.archive").read_text(encoding="utf-8").strip().split("\t")
    )
    assert fields[4] == "Hurry-Workshop\\who is she [AbCdEf12]\\Extras"


def test_a_mega_folder_keeps_the_queue_destination_when_listing_fails(
    tmp_path, monkeypatch
):
    rule = parse_rule("mega.nz engine=megadl")
    paths = Paths(tmp_path)
    base = tmp_path / "dest"
    override = base / "Hurry-Workshop" / "176199106"
    settings = Settings.load(paths, dest_default=base, dry_run=False)
    key = "0123456789abcdefghijkl"
    url = f"https://mega.nz/folder/AbCdEf12#{key}"

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None,
             stall=None, watch=None):
        if "--list" in args:
            return 1, f"ERROR: Can't list '{url}': Invalid folder key"
        target = Path(args[args.index("--path") + 1])
        assert target == override
        (target / "clip.mp4").write_bytes(b"x" * 200_000)
        return 0, ""

    monkeypatch.setattr(worker_module, "run", fake)
    worker = Worker(
        paths, settings, Engines(megadl="megatools"), knowledge(rule),
    )
    verdict = worker.download(
        url,
        dest=override,
        base_dest=base,
        lane_log=tmp_path / "lane1.log",
        result=tmp_path / "lane1.result",
        archive=tmp_path / "lane1.archive",
    )

    assert verdict == "OK|megadl"
    assert (override / "clip.mp4").exists()
    log = (tmp_path / "lane1.log").read_text(encoding="utf-8")
    assert "dl --list failed (exit 1) - keeping current destination" in log
    fields = (tmp_path / "lane1.archive").read_text(encoding="utf-8").strip().split("\t")
    assert fields[4] == "Hurry-Workshop\\176199106"


def test_gallery_dl_uses_the_ytdlp_display_name_for_the_author_folder(
    tmp_path, monkeypatch
):
    rule = parse_rule("iwara.tv engine=gdl author=yt-dlp")
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / "dest", dry_run=False)
    calls: list[list[str]] = []

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None, watch=None):
        calls.append(list(args))
        if "--print" in args:
            return 0, "マレーバク大佐\n"
        dest = tmp_path / "dest"
        target = dest / "マレーバク大佐"
        target.mkdir(parents=True, exist_ok=True)
        clip = target / "clip.mp4"
        clip.write_bytes(b"x" * 200_000)
        for index, arg in enumerate(args):
            if arg == "--Print-to-file" and index + 2 < len(args):
                manifest = Path(args[index + 2])
                manifest.parent.mkdir(parents=True, exist_ok=True)
                manifest.write_text(str(clip), encoding="utf-8")
        return 0, ""

    monkeypatch.setattr(worker_module, "run", fake)
    worker = Worker(
        paths, settings, Engines(yt="yt-dlp", gdl="gallery-dl"), knowledge(rule)
    )
    verdict = worker.download(
        "https://www.iwara.tv/video/abc",
        dest=tmp_path / "dest",
        lane_log=tmp_path / "lane1.log",
        result=tmp_path / "lane1.result",
        archive=tmp_path / "lane1.archive",
    )

    assert verdict == "OK|gallery-dl"
    assert any(
        "directory=マレーバク大佐" in arg for call in calls for arg in call
    )
    assert (tmp_path / "dest" / "マレーバク大佐" / "clip.mp4").is_file()


def test_engine_yt_dlp_tries_yt_dlp_before_gallery_dl(tmp_path, monkeypatch):
    rule = parse_rule("example.com engine=yt-dlp yt=--write-description")
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / "dest", dry_run=False)
    calls: list[list[str]] = []

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None, watch=None):
        calls.append(list(args))
        if "gallery-dl" in Path(str(args[0])).stem:
            return 0, ""
        dest = Path(args[args.index("-P") + 1])
        clip = dest / "clip.mp4"
        dest.mkdir(parents=True, exist_ok=True)
        clip.write_bytes(b"x" * 200_000)
        for index, arg in enumerate(args):
            if arg == "--print-to-file" and index + 2 < len(args):
                manifest = Path(args[index + 2])
                manifest.parent.mkdir(parents=True, exist_ok=True)
                manifest.write_text(str(clip), encoding="utf-8")
        return 0, ""

    monkeypatch.setattr(worker_module, "run", fake)
    worker = Worker(
        paths, settings, Engines(yt="yt-dlp", gdl="gallery-dl"), knowledge(rule)
    )
    verdict = worker.download(
        "https://example.com/post/1",
        dest=tmp_path / "dest",
        lane_log=tmp_path / "lane1.log",
        result=tmp_path / "lane1.result",
        archive=tmp_path / "lane1.archive",
    )

    assert verdict == "OK|yt-dlp"
    assert not any("gallery-dl" in Path(str(call[0])).stem for call in calls)
    assert any(
        "--write-description" in call
        for call in calls
        if "gallery-dl" not in Path(str(call[0])).stem
    )


def test_refresh_uses_gallery_dl_archive_without_no_skip(tmp_path, monkeypatch):
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / "dest", dry_run=False)
    calls: list[list[str]] = []
    runner = make_runner({"gdl": {"rc": 0, "file": "clip.jpg"}})

    def fake(args, **kwargs):
        calls.append(list(args))
        return runner(args, **kwargs)

    monkeypatch.setattr(worker_module, "run", fake)
    worker = Worker(
        paths, settings, Engines(yt="yt-dlp", gdl="gallery-dl"), knowledge()
    )
    verdict = worker.download(
        "https://example.com/post/1",
        dest=tmp_path / "dest",
        refresh=True,
        lane_log=tmp_path / "lane1.log",
        result=tmp_path / "lane1.result",
        archive=tmp_path / "lane1.archive",
    )

    gdl = next(
        call for call in calls
        if "gallery-dl" in Path(str(call[0])).stem
    )
    assert verdict == "OK|gallery-dl"
    assert "--no-skip" not in gdl
    assert "--download-archive" not in gdl


def test_refresh_forces_yt_dlp_to_overwrite(tmp_path, monkeypatch):
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / "dest", dry_run=False)
    calls: list[list[str]] = []
    runner = make_runner({
        "gdl": {"rc": 1, "text": "ERROR: Unsupported URL"},
        "yt": {"rc": 0, "file": "clip.mp4"},
    })

    def fake(args, **kwargs):
        calls.append(list(args))
        return runner(args, **kwargs)

    monkeypatch.setattr(worker_module, "run", fake)
    worker = Worker(
        paths, settings, Engines(yt="yt-dlp", gdl="gallery-dl"), knowledge()
    )
    verdict = worker.download(
        "https://example.com/post/1",
        dest=tmp_path / "dest",
        refresh=True,
        lane_log=tmp_path / "lane1.log",
        result=tmp_path / "lane1.result",
        archive=tmp_path / "lane1.archive",
    )

    yt_calls = [
        call for call in calls
        if "gallery-dl" not in Path(str(call[0])).stem
    ]
    assert verdict == "OK|yt-dlp"
    assert any("--force-overwrites" in call for call in yt_calls)


def test_engine_yt_dlp_never_falls_through(tmp_path, monkeypatch):
    """engine= names one engine: a failure is FAILED, not a walk down the chain.

    Without the pin the same failure retries as the all-extractor pass and
    gallery-dl was already tried first - attempts that can only repeat the
    answer, which is what made every iwara file look like it "used" several
    engines.
    """
    rule = parse_rule("example.com engine=yt-dlp")
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / "dest", dry_run=False)
    calls: list[list[str]] = []

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None, watch=None):
        calls.append(list(args))
        return 1, "ERROR: aria2c exited with code 1"

    monkeypatch.setattr(worker_module, "run", fake)
    worker = Worker(
        paths, settings, Engines(yt="yt-dlp", gdl="gallery-dl"), knowledge(rule)
    )
    verdict = worker.download(
        "https://example.com/post/1",
        dest=tmp_path / "dest",
        lane_log=tmp_path / "lane1.log",
        result=tmp_path / "lane1.result",
        archive=tmp_path / "lane1.archive",
    )

    assert verdict == "FAILED"
    assert len(calls) == 1
    assert not any("gallery-dl" in Path(str(call[0])).stem for call in calls)


def test_engine_gdl_never_falls_through(tmp_path, monkeypatch):
    rule = parse_rule("example.com engine=gdl")
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / "dest", dry_run=False)
    calls: list[list[str]] = []

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None, watch=None):
        calls.append(list(args))
        if "gallery-dl" in Path(str(args[0])).stem:
            return 1, "ERROR: Unsupported URL"
        dest = Path(args[args.index("-P") + 1])
        dest.mkdir(parents=True, exist_ok=True)
        (dest / "clip.mp4").write_bytes(b"x" * 200_000)
        return 0, ""

    monkeypatch.setattr(worker_module, "run", fake)
    worker = Worker(
        paths, settings, Engines(yt="yt-dlp", gdl="gallery-dl"), knowledge(rule)
    )
    verdict = worker.download(
        "https://example.com/post/1",
        dest=tmp_path / "dest",
        lane_log=tmp_path / "lane1.log",
        result=tmp_path / "lane1.result",
        archive=tmp_path / "lane1.archive",
    )

    assert verdict == "FAILED"
    assert len(calls) == 1
    assert "gallery-dl" in Path(str(calls[0][0])).stem


def test_engine_megadl_never_falls_through(tmp_path, monkeypatch):
    rule = parse_rule("mega.nz engine=megadl")
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / "dest", dry_run=False)
    calls: list[list[str]] = []

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None, watch=None):
        calls.append(list(args))
        if "megatools" in str(args[0]):
            return 1, "ERROR: 509 bandwidth limit exceeded"
        dest = Path(args[args.index("-P") + 1])
        dest.mkdir(parents=True, exist_ok=True)
        (dest / "clip.mp4").write_bytes(b"x" * 200_000)
        return 0, ""

    monkeypatch.setattr(worker_module, "run", fake)
    worker = Worker(
        paths,
        settings,
        Engines(yt="yt-dlp", gdl="gallery-dl", megadl="megatools"),
        knowledge(rule),
    )
    verdict = worker.download(
        "https://mega.nz/file/abc#key",
        dest=tmp_path / "dest",
        lane_log=tmp_path / "lane1.log",
        result=tmp_path / "lane1.result",
        archive=tmp_path / "lane1.archive",
    )

    assert verdict == "FAILED"
    assert len(calls) == 1
    assert "megatools" in str(calls[0][0])


def test_unpinned_host_still_walks_the_chain(tmp_path, monkeypatch):
    """No engine= in sites.txt means the cascade is still the default."""
    verdict, _root = run(tmp_path, monkeypatch, {
        "gdl": {"rc": 1, "text": "ERROR: Unsupported URL"},
        "yt": {"rc": 0, "file": "clip.mp4"},
    })

    assert verdict == "OK|yt-dlp"


def test_a_filepath_template_beats_the_site_template(tmp_path, monkeypatch):
    """A queued destination is handed over as a full -o template."""
    rule = parse_rule("example.com tpl=%(uploader)s/%(title)s.%(ext)s")
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / "dest", dry_run=False)
    calls: list[list[str]] = []
    runner = make_runner({"gdl": {"rc": 1, "text": "ERROR: Unsupported URL"},
                          "yt": {"rc": 0, "file": "clip.mp4"}})

    def fake(args, **kwargs):
        calls.append(list(args))
        return runner(args, **kwargs)

    monkeypatch.setattr(worker_module, "run", fake)
    worker = Worker(paths, settings, Engines(yt="yt-dlp", gdl="gallery-dl"),
                    knowledge(rule))
    wanted = str(tmp_path / "dest" / "Author" / settings.tpl_flat)
    verdict = worker.download(
        "https://example.com/post/1",
        dest=tmp_path / "dest" / "Author",
        flat=True,
        dest_tpl=wanted,
        lane_log=tmp_path / "lane1.log",
        result=tmp_path / "lane1.result",
        archive=tmp_path / "lane1.archive",
    )

    assert verdict == "OK|yt-dlp"
    yt = next(call for call in calls if "gallery-dl" not in Path(str(call[0])).stem)
    assert yt[yt.index("-o") + 1] == wanted


def test_an_expanded_listing_keeps_the_queued_destination(tmp_path, monkeypatch):
    rule = parse_rule("example.com list=^/user/")
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / "dest", dry_run=False)

    def fake(args, **kwargs):
        return 0, "https://example.com/post/1\nhttps://example.com/post/2\n"

    monkeypatch.setattr(worker_module, "run", fake)
    worker = Worker(paths, settings, Engines(yt="yt-dlp", gdl="gallery-dl"),
                    knowledge(rule))
    verdict = worker.download(
        "https://example.com/user/x",
        dest=tmp_path / "dest",
        queue_spec="Some Author",
        lane_log=tmp_path / "lane1.log",
        result=tmp_path / "lane1.result",
        archive=tmp_path / "lane1.archive",
    )

    assert verdict == "OK|expanded"
    staged = paths.staged_queue.read_text(encoding="utf-8").splitlines()
    assert staged == [
        "https://example.com/post/1\tSome Author",
        "https://example.com/post/2\tSome Author",
    ]


def test_the_gdown_engine_downloads_into_the_destination(tmp_path, monkeypatch):
    rule = parse_rule("drive.google.com engine=gdown")
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / "dest", dry_run=False)
    calls: list[list[str]] = []

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None, watch=None):
        calls.append(list(args))
        target = Path(args[args.index("-O") + 1].rstrip("\\/"))
        target.mkdir(parents=True, exist_ok=True)
        (target / "clip.mp4").write_bytes(b"x" * 200_000)
        return 0, ""

    monkeypatch.setattr(worker_module, "run", fake)
    worker = Worker(paths, settings, Engines(gdown="gdown"), knowledge(rule))
    verdict = worker.download(
        "https://drive.google.com/file/d/17fkE2_NsaPmF10FZfbUxXdWzrPiLeMAv/view",
        dest=tmp_path / "dest",
        lane_log=tmp_path / "lane1.log",
        result=tmp_path / "lane1.result",
        archive=tmp_path / "lane1.archive",
    )

    assert verdict == "OK|gdown"
    argv = calls[0]
    assert argv[0] == "gdown"
    assert argv[1:3] == ["-c", "--retries"]
    assert argv[argv.index("-O") + 1].endswith(os.sep)
    # gdown 7 ships a current browser User-Agent; Dredge does not override it.
    assert "--user-agent" not in argv
    assert (tmp_path / "dest" / "clip.mp4").is_file()


def test_a_drive_folder_link_uses_the_folder_name_gdown_created(tmp_path, monkeypatch):
    rule = parse_rule("drive.google.com engine=gdown")
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / "dest", dry_run=False)
    calls: list[list[str]] = []

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None, watch=None):
        calls.append(list(args))
        target = Path(args[args.index("-O") + 1]) / "olaol"
        target.mkdir(parents=True, exist_ok=True)
        clip = target / "clip.mp4"
        if sink:
            sink(f"To: {clip}")
        clip.write_bytes(b"x" * 200_000)
        return 0, ""

    monkeypatch.setattr(worker_module, "run", fake)
    worker = Worker(paths, settings, Engines(gdown="gdown"), knowledge(rule))
    verdict = worker.download(
        "https://drive.google.com/drive/folders/15uNXeRBIhVvZJIhL4yTw4IsStMhUaaxl",
        dest=tmp_path / "dest",
        lane_log=tmp_path / "lane1.log",
        result=tmp_path / "lane1.result",
        archive=tmp_path / "lane1.archive",
    )

    assert verdict == "OK|gdown"
    assert calls[0][calls[0].index("-O") + 1] == str(tmp_path / "dest") + os.sep
    assert (tmp_path / "dest" / "olaol" / "clip.mp4").is_file()


def test_a_drive_file_with_no_extension_is_still_a_download(tmp_path, monkeypatch):
    """Drive keeps whatever name it was given, and plenty carry no extension."""
    rule = parse_rule("drive.google.com engine=gdown")
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / "dest", dry_run=False)

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None, watch=None):
        folder = Path(args[args.index("-O") + 1]) / "olaol"
        folder.mkdir(parents=True, exist_ok=True)
        clip = folder / "60FPS_LOWBIT"
        if sink:
            sink(f"To: {clip}")
        clip.write_bytes(b"x" * 200_000)
        return 0, ""

    monkeypatch.setattr(worker_module, "run", fake)
    worker = Worker(paths, settings, Engines(gdown="gdown"), knowledge(rule))
    verdict = worker.download(
        "https://drive.google.com/drive/folders/15uNXeRBIhVvZJIhL4yTw4IsStMhUaaxl",
        dest=tmp_path / "dest",
        lane_log=tmp_path / "lane1.log",
        result=tmp_path / "lane1.result",
        archive=tmp_path / "lane1.archive",
    )

    assert verdict == "OK|gdown"
    row = (tmp_path / "lane1.archive").read_text(encoding="utf-8")
    assert "60FPS_LOWBIT" in row


def test_a_filehost_lane_ignores_files_another_lane_wrote(tmp_path, monkeypatch):
    """The destination root is shared, so only what this engine wrote counts."""
    rule = parse_rule("drive.google.com engine=gdown")
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / "dest", dry_run=False)

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None, watch=None):
        folder = Path(args[args.index("-O") + 1]) / "olaol"
        folder.mkdir(parents=True, exist_ok=True)
        mine = folder / "mine.mp4"
        if sink:
            sink(f"To: {mine}")
        mine.write_bytes(b"x" * 200_000)
        # Another lane, another link, the same destination root.
        other = tmp_path / "dest" / "Phel" / "159011225"
        other.mkdir(parents=True, exist_ok=True)
        (other / "theirs.jpg").write_bytes(b"x" * 1000)
        return 0, ""

    monkeypatch.setattr(worker_module, "run", fake)
    worker = Worker(paths, settings, Engines(gdown="gdown"), knowledge(rule))
    verdict = worker.download(
        "https://drive.google.com/drive/folders/15uNXeRBIhVvZJIhL4yTw4IsStMhUaaxl",
        dest=tmp_path / "dest",
        lane_log=tmp_path / "lane1.log",
        result=tmp_path / "lane1.result",
        archive=tmp_path / "lane1.archive",
    )

    assert verdict == "OK|gdown"
    row = (tmp_path / "lane1.archive").read_text(encoding="utf-8")
    assert "mine.mp4" in row
    assert "theirs.jpg" not in row


def test_a_short_link_is_resolved_before_the_engine_lookup(tmp_path, monkeypatch):
    rule = parse_rule("drive.google.com engine=gdown")
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / "dest", dry_run=False)
    calls: list[list[str]] = []
    final = "https://drive.google.com/drive/folders/15uNXeRBIhVvZJIhL4yTw4IsStMhUaaxl"

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None, watch=None):
        calls.append(list(args))
        folder = Path(args[args.index("-O") + 1]) / "Folder"
        folder.mkdir(parents=True, exist_ok=True)
        clip = folder / "clip.mp4"
        if sink:
            sink(f"To: {clip}")
        clip.write_bytes(b"x" * 200_000)
        return 0, ""

    monkeypatch.setattr(worker_module, "run", fake)
    monkeypatch.setattr(
        worker_module, "resolve_short_url", lambda url, hosts: final
    )
    worker = Worker(
        paths, settings, Engines(gdown="gdown"), knowledge(rule),
        shorteners=("goo.gl",),
    )
    verdict = worker.download(
        "https://goo.gl/jkGHi0",
        dest=tmp_path / "dest",
        lane_log=tmp_path / "lane1.log",
        result=tmp_path / "lane1.result",
        archive=tmp_path / "lane1.archive",
    )

    assert verdict == "OK|gdown"
    assert calls[0][-1] == final
    assert calls[0][calls[0].index("-O") + 1] == str(tmp_path / "dest") + os.sep
    assert (tmp_path / "dest" / "Folder" / "clip.mp4").is_file()


def test_gdown_uses_a_throwaway_copy_of_the_cookies(tmp_path, monkeypatch):
    rule = parse_rule("drive.google.com engine=gdown")
    paths = Paths(tmp_path)
    paths.ensure()
    settings = Settings.load(paths, dest_default=tmp_path / "dest", dry_run=False)
    paths.cookies.parent.mkdir(parents=True, exist_ok=True)
    paths.cookies.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")
    calls: list[list[str]] = []
    contents: list[str] = []

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None, watch=None):
        calls.append(list(args))
        if "--no-cookies" in args:
            return 1, "Cannot retrieve the public link of the file."
        cookie = Path(args[args.index("--cookies") + 1])
        contents.append(cookie.read_text(encoding="utf-8"))
        target = Path(args[args.index("-O") + 1].rstrip("\\/"))
        target.mkdir(parents=True, exist_ok=True)
        (target / "clip.mp4").write_bytes(b"x" * 200_000)
        return 0, ""

    monkeypatch.setattr(worker_module, "run", fake)
    worker = Worker(paths, settings, Engines(gdown="gdown"), knowledge(rule))
    worker.download(
        "https://drive.google.com/file/d/abc/view",
        dest=tmp_path / "dest",
        lane_log=tmp_path / "lane1.log",
        result=tmp_path / "lane1.result",
        archive=tmp_path / "lane1.archive",
    )

    argv = calls[1]
    assert "--no-cookies" in calls[0]
    cookie_file = Path(argv[argv.index("--cookies") + 1])
    assert cookie_file != paths.cookies
    assert contents[0].startswith("# Netscape")
    assert not cookie_file.exists()   # the worker removed its copy


def test_gdown_without_a_cookie_file_asks_for_none(tmp_path, monkeypatch):
    rule = parse_rule("drive.google.com engine=gdown")
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / "dest", dry_run=False)
    calls: list[list[str]] = []

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None, watch=None):
        calls.append(list(args))
        target = Path(args[args.index("-O") + 1].rstrip("\\/"))
        target.mkdir(parents=True, exist_ok=True)
        (target / "clip.mp4").write_bytes(b"x" * 200_000)
        return 0, ""

    monkeypatch.setattr(worker_module, "run", fake)
    worker = Worker(paths, settings, Engines(gdown="gdown"), knowledge(rule))
    worker.download(
        "https://drive.google.com/file/d/abc/view",
        dest=tmp_path / "dest",
        lane_log=tmp_path / "lane1.log",
        result=tmp_path / "lane1.result",
        archive=tmp_path / "lane1.archive",
    )

    assert "--no-cookies" in calls[0]


# -- e-hentai: quality switch and peak hours --------------------------------


def test_peak_window_is_1400_to_2000_utc_on_weekdays():
    tuesday = datetime(2026, 11, 10, tzinfo=UTC)

    assert tuesday.weekday() == 1
    assert peak_ends(tuesday.replace(hour=13, minute=59)) is None
    assert peak_ends(tuesday.replace(hour=14)) == tuesday.replace(hour=20)
    assert peak_ends(tuesday.replace(hour=19, minute=59)) == tuesday.replace(hour=20)
    assert peak_ends(tuesday.replace(hour=20)) is None


def test_peak_window_starts_at_0500_utc_on_sunday():
    sunday = datetime(2026, 11, 15, tzinfo=UTC)

    assert sunday.weekday() == 6
    assert peak_ends(sunday.replace(hour=4, minute=59)) is None
    assert peak_ends(sunday.replace(hour=5)) == sunday.replace(hour=20)


def test_only_the_three_to_twelve_month_window_waits_for_off_peak():
    now = datetime(2026, 11, 10, 15, tzinfo=UTC)       # a Tuesday, inside peak
    end = now.replace(hour=20)

    assert gp_peak_until(now - timedelta(days=180), now) == end
    assert gp_peak_until(now - timedelta(days=30), now) is None    # always free
    assert gp_peak_until(now - timedelta(days=400), now) is None   # always paid
    assert gp_peak_until(None, now) is None
    assert gp_peak_until(now - timedelta(days=180), now.replace(hour=10)) is None


def test_gallery_key_reads_gallery_links_only():
    rule = parse_rule(
        r"exhentai.org gallerykey=/(?:g|mpv)/(\d+)/([0-9a-f]{10})"
    )
    assert gallery_key(
        "https://exhentai.org/g/3342879/0a285f5372/#?page=3", rule
    ) == ("3342879", "0a285f5372")
    assert gallery_key(
        "https://e-hentai.org/g/3342879/0a285f5372/", rule
    ) == ("3342879", "0a285f5372")
    assert gallery_key("https://e-hentai.org/s/7265af9aec/3342879-1", rule) is None


def test_low_quality_asks_gallery_dl_for_the_resized_copy(tmp_path, monkeypatch):
    rule = parse_rule("exhentai.org engine=gdl also=e-hentai.org quality=exhentai")
    paths = Paths(tmp_path)
    settings = Settings.load(
        paths, dest_default=tmp_path / "dest", dry_run=False,
        exhentai_quality="low", save_gp_peak="off",
    )
    calls: list[list[str]] = []

    def fake(args, **kwargs):
        calls.append(list(args))
        dest = Path(args[args.index("-d") + 1])
        dest.mkdir(parents=True, exist_ok=True)
        (dest / "001.jpg").write_bytes(b"x" * 4096)
        return 0, ""

    monkeypatch.setattr(worker_module, "run", fake)
    worker = Worker(paths, settings, Engines(gdl="gallery-dl"), knowledge(rule))
    worker.download(
        "https://exhentai.org/g/3342879/0a285f5372/",
        dest=tmp_path / "dest",
        lane_log=tmp_path / "lane1.log",
        result=tmp_path / "lane1.result",
        archive=tmp_path / "lane1.archive",
    )

    assert "original=false" in calls[0]
    assert "original=true" not in calls[0]


def test_high_quality_pins_the_original_and_stop(tmp_path, monkeypatch):
    rule = parse_rule("exhentai.org engine=gdl also=e-hentai.org quality=exhentai")
    paths = Paths(tmp_path)
    settings = Settings.load(
        paths, dest_default=tmp_path / "dest", dry_run=False,
        exhentai_quality="high", save_gp_peak="off",
    )
    calls: list[list[str]] = []

    def fake(args, **kwargs):
        calls.append(list(args))
        dest = Path(args[args.index("-d") + 1])
        dest.mkdir(parents=True, exist_ok=True)
        (dest / "001.jpg").write_bytes(b"x" * 4096)
        return 0, ""

    monkeypatch.setattr(worker_module, "run", fake)
    worker = Worker(paths, settings, Engines(gdl="gallery-dl"), knowledge(rule))
    worker.download(
        "https://e-hentai.org/g/3342879/0a285f5372/",
        dest=tmp_path / "dest",
        lane_log=tmp_path / "lane1.log",
        result=tmp_path / "lane1.result",
        archive=tmp_path / "lane1.archive",
    )

    assert "original=true" in calls[0]
    assert "gp=stop" in calls[0]
    assert "original=false" not in calls[0]


def test_ugoira_low_uses_the_engine_flag_to_reencode(tmp_path, monkeypatch):
    """--ugoira vp9 replaces the extractor-scoped config postprocessor."""
    rule = parse_rule("pixiv.net engine=gdl quality=ugoira")
    paths = Paths(tmp_path)
    settings = Settings.load(
        paths, dest_default=tmp_path / "dest", dry_run=False,
        ugoira_quality="low",
    )
    calls: list[list[str]] = []

    def fake(args, **kwargs):
        calls.append(list(args))
        dest = Path(args[args.index("-d") + 1])
        dest.mkdir(parents=True, exist_ok=True)
        (dest / "clip.webm").write_bytes(b"x" * 4096)
        return 0, ""

    monkeypatch.setattr(worker_module, "run", fake)
    worker = Worker(paths, settings, Engines(gdl="gallery-dl"), knowledge(rule))
    worker.download(
        "https://www.pixiv.net/artworks/1",
        dest=tmp_path / "dest",
        lane_log=tmp_path / "lane1.log",
        result=tmp_path / "lane1.result",
        archive=tmp_path / "lane1.archive",
    )

    assert "--ugoira" in calls[0]
    assert "vp9" in calls[0]
    assert not any("postprocessors=null" in arg for arg in calls[0])
    assert "ugoira=webm" not in calls[0]


def test_ugoira_high_uses_the_engine_flag_to_keep_quality(tmp_path, monkeypatch):
    rule = parse_rule("pixiv.net engine=gdl quality=ugoira")
    paths = Paths(tmp_path)
    settings = Settings.load(
        paths, dest_default=tmp_path / "dest", dry_run=False,
        ugoira_quality="high",
    )
    calls: list[list[str]] = []

    def fake(args, **kwargs):
        calls.append(list(args))
        dest = Path(args[args.index("-d") + 1])
        dest.mkdir(parents=True, exist_ok=True)
        (dest / "clip.webm").write_bytes(b"x" * 4096)
        return 0, ""

    monkeypatch.setattr(worker_module, "run", fake)
    worker = Worker(paths, settings, Engines(gdl="gallery-dl"), knowledge(rule))
    worker.download(
        "https://www.pixiv.net/artworks/1",
        dest=tmp_path / "dest",
        lane_log=tmp_path / "lane1.log",
        result=tmp_path / "lane1.result",
        archive=tmp_path / "lane1.archive",
    )

    assert "--ugoira" in calls[0]
    assert "vp9-lossless" in calls[0]
    assert not any("postprocessors=null" in arg for arg in calls[0])
    assert "ugoira=copy" not in calls[0]


def test_a_peak_gallery_waits_instead_of_paying_gp(tmp_path, monkeypatch):
    rule = parse_rule(
        r"exhentai.org engine=gdl serial=2 also=e-hentai.org quality=exhentai "
        r"gp=peak gallerykey=/(?:g|mpv)/(\d+)/([0-9a-f]{10})"
    )
    paths = Paths(tmp_path)
    settings = Settings.load(
        paths, dest_default=tmp_path / "dest", dry_run=False,
        exhentai_quality="high", save_gp_peak="on",
    )
    calls: list[list[str]] = []
    now = datetime(2026, 11, 10, 15, tzinfo=UTC)
    end = now.replace(hour=20)

    monkeypatch.setattr(worker_module, "gallery_posted",
                        lambda *args, **kwargs: now - timedelta(days=180))
    monkeypatch.setattr(worker_module, "gp_peak_until", lambda posted, now: end)
    monkeypatch.setattr(worker_module, "datetime", type("Clock", (), {
        "now": staticmethod(lambda tz=None: now),
    }))

    def fake(args, **kwargs):
        calls.append(list(args))
        return 0, ""

    monkeypatch.setattr(worker_module, "run", fake)
    worker = Worker(paths, settings, Engines(gdl="gallery-dl"), knowledge(rule))
    verdict = worker.download(
        "https://exhentai.org/g/3342879/0a285f5372/#?page=3",
        dest=tmp_path / "dest",
        lane_log=tmp_path / "lane1.log",
        result=tmp_path / "lane1.result",
        archive=tmp_path / "lane1.archive",
    )

    assert verdict == f"DEFER|{int(end.timestamp())}"
    assert calls == []
    assert not (tmp_path / "dest").exists()


def test_a_low_quality_link_is_never_deferred(tmp_path, monkeypatch):
    """No original is requested, so there is no GP to save; run it now."""
    rule = parse_rule("exhentai.org engine=gdl also=e-hentai.org quality=exhentai")
    paths = Paths(tmp_path)
    settings = Settings.load(
        paths, dest_default=tmp_path / "dest", dry_run=False,
        exhentai_quality="low", save_gp_peak="on",
    )
    calls: list[list[str]] = []

    def fake(args, **kwargs):
        calls.append(list(args))
        dest = Path(args[args.index("-d") + 1])
        dest.mkdir(parents=True, exist_ok=True)
        (dest / "001.jpg").write_bytes(b"x" * 4096)
        return 0, ""

    now = datetime(2026, 11, 10, 15, tzinfo=UTC)
    monkeypatch.setattr(worker_module, "gallery_posted",
                        lambda *args, **kwargs: now - timedelta(days=180))
    monkeypatch.setattr(worker_module, "run", fake)

    worker = Worker(paths, settings, Engines(gdl="gallery-dl"), knowledge(rule))
    verdict = worker.download(
        "https://exhentai.org/g/3342879/0a285f5372/",
        dest=tmp_path / "dest",
        lane_log=tmp_path / "lane1.log",
        result=tmp_path / "lane1.result",
        archive=tmp_path / "lane1.archive",
    )

    assert verdict.startswith("OK|")
    assert calls


# -- an empty post must not be recorded as a download -----------------------


def test_a_post_with_no_files_is_offline(tmp_path, monkeypatch):
    """gallery-dl exits 0 with no files: nothing to record, so OFFLINE."""
    rule = parse_rule("pawchive.pw engine=gdl")
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / "dest", dry_run=False)

    def fake(args, **kwargs):
        return 0, ""

    monkeypatch.setattr(worker_module, "run", fake)
    worker = Worker(paths, settings, Engines(gdl="gallery-dl"), knowledge(rule))
    verdict = worker.download(
        "https://pawchive.pw/patreon/user/26103371/post/168050383",
        dest=tmp_path / "dest",
        lane_log=tmp_path / "lane1.log",
        result=tmp_path / "lane1.result",
        archive=tmp_path / "lane1.archive",
    )

    assert verdict == "OFFLINE"
    assert not list((tmp_path / "dest").rglob("*"))
    assert not (tmp_path / "lane1.archive").exists()


def test_gallery_dl_never_consults_its_own_archive(tmp_path, monkeypatch):
    """downloads.tsv is the record, so the engine's archive must be switched off."""
    rule = parse_rule("pawchive.pw engine=gdl")
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / "dest", dry_run=False)
    calls: list[list[str]] = []

    def fake(args, **kwargs):
        calls.append(list(args))
        return 0, ""

    monkeypatch.setattr(worker_module, "run", fake)
    worker = Worker(paths, settings, Engines(gdl="gallery-dl"), knowledge(rule))
    worker.download(
        "https://pawchive.pw/patreon/user/37263429/post/170157088",
        dest=tmp_path / "dest",
        lane_log=tmp_path / "lane1.log",
        result=tmp_path / "lane1.result",
        archive=tmp_path / "lane1.archive",
    )

    assert calls
    assert "archive=null" in calls[0]


def _partial_fake(calls: list[list[str]], failed_name: str):
    """gallery-dl stand-in: saves photo.jpg, fails one attachment, exits 1."""
    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None, watch=None):
        calls.append(list(args))
        dest = Path(args[args.index("-d") + 1])
        folder = dest / "37263429" / "170157088"
        folder.mkdir(parents=True, exist_ok=True)
        saved = folder / "photo.jpg"
        saved.write_bytes(b"x" * 5000)
        for index, arg in enumerate(args):
            if (
                arg == "--Print-to-file" and index + 2 < len(args)
                and str(args[index + 1]).startswith("after:")
            ):
                manifest = Path(args[index + 2])
                manifest.write_text(f"{saved}\n", encoding="utf-8")
        text = f"[download][error] Failed to download {failed_name}\n"
        if sink:
            sink(text)
        return 1, text

    return fake


def test_a_post_with_some_attachments_failed_is_partial(tmp_path, monkeypatch):
    """Saved attachments are recorded; the post is retried for the rest."""
    rule = parse_rule("pawchive.pw engine=gdl")
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / "dest", dry_run=False)
    calls: list[list[str]] = []
    monkeypatch.setattr(worker_module, "run", _partial_fake(calls, "funscript.funscript"))

    worker = Worker(paths, settings, Engines(gdl="gallery-dl"), knowledge(rule))
    verdict = worker.download(
        "https://pawchive.pw/patreon/user/37263429/post/170157088",
        dest=tmp_path / "dest",
        lane_log=tmp_path / "lane1.log",
        result=tmp_path / "lane1.result",
        archive=tmp_path / "lane1.archive",
    )

    assert verdict == "PARTIAL|gallery-dl"
    row = (tmp_path / "lane1.archive").read_text(encoding="utf-8")
    assert "photo.jpg" in row
    assert "funscript" not in row


def test_a_retry_of_a_partial_post_skips_what_is_saved(tmp_path, monkeypatch):
    rule = parse_rule("pawchive.pw engine=gdl")
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / "dest", dry_run=False)
    calls: list[list[str]] = []
    monkeypatch.setattr(worker_module, "run", _partial_fake(calls, "funscript.funscript"))

    worker = Worker(paths, settings, Engines(gdl="gallery-dl"), knowledge(rule))
    worker.download(
        "https://pawchive.pw/patreon/user/37263429/post/170157088",
        dest=tmp_path / "dest",
        lane_log=tmp_path / "lane1.log",
        result=tmp_path / "lane1.result",
        archive=tmp_path / "lane1.archive",
        retry_partial=True,
    )

    assert "skip=true" in calls[0]
    assert calls[0].index("skip=true") == calls[0].index("-o") + 1


def test_a_fantia_retry_filters_recorded_files_from_the_row(
    tmp_path, monkeypatch
):
    """Recorded files stay skipped even after the local copy was deleted."""
    rule = parse_rule("fantia.jp engine=gdl retryfilter=post_file")
    paths = Paths(tmp_path)
    paths.ensure()
    paths.archive.write_text(
        "2026-01-01 00:00:00\tfantia.jp/posts/123\t"
        "123_thumb.jpg;123_45.mp4;123_45.mp4.json\t10;20;30\tauthor\r\n",
        encoding="utf-8",
    )
    settings = Settings.load(paths, dest_default=tmp_path / "dest", dry_run=False)
    calls: list[list[str]] = []

    def fake(args, **kwargs):
        calls.append(list(args))
        return 0, ""

    monkeypatch.setattr(worker_module, "run", fake)
    worker = Worker(paths, settings, Engines(gdl="gallery-dl"), knowledge(rule))
    verdict = worker.download(
        "https://fantia.jp/posts/123",
        dest=tmp_path / "dest",
        lane_log=tmp_path / "lane1.log",
        result=tmp_path / "lane1.result",
        archive=tmp_path / "lane1.archive",
        retry_partial=True,
    )

    assert verdict == "OK|gallery-dl"
    expression = calls[0][calls[0].index("--filter") + 1]
    assert expression.startswith("str(post_id) + '_' + str(file_id) not in ")
    assert '"123_thumb"' in expression
    assert '"123_45"' in expression
    assert "123_45.mp4.json" not in expression
    assert "--download-archive" not in calls[0]


def test_an_archive_skip_with_files_on_disk_stays_a_success(tmp_path, monkeypatch):
    """Nothing to fix when the skipped files really are there."""
    rule = parse_rule("pawchive.pw engine=gdl")
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / "dest", dry_run=False)
    calls: list[list[str]] = []
    kept = tmp_path / "dest" / "37263429" / "170157088" / "photo.jpg"
    kept.parent.mkdir(parents=True)
    kept.write_bytes(b"x" * 5000)

    def fake(args, **kwargs):
        calls.append(list(args))
        text = f"# {kept}\n"
        sink = kwargs.get("sink")
        if sink:
            for line in text.splitlines():
                sink(line)
        return 0, text

    monkeypatch.setattr(worker_module, "run", fake)
    worker = Worker(paths, settings, Engines(gdl="gallery-dl"), knowledge(rule))
    verdict = worker.download(
        "https://pawchive.pw/patreon/user/37263429/post/170157088",
        dest=tmp_path / "dest",
        lane_log=tmp_path / "lane1.log",
        result=tmp_path / "lane1.result",
        archive=tmp_path / "lane1.archive",
    )

    assert verdict == "OK|gallery-dl"
    assert len(calls) == 1


def test_a_429_waits_instead_of_failing_the_whole_host(tmp_path, monkeypatch):
    """pawchive answers a burst with 429; that is the IP, not the link."""
    rule = parse_rule("pawchive.pw engine=gdl")
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / "dest", dry_run=False)
    text = (
        "[downloader.http][warning] '429 Too Many Requests' for "
        "'https://file.pawchive.pw/data/x.jpg'\n"
        "[download][error] Failed to download post_01.jpg"
    )

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None, watch=None):
        if sink:
            for line in text.splitlines():
                sink(line)
        return 1, text

    monkeypatch.setattr(worker_module, "run", fake)
    worker = Worker(paths, settings, Engines(gdl="gallery-dl"), knowledge(rule))
    verdict = worker.download(
        "https://pawchive.pw/patreon/user/11883947/post/103104871",
        dest=tmp_path / "dest",
        lane_log=tmp_path / "lane1.log",
        result=tmp_path / "lane1.result",
        archive=tmp_path / "lane1.archive",
    )

    until, _, host = verdict.partition("|")[2].partition("|")
    assert verdict.startswith("DEFER|")
    assert host == "pawchive.pw"
    assert float(until) > 0


def test_a_host_marked_ipv4_gets_gallery_dl_dash_4(tmp_path, monkeypatch):
    """pawchive's AAAA black-holes; -4 is the only way to skip it (no config key)."""
    rule = parse_rule("pawchive.pw engine=gdl ipv4")
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / "dest", dry_run=False)
    seen: list[list[str]] = []

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None, watch=None):
        seen.append(list(args))
        return 1, "Unsupported URL"

    monkeypatch.setattr(worker_module, "run", fake)
    worker = Worker(paths, settings, Engines(gdl="gallery-dl"), knowledge(rule))
    worker.download(
        "https://pawchive.pw/patreon/user/188393606/post/158747926",
        dest=tmp_path / "dest",
        lane_log=tmp_path / "lane1.log",
        result=tmp_path / "lane1.result",
        archive=tmp_path / "lane1.archive",
    )

    assert seen
    assert "-4" in seen[0]


def test_a_host_that_stops_answering_waits_instead_of_failing(tmp_path, monkeypatch):
    """pawchive held one API call open for 42 s; the watchdog kills at the limit.

    A killed engine is the site throttling by silence, so the link and the rest
    of the host wait ``timeout_block_minutes`` instead of failing one by one.
    """
    import time

    rule = parse_rule("pawchive.pw engine=gdl stall=120")
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / "dest", dry_run=False)
    text = "[dredge] engine stopped: no output for 120s"
    seen: dict[str, float] = {}

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None, watch=None):
        seen["stall"] = stall
        if sink:
            for line in text.splitlines():
                sink(line)
        return -9, text

    monkeypatch.setattr(worker_module, "run", fake)
    worker = Worker(paths, settings, Engines(gdl="gallery-dl"), knowledge(rule))
    verdict = worker.download(
        "https://pawchive.pw/patreon/user/124264108/post/175192638",
        dest=tmp_path / "dest",
        lane_log=tmp_path / "lane1.log",
        result=tmp_path / "lane1.result",
        archive=tmp_path / "lane1.archive",
    )

    assert seen["stall"] == 120          # the host's stall=, not the 30 s default
    _, until, host = verdict.split("|")
    assert verdict.startswith("DEFER|")
    assert host == "pawchive.pw"
    assert int(until) - time.time() >= 4 * 60


def test_a_creator_page_is_listed_through_the_api(tmp_path, monkeypatch):
    """A creator page is expanded into new post URLs, not crawled again."""
    rule = parse_rule("pawchive.pw playlist=user engine=gdl api=/api/v1/{service}/user/{user}?o={offset}")
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / "dest", dry_run=False)
    known = knowledge(rule)
    seen = set(known.keys("https://pawchive.pw/patreon/user/9/post/222"))
    worker = Worker(paths, settings, Engines(gdl="gallery-dl"), known, seen=seen)

    monkeypatch.setattr(
        worker, "_get_json",
        lambda url, **kwargs: [{"id": "111"}, {"id": "222"}, {"id": "333"}],
    )
    calls: list[list[str]] = []
    monkeypatch.setattr(worker_module, "run", lambda *a, **k: calls.append(a) or (1, ""))

    verdict = worker.download(
        "https://pawchive.pw/patreon/user/9",
        dest=tmp_path / "dest",
        lane_log=tmp_path / "lane1.log",
        result=tmp_path / "lane1.result",
        archive=tmp_path / "lane1.archive",
        queue_spec="SomeFolder",
    )

    assert verdict == "OK|expanded"
    assert calls == []
    staged = paths.staged_queue.read_text(encoding="utf-8").splitlines()
    assert staged == [
        "https://pawchive.pw/patreon/user/9/post/111\tSomeFolder",
        "https://pawchive.pw/patreon/user/9/post/333\tSomeFolder",
    ]


def test_an_iwara_profile_is_expanded_through_the_json_api(tmp_path, monkeypatch):
    """A profile link lists its videos through apiq.iwara.tv and stages them."""
    rule = parse_rule(
        r"iwara.ai keep=all min=0 engine=gdl id=[A-Za-z0-9]{14} "
        r"expand=^/profile/([^/]+)(?:/videos)?/?$ "
        r"profileurl=https://apiq.iwara.tv/profile/{user} profilekey=user.id "
        r"listurl=https://apiq.iwara.tv/videos?user={id}&rating=all&page={page}&limit=2 "
        r"listkey=results idkey=id itemurl=https://{host}/video/{id} "
        r"apiheaders=X-Site:www.iwara.ai,Referer:https://www.iwara.ai/"
    )
    paths = Paths(tmp_path)
    paths.ensure()
    settings = Settings.load(paths, dest_default=tmp_path / "dest", dry_run=False)
    known = knowledge(rule)
    seen = records.line_keys(
        "https://iwara.ai/video/AAAAAAAAAAAAAA/some-slug", known
    )
    worker = Worker(paths, settings, Engines(gdl="gallery-dl"), known, seen=seen)
    expected_headers = {"X-Site": "www.iwara.ai", "Referer": "https://www.iwara.ai/"}
    api_calls: list[tuple[str, dict | None]] = []

    def fake_get(url, **kwargs):
        api_calls.append((url, kwargs.get("headers")))
        if url == "https://apiq.iwara.tv/profile/punirate":
            return {"user": {"id": "9fc2465d-5a05-47ac-8f76-1526a702fb2d"}}
        if "&page=0&" in url:
            return {"results": [{"id": "AAAAAAAAAAAAAA"}, {"id": "BBBBBBBBBBBBBB"}]}
        if "&page=1&" in url:
            return {"results": [{"id": "CCCCCCCCCCCCCC"}]}
        return None

    monkeypatch.setattr(worker, "_get_json", fake_get)
    calls: list[list[str]] = []
    monkeypatch.setattr(worker_module, "run", lambda *a, **k: calls.append(a) or (1, ""))

    verdict = worker.download(
        "https://www.iwara.ai/profile/punirate/videos",
        dest=tmp_path / "dest",
        lane_log=tmp_path / "lane1.log",
        result=tmp_path / "lane1.result",
        archive=tmp_path / "lane1.archive",
        queue_spec="SomeFolder",
    )

    assert verdict == "OK|expanded"
    assert calls == []
    assert paths.staged_queue.read_text(encoding="utf-8").splitlines() == [
        "https://www.iwara.ai/video/BBBBBBBBBBBBBB\tSomeFolder",
        "https://www.iwara.ai/video/CCCCCCCCCCCCCC\tSomeFolder",
    ]
    assert not (tmp_path / "lane1.archive").exists()
    videos = (
        "https://apiq.iwara.tv/videos?user=9fc2465d-5a05-47ac-8f76-1526a702fb2d"
        "&rating=all&page="
    )
    assert [url for url, _ in api_calls] == [
        "https://apiq.iwara.tv/profile/punirate",
        videos + "0&limit=2",
        videos + "1&limit=2",
    ]
    assert all(got == expected_headers for _, got in api_calls)


def test_an_iwara_profile_falls_back_when_the_api_does_not_answer(tmp_path, monkeypatch):
    rule = parse_rule(
        r"iwara.ai keep=all min=0 engine=gdl "
        r"expand=^/profile/([^/]+)(?:/videos)?/?$ "
        r"profileurl=https://apiq.iwara.tv/profile/{user} profilekey=user.id "
        r"listurl=https://apiq.iwara.tv/videos?user={id}&rating=all&page={page}&limit=50 "
        r"listkey=results idkey=id itemurl=https://{host}/video/{id} "
        r"apiheaders=X-Site:www.iwara.ai,Referer:https://www.iwara.ai/"
    )
    paths = Paths(tmp_path)
    paths.ensure()
    settings = Settings.load(paths, dest_default=tmp_path / "dest", dry_run=False)
    calls: list[list[str]] = []

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None, watch=None):
        calls.append(list(args))
        return 1, "Unsupported URL"

    monkeypatch.setattr(worker_module, "run", fake)
    worker = Worker(paths, settings, Engines(gdl="gallery-dl"), knowledge(rule))
    api: list[str] = []
    monkeypatch.setattr(worker, "_get_json", lambda url, **kwargs: api.append(url) or None)

    profile = worker.download(
        "https://www.iwara.ai/profile/punirate",
        dest=tmp_path / "dest",
        lane_log=tmp_path / "lane1.log",
        result=tmp_path / "lane1.result",
        archive=tmp_path / "lane1.archive",
    )
    assert api == ["https://apiq.iwara.tv/profile/punirate"]
    assert calls
    assert not profile.startswith("OK|expanded")

    # A single video URL is not an expandable profile page.
    api.clear()
    calls.clear()
    video = worker.download(
        "https://www.iwara.ai/video/CEvUORspCsN0Uo",
        dest=tmp_path / "dest",
        lane_log=tmp_path / "lane2.log",
        result=tmp_path / "lane2.result",
        archive=tmp_path / "lane2.archive",
    )
    assert api == []
    assert calls
    assert not video.startswith("OK|expanded")


def test_a_locked_post_records_visible_files_and_is_parked(
    tmp_path, monkeypatch
):
    """Paid/plan-locked content: record what is visible, park in later.txt."""
    rule = parse_rule(r"fantia.jp engine=gdl locked=Unable\s+to\s+download")
    verdict, root = run(
        tmp_path, monkeypatch,
        {"gdl": {
            "rc": 0,
            "files": ["123_thumb.png"],
            "text": "[fantia][warning] Unable to download 'catchable' files "
                    "from https://fantia.jp/posts/123#post-content-id-1\n",
        }},
        rule=rule,
        url="https://fantia.jp/posts/123",
    )

    assert verdict == "PENDING|gallery-dl"
    row = (root / "lane1.archive").read_text(encoding="utf-8")
    assert "123_thumb.png" in row


def test_a_fully_locked_post_is_pending_not_offline(tmp_path, monkeypatch):
    rule = parse_rule(r"fantia.jp engine=gdl locked=Unable\s+to\s+download")
    verdict, root = run(
        tmp_path, monkeypatch,
        {"gdl": {
            "rc": 0,
            "files": [],
            "text": "[fantia][warning] Unable to download 'uncatchable' files "
                    "from https://fantia.jp/posts/123#post-content-id-1\n",
        }},
        rule=rule,
        url="https://fantia.jp/posts/123",
    )

    assert verdict == "PENDING|gallery-dl"
    assert not (root / "lane1.archive").exists()


def test_a_paginated_listing_expands_to_one_url_per_post(tmp_path, monkeypatch):
    rule = parse_rule(
        r"fantia.jp engine=gdl locked=Unable\s+to\s+download "
        r"expand=^/fanclubs/(\d+)/?$ "
        r"pageurl=https://{host}/fanclubs/{id}/posts?page={page} "
        r"itemlink=/posts/(\d+) posturl=https://{host}/posts/{id}"
    )
    paths = Paths(tmp_path)
    paths.ensure()
    settings = Settings.load(paths, dest_default=tmp_path / "dest", dry_run=False)
    known = knowledge(rule)
    seen: set[str] = set()
    for post_id in (111, 333):
        seen.update(known.keys(f"https://fantia.jp/posts/{post_id}"))
    skip: set[str] = set()
    for post_id in (333, 444):
        skip.update(known.keys(f"https://fantia.jp/posts/{post_id}"))
    paths.skip.write_text(
        "https://fantia.jp/posts/333\nhttps://fantia.jp/posts/444\n",
        encoding="utf-8",
    )
    pages = {
        "https://fantia.jp/fanclubs/7/posts?page=1": (
            '<a class="link-block" href="/posts/111">one</a>'
            '<a class="link-block" href="/posts/222">two</a>'
            '<a class="link-block" href="/posts/333">three</a>'
            '<a class="link-block" href="/posts/444">four</a>'
        ),
        "https://fantia.jp/fanclubs/7/posts?page=2": "",
    }
    opener = _FakeOpener(pages)
    monkeypatch.setattr(
        worker_module.urllib.request, "build_opener", lambda *handlers: opener,
    )
    monkeypatch.setattr(worker_module, "_LISTING_DELAY", 0)
    calls: list[list[str]] = []
    monkeypatch.setattr(worker_module, "run", lambda *a, **k: calls.append(a) or (1, ""))
    worker = Worker(
        paths, settings, Engines(gdl="gallery-dl"), known,
        seen=seen, skip_always=skip,
    )

    verdict = worker.download(
        "https://fantia.jp/fanclubs/7",
        dest=tmp_path / "dest",
        lane_log=tmp_path / "lane1.log",
        result=tmp_path / "lane1.result",
        archive=tmp_path / "lane1.archive",
    )

    assert verdict == "OK|expanded"
    assert calls == []
    assert paths.staged_queue.read_text(encoding="utf-8").splitlines() == [
        "https://fantia.jp/posts/222",
        "https://fantia.jp/posts/333",
        "https://fantia.jp/posts/444",
    ]
    # 333 is a recorded partial -> skip line stays as its marker; 444 is an
    # unrecorded parked post -> released from later.txt when queued
    assert paths.skip.read_text(encoding="utf-8").splitlines() == [
        "https://fantia.jp/posts/333",
    ]
    assert any(key in skip for key in known.keys("https://fantia.jp/posts/333"))
    assert not any(key in skip for key in known.keys("https://fantia.jp/posts/444"))
    assert opener.opened == [
        "https://fantia.jp/fanclubs/7/posts?page=1",
        "https://fantia.jp/fanclubs/7/posts?page=2",
    ]


def test_a_post_url_is_not_expanded_and_an_api_failure_falls_back(tmp_path, monkeypatch):
    rule = parse_rule("pawchive.pw playlist=user engine=gdl api=/api/v1/{service}/user/{user}?o={offset}")
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / "dest", dry_run=False)
    calls: list[list[str]] = []

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None, watch=None):
        calls.append(list(args))
        return 1, "Unsupported URL"

    monkeypatch.setattr(worker_module, "run", fake)
    worker = Worker(paths, settings, Engines(gdl="gallery-dl"), knowledge(rule))

    # a post URL keeps the normal tier chain
    post = worker.download(
        "https://pawchive.pw/patreon/user/9/post/111",
        dest=tmp_path / "dest",
        lane_log=tmp_path / "lane1.log",
        result=tmp_path / "lane1.result",
        archive=tmp_path / "lane1.archive",
    )
    assert calls
    assert not post.startswith("OK|expanded")

    # a creator page whose API does not answer is crawled instead
    calls.clear()
    monkeypatch.setattr(worker, "_get_json", lambda url, **kwargs: None)
    creator = worker.download(
        "https://pawchive.pw/patreon/user/9",
        dest=tmp_path / "dest",
        lane_log=tmp_path / "lane2.log",
        result=tmp_path / "lane2.result",
        archive=tmp_path / "lane2.archive",
    )
    assert calls
    assert not creator.startswith("OK|expanded")


def test_a_missing_file_is_offline_when_its_url_contains_429(tmp_path, monkeypatch):
    """A 404 file error is offline even if the hash itself spells 429."""
    rule = parse_rule("pawchive.pw engine=gdl")
    text = (
        "[downloader.http][warning] '404 Not Found' for "
        "'https://n2.pawchive.pw/data/11d/3b/"
        "1d3b598dbe7e3e683dd1c602974293b102c5cc515010aa76cdca2ed58ae32bd8.jpg'\n"
        "[download][error] Failed to download yuuna_miko_intimate  (35).jpg"
    )
    verdict, _ = run(
        tmp_path, monkeypatch,
        {"gdl": {"rc": 4, "text": text}},
        rule=rule,
        url="https://pawchive.pw/patreon/user/179582398/post/157603325/revision/17872#?page=7",
    )

    assert verdict == "OFFLINE"


def test_a_429_for_a_missing_file_does_not_park_the_host(tmp_path, monkeypatch):
    """pawchive answers a missing file with 429 and then 404 for that same URL."""
    rule = parse_rule("pawchive.pw engine=gdl missing429=1")
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / "dest", dry_run=False)
    url = "https://n4.pawchive.pw/data/18b/d7/x.jpg"
    text = (
        f"[downloader.http][warning] '429 Too Many Requests' for '{url}' (1/5)\n"
        f"[downloader.http][warning] '404 Not Found' for '{url}'\n"
        "[download][error] Failed to download 20221007.jpg"
    )

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None, watch=None):
        if sink:
            for line in text.splitlines():
                sink(line)
        return 1, text

    monkeypatch.setattr(worker_module, "run", fake)
    worker = Worker(paths, settings, Engines(gdl="gallery-dl"), knowledge(rule))
    verdict = worker.download(
        "https://pawchive.pw/patreon/user/11883947/post/103104871",
        dest=tmp_path / "dest",
        lane_log=tmp_path / "lane1.log",
        result=tmp_path / "lane1.result",
        archive=tmp_path / "lane1.archive",
    )

    assert not verdict.startswith("DEFER")


def test_a_429_run_still_records_the_files_it_saved(tmp_path, monkeypatch):
    """The burst 429 arrives after some files are already written.

    A DEFER used to return before the rows were written, so the next pass saw
    nothing recorded and walked the whole creator again - every file came back
    as a ``.N`` copy instead of being recognised as done.
    """
    rule = parse_rule(
        "example.com playlist=user postid=^(\\d+)_ "
        "posturl=https://{host}/{service}/user/{user}/post/{id}"
    )
    verdict, root = run(
        tmp_path, monkeypatch,
        {"gdl": {
            "rc": 1,
            "files": ["111_A.jpg", "222_C.jpg"],
            "text": "[downloader.http][warning] '429 Too Many Requests' for "
                    "'https://file.example.com/data/x.jpg'",
        }},
        rule=rule,
        url="https://example.com/patreon/user/someone",
    )

    assert verdict.startswith("DEFER|")
    rows = [row for row in (root / "lane1.archive").read_text(encoding="utf-8").splitlines()
            if row]
    assert len(rows) == 2
    first, second = (row.split("\t") for row in rows)
    assert first[1].endswith("/post/111")
    assert first[2] == "111_A.jpg"
    assert second[1].endswith("/post/222")
    assert second[2] == "222_C.jpg"


def test_a_host_with_stall_gets_its_own_watchdog_limit():
    """pawchive held one API call open for 42 s; stall= lets it finish."""
    from dredge.worker import _stall_seconds

    assert _stall_seconds(parse_rule("pawchive.pw serial stall=120"), 30) == 120
    assert _stall_seconds(parse_rule("example.com"), 30) == 30
    assert _stall_seconds(parse_rule("example.com stall=0"), 30) == 30
    assert _stall_seconds(parse_rule("example.com stall=soon"), 30) == 30
    assert _stall_seconds(None, 30) == 30


def test_an_e_hentai_image_link_means_only_its_own_page():
    """The extractor expands /s/<gid>-106 to the end of the gallery, page first."""
    from dredge.worker import page_from_fragment

    rule = parse_rule("exhentai.org itempage=/s/[0-9a-f]{6,}/\\d+-\\d+")
    assert page_from_fragment("https://exhentai.org/s/0d7a67fffe/4298993-106", rule) == "1"
    assert page_from_fragment("https://e-hentai.org/s/0d7a67fffe/4298993-15", rule) == "1"
    # a gallery link keeps meaning "the whole gallery"
    assert page_from_fragment("https://exhentai.org/g/4298993/0a285f5372/", rule) is None
    # another site's /s/ path is not an e-hentai page
    assert page_from_fragment("https://example.com/s/abcdef/1-2", None) is None


IWARA_OFFLINE_RULE = parse_rule(
    r"iwara.tv engine=yt-dlp offline=\[iwara\].*(?:errors\.notfound|"
    r"video\s+may\s+need\s+login|no\s+video\s+formats\s+found|video\s+is\s+processing)"
)


def test_an_iwara_not_found_is_offline_not_a_login_wall(tmp_path, monkeypatch):
    """A logged-in iwara API answers errors.notFound for a deleted video."""
    verdict, _ = run(
        tmp_path, monkeypatch,
        {"yt": {"rc": 1, "text": (
            "ERROR: [iwara] r8gywcr2ekhd1lgr2: Iwara says: errors.notFound"
        )}},
        rule=IWARA_OFFLINE_RULE,
        url="https://www.iwara.tv/video/r8gywcr2ekhd1lgr2",
    )

    assert verdict == "OFFLINE"


def test_an_iwara_login_hint_on_a_dead_video_is_offline(tmp_path, monkeypatch):
    """Logged out, yt-dlp words the same 404 as 'Video may need login to view'."""
    verdict, _ = run(
        tmp_path, monkeypatch,
        {"yt": {"rc": 1, "text": (
            "ERROR: [iwara] r8gywcr2ekhd1lgr2: Video may need login to view. "
            "Use --username and --password (iwara) to provide account credentials"
        )}},
        rule=IWARA_OFFLINE_RULE,
        url="https://www.iwara.tv/video/r8gywcr2ekhd1lgr2",
    )

    assert verdict == "OFFLINE"


def test_an_iwara_processing_video_is_offline(tmp_path, monkeypatch):
    """A video stuck in iwara's encoder is a site bug, not a retryable failure."""
    verdict, _ = run(
        tmp_path, monkeypatch,
        {"yt": {"rc": 1, "text": (
            "ERROR: [iwara] omxw9eW9BF5tdg: No video formats found!"
        )}},
        rule=IWARA_OFFLINE_RULE,
        url="https://www.iwara.tv/video/omxw9eW9BF5tdg",
    )

    assert verdict == "OFFLINE"


def test_a_text_only_post_is_offline_without_a_sidecar(tmp_path, monkeypatch):
    """gallery-dl exits 0 and writes nothing; no text sidecar is written."""
    url = "https://pawchive.pw/patreon/user/19506050/post/121480171"

    verdict, root = run(
        tmp_path, monkeypatch,
        {"gdl": {"rc": 0, "text": ""}},
        rule=parse_rule("pawchive.pw engine=gdl"),
        url=url,
    )

    assert verdict == "OFFLINE"
    assert not list(root.rglob("*.description"))
    assert not list(root.rglob("info.json"))
    assert not (root / "lane1.archive").exists()


def test_scan_links_reads_an_empty_posts_text_from_engine_json(tmp_path, monkeypatch):
    """No sidecar is written; --dump-json gives the post body to the scan."""
    url = "https://pawchive.pw/patreon/user/19506050/post/121480171"
    dump = json.dumps([[2, {
        "id": "121480171",
        "content": "<p>links https://example.com/more and https://example.com/two</p>",
        "attachments": [{"url": "https://file.pawchive.pw/data/a.jpg"}],
    }]])
    calls: list[list[str]] = []
    fake = make_runner({"gdl": {"rc": 0, "text": "", "dump": dump}})

    def capture(args, **kwargs):
        calls.append(list(args))
        return fake(args, **kwargs)

    monkeypatch.setattr(worker_module, "run", capture)
    paths = Paths(tmp_path)
    settings = Settings.load(
        paths, dest_default=tmp_path / "dest", dry_run=False, scan_links="on"
    )
    worker = Worker(
        paths, settings, Engines(gdl="gallery-dl"),
        knowledge(parse_rule("pawchive.pw engine=gdl")),
    )
    verdict = worker.download(
        url,
        dest=tmp_path / "dest",
        lane_log=tmp_path / "lane1.log",
        result=tmp_path / "lane1.result",
        archive=tmp_path / "lane1.archive",
    )

    assert verdict == "OFFLINE"
    assert any("--dump-json" in call for call in calls)
    assert not list(tmp_path.rglob("*.description"))
    assert not list(tmp_path.rglob("info.json"))
    assert paths.clipboard.read_text(encoding="utf-8").splitlines() == [
        f"https://example.com/more\t\t{url}",
        f"https://example.com/two\t\t{url}",
    ]


def test_scan_links_runs_for_a_failed_url_too(tmp_path, monkeypatch):
    url = "https://example.com/posts/123"
    dump = json.dumps([[2, {
        "id": "123",
        "category": "example",
        "content": "https://example.com/found",
    }]])
    verdict, root = run(
        tmp_path, monkeypatch,
        {
            "gdl": {
                "rc": 1,
                "text": "[gallery-dl][error] extraction failed",
                "dump": dump,
            },
        },
        rule=parse_rule("example.com engine=gdl"),
        url=url, scan_links="on",
    )

    assert verdict == "FAILED"
    assert (root / "data" / "clipboard.txt").read_text(
        encoding="utf-8"
    ).splitlines() == [f"https://example.com/found\t\t{url}"]


def test_a_parked_posts_links_carry_the_author_folder(tmp_path, monkeypatch):
    """A pending post downloaded nothing, so its folder comes from the dump."""
    url = "https://pawchive.pw/patreon/user/26103371/post/139612144"
    dump = json.dumps([[2, {
        "id": "139612144",
        "category": "pawchive",
        "username": "7pupu",
        "content": "<p>https://mega.nz/file/6oM1CJLa</p>",
    }]])
    behaviour = {"gdl": {
        "rc": 1,
        "text": (
            "[pawchive][warning] 139612144: Incomplete/Missing file import "
            "('pending')\n"
            "[download][error] Failed to download 139612144_Image.jpg"
        ),
        "files": [],
        "dump": dump,
    }}

    verdict, root = run(
        tmp_path, monkeypatch, behaviour,
        rule=parse_rule("pawchive.pw engine=gdl"), url=url, scan_links="on",
    )

    assert verdict == "PENDING|gallery-dl"
    folder = str(Path("7pupu") / "139612144")
    assert (root / "data" / "clipboard.txt").read_text(
        encoding="utf-8"
    ).splitlines() == [
        f"https://mega.nz/file/6oM1CJLa\t{folder}\t{url}",
    ]


def fake_recycle(paths):
    """A test remover: unlink, so the test never touches the real Recycle Bin."""
    for path in paths:
        Path(path).unlink(missing_ok=True)
    return len(paths), []


def test_a_parked_post_recycles_an_old_info_json(tmp_path, monkeypatch):
    """Metadata an older pending run left in the post folder is scanned and removed."""
    url = "https://pawchive.pw/patreon/user/26103371/post/139612144"
    folder = str(Path("7pupu") / "139612144")
    stale = tmp_path / "dest" / folder / "info.json"
    stale.parent.mkdir(parents=True)
    stale.write_text(json.dumps({
        "id": "139612144",
        "category": "pawchive",
        "username": "7pupu",
        "content": "<p>https://mega.nz/file/6oM1CJLa</p>",
    }), encoding="utf-8")
    behaviour = {"gdl": {
        "rc": 1,
        "text": (
            "[pawchive][warning] 139612144: Incomplete/Missing file import "
            "('pending')\n"
            "[download][error] Failed to download 139612144_Image.jpg"
        ),
        "files": [],
        "dump": json.dumps([[2, {
            "id": "139612144",
            "category": "pawchive",
            "username": "7pupu",
            "content": "<p>https://example.com/from-dump</p>",
        }]]),
    }}
    monkeypatch.setattr(worker_module.scan, "recycle", fake_recycle)

    verdict, root = run(
        tmp_path, monkeypatch, behaviour,
        rule=parse_rule("pawchive.pw engine=gdl"), url=url, scan_links="on",
    )

    assert verdict == "PENDING|gallery-dl"
    assert not stale.exists()
    assert (root / "data" / "clipboard.txt").read_text(
        encoding="utf-8"
    ).splitlines() == [
        f"https://mega.nz/file/6oM1CJLa\t{folder}\t{url}",
        f"https://example.com/from-dump\t{folder}\t{url}",
    ]


def test_scan_links_stages_a_sidecar_link_and_recycles_the_sidecar(
    tmp_path, monkeypatch
):
    """The JSON beside a downloaded file is read, then removed."""
    behaviour = {"gdl": {
        "rc": 0,
        "files": ["creator/1/photo.jpg"],
        "contents": {
            "creator/1/photo.jpg.json": json.dumps({
                "content": "<p>https://example.com/more</p>",
            }),
        },
        "text": "[pawchive][info] saved",
    }}
    monkeypatch.setattr(worker_module.scan, "recycle", fake_recycle)

    verdict, root = run(
        tmp_path, monkeypatch, behaviour,
        url="https://example.com/post/1", scan_links="on",
    )

    assert verdict == "OK|gallery-dl"
    sidecar = root / "dest" / "creator" / "1" / "photo.jpg.json"
    assert not sidecar.exists()
    folder = str(Path("creator") / "1")
    assert (root / "data" / "clipboard.txt").read_text(
        encoding="utf-8"
    ).splitlines() == [
        f"https://example.com/more\t{folder}\thttps://example.com/post/1"
    ]


def test_scan_links_off_leaves_the_sidecar_alone(tmp_path, monkeypatch):
    behaviour = {"gdl": {
        "rc": 0,
        "files": ["creator/1/photo.jpg"],
        "contents": {
            "creator/1/photo.jpg.json": json.dumps({
                "content": "<p>https://example.com/more</p>",
            }),
        },
        "text": "[pawchive][info] saved",
    }}

    verdict, root = run(
        tmp_path, monkeypatch, behaviour, url="https://example.com/post/1"
    )

    assert verdict == "OK|gallery-dl"
    assert (root / "dest" / "creator" / "1" / "photo.jpg.json").exists()
    clipboard = root / "data" / "clipboard.txt"
    assert not clipboard.exists() or clipboard.read_text(encoding="utf-8").strip() == ""


def test_a_queued_folder_override_keeps_the_scan_folder(tmp_path, monkeypatch):
    """A queue-line folder is a write override, not the scan root.

    The download sits at <dest>\\madrush because the queue line named it, but
    the sidecar's links must be staged as "madrush", not with an empty folder
    (which would send them to the destination root).
    """
    paths = Paths(tmp_path)
    settings = Settings.load(
        paths, dest_default=tmp_path / "dest", dry_run=False, scan_links="on"
    )
    override = tmp_path / "dest" / "madrush"
    behaviour = {"gdl": {
        "rc": 0,
        "files": ["video.mp4"],
        "contents": {
            "video.mp4.json": json.dumps({
                "content": "<p>https://mega.nz/folder/olcgCRCD#x</p>",
            }),
        },
        "text": "[gallery-dl][info] saved",
    }}
    monkeypatch.setattr(worker_module, "run", make_runner(behaviour))
    monkeypatch.setattr(worker_module.scan, "recycle", fake_recycle)
    worker = Worker(
        paths, settings, Engines(gdl="gallery-dl"),
        knowledge(parse_rule("example.com engine=gdl")),
    )

    verdict = worker.download(
        "https://example.com/post/1",
        dest=override,
        base_dest=tmp_path / "dest",
        flat=True,
        dest_tpl=str(override / settings.tpl_flat),
        lane_log=tmp_path / "lane1.log",
        result=tmp_path / "lane1.result",
        archive=tmp_path / "lane1.archive",
    )

    assert verdict == "OK|gallery-dl"
    assert paths.clipboard.read_text(encoding="utf-8").splitlines() == [
        "https://mega.nz/folder/olcgCRCD#x\tmadrush\thttps://example.com/post/1",
    ]


def test_a_nested_queued_folder_keeps_both_segments(tmp_path, monkeypatch):
    paths = Paths(tmp_path)
    settings = Settings.load(
        paths, dest_default=tmp_path / "dest", dry_run=False, scan_links="on"
    )
    override = tmp_path / "dest" / "madrush" / "post"
    behaviour = {"gdl": {
        "rc": 0,
        "files": ["video.mp4"],
        "contents": {
            "video.mp4.json": json.dumps({
                "content": "<p>https://mega.nz/folder/olcgCRCD#x</p>",
            }),
        },
        "text": "[gallery-dl][info] saved",
    }}
    monkeypatch.setattr(worker_module, "run", make_runner(behaviour))
    monkeypatch.setattr(worker_module.scan, "recycle", fake_recycle)
    worker = Worker(
        paths, settings, Engines(gdl="gallery-dl"),
        knowledge(parse_rule("example.com engine=gdl")),
    )

    worker.download(
        "https://example.com/post/1",
        dest=override,
        base_dest=tmp_path / "dest",
        flat=True,
        dest_tpl=str(override / settings.tpl_flat),
        lane_log=tmp_path / "lane1.log",
        result=tmp_path / "lane1.result",
        archive=tmp_path / "lane1.archive",
    )

    folder = str(Path("madrush") / "post")
    assert paths.clipboard.read_text(encoding="utf-8").splitlines() == [
        f"https://mega.nz/folder/olcgCRCD#x\t{folder}\thttps://example.com/post/1",
    ]


def test_an_absolute_override_outside_the_destination_scans_its_own_root(
    tmp_path, monkeypatch,
):
    paths = Paths(tmp_path)
    settings = Settings.load(
        paths, dest_default=tmp_path / "dest", dry_run=False, scan_links="on"
    )
    elsewhere = tmp_path / "elsewhere"
    behaviour = {"gdl": {
        "rc": 0,
        "files": ["video.mp4"],
        "contents": {
            "video.mp4.json": json.dumps({
                "content": "<p>https://example.com/more</p>",
            }),
        },
        "text": "[gallery-dl][info] saved",
    }}
    monkeypatch.setattr(worker_module, "run", make_runner(behaviour))
    monkeypatch.setattr(worker_module.scan, "recycle", fake_recycle)
    worker = Worker(
        paths, settings, Engines(gdl="gallery-dl"),
        knowledge(parse_rule("example.com engine=gdl")),
    )

    worker.download(
        "https://example.com/post/1",
        dest=elsewhere,
        base_dest=tmp_path / "dest",
        flat=True,
        dest_tpl=str(elsewhere / settings.tpl_flat),
        lane_log=tmp_path / "lane1.log",
        result=tmp_path / "lane1.result",
        archive=tmp_path / "lane1.archive",
    )

    assert paths.clipboard.read_text(encoding="utf-8").splitlines() == [
        "https://example.com/more\t\thttps://example.com/post/1",
    ]


def test_post_text_scan_uses_the_queued_folder(tmp_path, monkeypatch):
    """A gdl post with no files stages its links with the override folder."""
    url = "https://pawchive.pw/patreon/user/19506050/post/121480171"
    dump = json.dumps([[2, {
        "id": "121480171",
        "content": "<p>https://example.com/more</p>",
    }]])
    paths = Paths(tmp_path)
    settings = Settings.load(
        paths, dest_default=tmp_path / "dest", dry_run=False, scan_links="on"
    )
    override = tmp_path / "dest" / "madrush"
    monkeypatch.setattr(
        worker_module, "run", make_runner({"gdl": {"rc": 0, "text": "", "dump": dump}})
    )
    worker = Worker(
        paths, settings, Engines(gdl="gallery-dl"),
        knowledge(parse_rule("pawchive.pw engine=gdl")),
    )

    worker.download(
        url,
        dest=override,
        base_dest=tmp_path / "dest",
        flat=True,
        dest_tpl=str(override / settings.tpl_flat),
        lane_log=tmp_path / "lane1.log",
        result=tmp_path / "lane1.result",
        archive=tmp_path / "lane1.archive",
    )

    assert paths.clipboard.read_text(encoding="utf-8").splitlines() == [
        f"https://example.com/more\tmadrush\t{url}",
    ]


def test_scan_links_consumes_a_normal_posts_description(tmp_path, monkeypatch):
    """A description beside real media is metadata, not the download."""
    behaviour = {"gdl": {
        "rc": 0,
        "files": ["creator/1/photo.jpg"],
        "contents": {
            "creator/1/post.description": "https://example.com/more",
        },
        "text": "[pawchive][info] saved",
    }}
    monkeypatch.setattr(worker_module.scan, "recycle", fake_recycle)

    verdict, root = run(
        tmp_path, monkeypatch, behaviour,
        rule=parse_rule("example.com engine=gdl"),
        url="https://example.com/post/1", scan_links="on",
    )

    assert verdict == "OK|gallery-dl"
    assert not list((root / "dest").rglob("*.description"))
    folder = str(Path("creator") / "1")
    assert (root / "data" / "clipboard.txt").read_text(
        encoding="utf-8"
    ).splitlines() == [
        f"https://example.com/more\t{folder}\thttps://example.com/post/1"
    ]


def test_scan_links_does_not_consume_a_downloaded_description_file(
    tmp_path, monkeypatch
):
    """A file the engine actually fetched is the download, not its metadata."""
    behaviour = {"gdl": {
        "rc": 0,
        "files": ["creator/1/notes.description"],
        "contents": {"creator/1/notes.description": "https://example.com/inside"},
        "text": "[pawchive][info] saved",
    }}
    monkeypatch.setattr(worker_module.scan, "recycle", fake_recycle)

    verdict, root = run(
        tmp_path, monkeypatch, behaviour,
        url="https://example.com/post/1", scan_links="on",
    )

    assert verdict == "OK|gallery-dl"
    assert (root / "dest" / "creator" / "1" / "notes.description").exists()
    clipboard = root / "data" / "clipboard.txt"
    assert not clipboard.exists() or clipboard.read_text(encoding="utf-8").strip() == ""


def test_the_scan_sweeps_new_sidecars_and_leaves_mod_data(tmp_path, monkeypatch):
    """The folder sweep reads every new sidecar, not unrelated JSON or a download."""
    paths = Paths(tmp_path)
    paths.ensure()
    dest = tmp_path / "dest"
    post = dest / "creator" / "1"
    post.mkdir(parents=True)
    media = post / "photo.jpg"
    media.write_bytes(b"x")
    sidecar = post / "photo.jpg.json"
    sidecar.write_text(
        json.dumps({"content": "<p>https://example.com/a</p>"}), encoding="utf-8"
    )
    info = post / "info.json"
    info.write_text(
        json.dumps({"content": "<p>https://example.com/b</p>"}), encoding="utf-8"
    )
    mod = post / "Marika.upgrades.json"
    mod.write_text(
        json.dumps({"content": "<p>https://example.com/mod</p>"}), encoding="utf-8"
    )
    playlist = dest / "creator" / "playlist.description"
    playlist.write_text("https://example.com/c\n", encoding="utf-8")
    old = dest / "creator" / "old.description"
    old.write_text("https://example.com/old\n", encoding="utf-8")
    os.utime(old, (1_600_000_000, 1_600_000_000))
    downloaded = post / "notes.description"
    downloaded.write_text("https://example.com/downloaded\n", encoding="utf-8")
    manifest = tmp_path / "lane.files"
    manifest.write_text(f"{media}\n{downloaded}\n", encoding="utf-8")

    settings = Settings.load(paths, dest_default=dest, scan_links="on")
    worker = Worker(paths, settings, Engines(), knowledge())
    worker._dest_root = dest
    worker._files_manifest = manifest
    worker._url = "https://example.com/post/1"
    worker._started = 1_700_000_000
    monkeypatch.setattr(worker_module.scan, "recycle", fake_recycle)

    worker._collect_sidecars()

    assert not sidecar.exists()
    assert not info.exists()
    assert not playlist.exists()
    assert mod.exists()
    assert old.exists()
    assert downloaded.exists()
    folder = str(Path("creator") / "1")
    parent = "creator"
    referrer = "https://example.com/post/1"
    assert set(paths.clipboard.read_text(encoding="utf-8").splitlines()) == {
        f"https://example.com/a\t{folder}\t{referrer}",
        f"https://example.com/b\t{folder}\t{referrer}",
        f"https://example.com/c\t{parent}\t{referrer}",
    }


def test_periodic_scan_waits_for_a_sidecar_to_age_and_then_recycles_it(
    tmp_path, monkeypatch,
):
    import time

    paths = Paths(tmp_path)
    paths.ensure()
    dest = tmp_path / "dest"
    dest.mkdir()
    media = dest / "photo.jpg"
    media.write_bytes(b"x")
    sidecar = dest / "photo.jpg.json"
    sidecar.write_text(
        json.dumps({"content": "<p>https://example.com/a</p>"}), encoding="utf-8"
    )
    manifest = tmp_path / "lane.files"
    manifest.write_text(f"{media}\n", encoding="utf-8")
    settings = Settings.load(paths, dest_default=dest, scan_links="on")
    worker = Worker(paths, settings, Engines(), knowledge())
    worker._dest_root = dest
    worker._files_manifest = manifest
    worker._url = "https://example.com/post/1"
    worker._started = time.time() - 10
    monkeypatch.setattr(worker_module.scan, "recycle", fake_recycle)

    # Too young for the periodic sweep: the engine may still be writing it.
    worker._collect_sidecars(final=False, min_age=5.0)
    assert sidecar.exists()

    old = time.time() - 6
    os.utime(sidecar, (old, old))
    worker._collect_sidecars(final=False, min_age=5.0)
    assert not sidecar.exists()
    assert "https://example.com/a" in paths.clipboard.read_text(encoding="utf-8")


def _args_with_scan(tmp_path, monkeypatch, scan_links):
    """Run one failed gallery-dl + successful yt-dlp link and return the argv list."""
    paths = Paths(tmp_path)
    settings = Settings.load(
        paths, dest_default=tmp_path / "dest", scan_links=scan_links,
    )
    calls: list[list[str]] = []
    fake = make_runner({
        "gdl": {"rc": 1, "text": "[gallery-dl] nothing"},
        "yt": {"rc": 0, "files": ["creator/clip.mp4"], "size": 1000},
    })

    def capture(args, **kwargs):
        calls.append(list(args))
        return fake(args, **kwargs)

    monkeypatch.setattr(worker_module, "run", capture)
    worker = Worker(
        paths, settings, Engines(yt="yt-dlp", gdl="gallery-dl"), knowledge()
    )
    worker.download(
        "https://example.com/post/1",
        dest=tmp_path / "dest",
        lane_log=tmp_path / "lane1.log",
        result=tmp_path / "lane1.result",
        archive=tmp_path / "lane1.archive",
    )
    return calls


def test_scan_links_makes_every_engine_write_its_metadata(tmp_path, monkeypatch):
    """On, yt-dlp writes a .description and gallery-dl a JSON for every file."""
    calls = _args_with_scan(tmp_path, monkeypatch, "on")

    gdl = next(call for call in calls if "gallery-dl" in Path(call[0]).stem)
    yt = next(call for call in calls if "yt-dlp" in Path(call[0]).stem)
    assert "--write-metadata" in gdl
    assert "--write-description" in yt


def test_scan_links_off_does_not_add_the_engine_metadata_flags(
    tmp_path, monkeypatch
):
    calls = _args_with_scan(tmp_path, monkeypatch, "off")

    assert all("--write-metadata" not in call for call in calls)
    assert all("--write-description" not in call for call in calls)


def test_the_builtin_onedrive_engine_runs_and_records_nested_files(tmp_path, monkeypatch):
    paths = Paths(tmp_path)
    paths.ensure()
    dest = tmp_path / "dest"
    settings = Settings.load(
        paths, dest_default=dest, dry_run=False, scan_links="off",
    )
    rule = parse_rule("1drv.ms engine=onedrive")
    worker = Worker(
        paths, settings, Engines(onedrive=sys.executable), knowledge(rule)
    )
    seen = []

    def fake_run(args, *, cwd=None, sink=None, timeout=None, stop_on=None,
                 stall=None, watch=None):
        seen.append(list(args))
        preview = dest / "Preview"
        sink(f"To: {preview}{os.sep}")
        target = preview / "Sub" / "clip.mp4"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"video")
        sink("[onedrive] saved Sub/clip.mp4")
        return 0, ""

    monkeypatch.setattr(worker_module, "run", fake_run)
    verdict = worker.download(
        "https://1drv.ms/f/c/bc6e0e061598fe9f/IgDdgSJ",
        dest=dest,
        lane_log=tmp_path / "lane1.log",
        result=tmp_path / "lane1.result",
        archive=tmp_path / "lane1.archive",
    )

    assert verdict == "OK|onedrive"
    assert any(str(arg).endswith("onedrive.py") for arg in seen[0])
    assert "https://1drv.ms/f/c/bc6e0e061598fe9f/IgDdgSJ" in seen[0]
    archive = (tmp_path / "lane1.archive").read_text(encoding="utf-8")
    assert "clip.mp4" in archive


def test_a_queued_folder_override_records_the_folder(tmp_path):
    """The archive folder is the relative folder the files went into.

    A queue-line override like ``Hurry-Workshop\\135891758`` makes the worker
    write under that root; the Drive subfolder ``Nico robin`` is kept too.
    """
    paths = Paths(tmp_path)
    paths.ensure()
    worker = Worker(
        paths, Settings.load(paths), Engines(),
        knowledge(parse_rule("drive.google.com engine=gdown")),
    )
    base = tmp_path / "dest"
    override = base / "Hurry-Workshop" / "135891758"
    post = override / "Nico robin"
    post.mkdir(parents=True)
    media = post / "01.png"
    media.write_bytes(b"x")
    manifest = tmp_path / "lane.files"
    manifest.write_text(str(media), encoding="utf-8")
    archive = tmp_path / "lane.archive"
    worker._dest_root = override
    worker._scan_root = base

    worker._write_rows(
        archive, "https://drive.google.com/drive/folders/10UmMhsv", "gdown",
        override, manifest, None, None, [],
    )

    fields = archive.read_text(encoding="utf-8").strip().split("\t")
    assert fields[2] == "01.png"
    assert fields[4] == "Hurry-Workshop\\135891758\\Nico robin"


def test_a_mega_row_keeps_the_passkey(tmp_path):
    paths = Paths(tmp_path)
    paths.ensure()
    worker = Worker(
        paths, Settings.load(paths), Engines(),
        knowledge(parse_rule("mega.nz fragment=keep")),
    )
    dest = tmp_path / "dest"
    dest.mkdir()
    media = dest / "file.bin"
    media.write_bytes(b"x")
    manifest = tmp_path / "lane.files"
    manifest.write_text(str(media), encoding="utf-8")
    archive = tmp_path / "lane.archive"

    worker._write_rows(
        archive, "https://mega.nz/file/abc#KEY", "megadl", dest, manifest,
        None, None, [],
    )

    text = archive.read_text(encoding="utf-8")
    assert "mega.nz/file/abc#KEY" in text
    assert "\tmega.nz/file/abc\t" not in text


def test_a_fanclub_page_expands_to_posts_and_keeps_partials_parked(
    tmp_path, monkeypatch
):
    rule = parse_rule(
        r"fantia.jp engine=gdl serial locked=Unable\s+to\s+download "
        r"expand=^/fanclubs/(\d+)/?$ "
        r"pageurl=https://{host}/fanclubs/{id}/posts?page={page} "
        r"itemlink=/posts/(\d+) posturl=https://{host}/posts/{id}"
    )
    paths = Paths(tmp_path)
    paths.ensure()
    settings = Settings.load(paths, dest_default=tmp_path / "dest", dry_run=False)
    known = knowledge(rule)
    seen = (
        set(known.keys("https://fantia.jp/posts/111"))
        | set(known.keys("https://fantia.jp/posts/333"))
    )
    skip = (
        set(known.keys("https://fantia.jp/posts/333"))
        | set(known.keys("https://fantia.jp/posts/444"))
    )
    records.write_lines(paths.skip, [
        "https://fantia.jp/posts/333",
        "https://fantia.jp/posts/444",
    ])
    worker = Worker(
        paths, settings, Engines(gdl="gallery-dl"), known,
        seen=seen, skip_always=skip,
    )
    pages = {
        "https://fantia.jp/fanclubs/9/posts?page=1": (
            '<a class="link-block" href="/posts/111"></a>'
            '<a class="link-block" href="/posts/222"></a>'
            '<a class="link-block" href="/posts/333"></a>'
            '<a class="link-block" href="/posts/444"></a>'
        ),
        "https://fantia.jp/fanclubs/9/posts?page=2": "<html></html>",
    }
    opener = _FakeOpener(pages)
    monkeypatch.setattr(
        worker_module.urllib.request, "build_opener", lambda *handlers: opener,
    )
    monkeypatch.setattr(worker_module, "_LISTING_DELAY", 0)
    calls: list[list[str]] = []
    monkeypatch.setattr(worker_module, "run", lambda *a, **k: calls.append(a) or (1, ""))

    verdict = worker.download(
        "https://fantia.jp/fanclubs/9",
        dest=tmp_path / "dest",
        lane_log=tmp_path / "lane1.log",
        result=tmp_path / "lane1.result",
        archive=tmp_path / "lane1.archive",
        queue_spec="SomeFolder",
    )

    assert verdict == "OK|expanded"
    assert calls == []
    staged = paths.staged_queue.read_text(encoding="utf-8").splitlines()
    assert staged == [
        "https://fantia.jp/posts/222\tSomeFolder",
        "https://fantia.jp/posts/333\tSomeFolder",
        "https://fantia.jp/posts/444\tSomeFolder",
    ]
    # recorded partial stays parked until it completes; fully locked is released
    assert records.read_lines(paths.skip) == ["https://fantia.jp/posts/333"]
    assert not any(
        key in skip for key in known.keys("https://fantia.jp/posts/444")
    )


def test_fanclub_listing_failure_is_retried_not_crawled(tmp_path, monkeypatch):
    rule = parse_rule(
        r"fantia.jp engine=gdl expand=^/fanclubs/(\d+)/?$ "
        r"pageurl=https://{host}/fanclubs/{id}/posts?page={page} "
        r"itemlink=/posts/(\d+) posturl=https://{host}/posts/{id}"
    )
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / "dest", dry_run=False)
    monkeypatch.setattr(
        worker_module.urllib.request, "build_opener",
        lambda *handlers: _FakeOpener({}),
    )
    calls: list[str] = []
    monkeypatch.setattr(worker_module, "run", lambda *a, **k: calls.append("run") or (1, ""))
    worker = Worker(
        paths, settings, Engines(gdl="gallery-dl"), knowledge(rule),
    )
    verdict = worker.download(
        "https://fantia.jp/fanclubs/9",
        dest=tmp_path / "dest",
        lane_log=tmp_path / "lane1.log",
        result=tmp_path / "lane1.result",
        archive=tmp_path / "lane1.archive",
    )
    assert verdict == "FAILED"
    assert calls == []
