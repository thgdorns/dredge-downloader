import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import dredge.worker as worker_module
from dredge.config import Paths, Settings
from dredge.engines import Engines
from dredge.sites import MirrorTable, SiteRule, parse_rule
from dredge.urls import Knowledge
from dredge.worker import Worker, _no_formats_extractor, gallery_key, gp_peak_until, peak_ends


def knowledge(rule: SiteRule | None = None) -> Knowledge:
    rules = {rule.host: rule} if rule else {}
    return Knowledge(rules=rules, global_rule=SiteRule(host="*"), mirrors=MirrorTable())


def make_runner(behaviour: dict[str, dict]):
    """Fake engine call: writes the "downloaded" files and the manifest."""

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None):
        engine = "gdl" if Path(str(args[0])).stem.lower() in ("gdl", "gallery-dl") else "yt"
        spec = behaviour.get(engine, {})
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
        if dest and "--write-info-json" in args and spec.get("info") is not None:
            # the post metadata gallery-dl writes even when every file is skipped
            info_dir = dest / spec.get("info_dir", "")
            info_dir.mkdir(parents=True, exist_ok=True)
            (info_dir / "info.json").write_text(
                json.dumps(spec["info"]), encoding="utf-8"
            )
        names = spec.get("files") or ([spec["file"]] if spec.get("file") else [])
        saved: list[str] = []
        if dest:
            dest.mkdir(parents=True, exist_ok=True)
            for name in names:
                path = dest / name
                path.write_bytes(b"x" * spec.get("size", 200_000))
                saved.append(str(path))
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
    the post is dead - like a kemono post whose file URLs answer 404. The
    description stays a preference, so nothing is written by default.
    """
    behaviour = {"gdl": {
        "rc": 0,
        "text": "[pawchive][info] 1: Skipping abc.jpg ('preview only')",
        "files": [],
        "info": {"id": "1", "title": "A post", "content": "<p>Hello</p>"},
        "info_dir": "creator/1",
    }}

    verdict, root = run(
        tmp_path, monkeypatch, behaviour, url="https://example.com/post/1"
    )

    assert verdict == "OFFLINE"
    assert not list((root / "dest").rglob("*.description"))
    assert not list((root / "dest").rglob("info.json"))


def test_a_preview_only_post_is_offline_but_keeps_its_text_when_asked(
    tmp_path, monkeypatch
):
    """With preview_description on, the dead post still leaves its text.

    The post is offline (the full files are gone), but the post text is the only
    thing that can still be saved, so the .description is written beside nothing.
    """
    behaviour = {"gdl": {
        "rc": 0,
        "text": "[pawchive][info] 1: Skipping abc.jpg ('preview only')",
        "files": [],
        "info": {
            "id": "1",
            "title": "A post",
            "content": "<p>Hello &amp; welcome</p><p>second line</p>",
            "published": "2025-12-30T22:02:47",
        },
        "info_dir": "creator/1",
    }}

    verdict, root = run(
        tmp_path, monkeypatch, behaviour, url="https://example.com/post/1",
        preview_description="on",
    )

    assert verdict == "OFFLINE"
    description = root / "dest" / "creator" / "1" / "1_A post.description"
    assert description.exists()
    text = description.read_text(encoding="utf-8")
    assert "Hello & welcome" in text
    assert "second line" in text
    assert "https://example.com/post/1" in text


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
    the link is parked (skip.txt), not failed: the same folder with its key is
    the same archive key and stays fetchable.
    """
    rule = parse_rule('mega.nz engine=megadl')
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / 'dest', dry_run=False)

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None):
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
    rule = parse_rule('pawchive.pw engine=gdl')
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / 'dest', dry_run=False)
    calls: list[list[str]] = []

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None):
        calls.append(list(args))
        text = "Unsupported URL: https://pawchive.pw/patreon/post/166153284"
        if sink:
            for line in text.splitlines():
                sink(line)
        return 1, text

    monkeypatch.setattr(worker_module, 'run', fake)
    worker = Worker(paths, settings, Engines(gdl='gallery-dl'), knowledge(rule))
    canonical = 'https://pawchive.pw/patreon/user/179582398/post/166153284'
    monkeypatch.setattr(worker, '_redirect_target', lambda url: canonical)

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
    rule = parse_rule('pawchive.pw engine=gdl')
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / 'dest', dry_run=False)
    calls: list[list[str]] = []

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None):
        calls.append(list(args))
        return 1, 'Unsupported URL: https://pawchive.pw/patreon/post/1'

    monkeypatch.setattr(worker_module, 'run', fake)
    worker = Worker(paths, settings, Engines(gdl='gallery-dl'), knowledge(rule))
    monkeypatch.setattr(worker, '_redirect_target', lambda url: None)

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

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None):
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

    assert verdict == 'FAILED'
    log = (tmp_path / 'lane1.log').read_text(encoding='utf-8')
    assert 'blocked this link' in log
    assert 'blocked this IP' not in log


def test_a_wrong_mega_key_is_parked_not_failed(tmp_path, monkeypatch):
    """A 22-character key from another folder decrypts nothing.

    megatools answers "Skipping FS node … malformed attributes", which means the
    folder answered but the key is wrong - not that the folder is gone. Retrying
    the same link cannot help, so it is parked like an incomplete one.
    """
    rule = parse_rule('mega.nz engine=megadl')
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / 'dest', dry_run=False)

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None):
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

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None):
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


def test_a_folderview_link_is_given_to_gdown_as_a_folder(tmp_path, monkeypatch):
    """gdown reads the last path segment as the id: "folderview" is not one.

    The sites.txt rewrite turns the legacy shape into /drive/folders/<id> (for
    the engine and for the archive key), and --folder tells gdown to treat it as
    a folder - without it a /drive/u/0/folders link is downloaded as a file.
    """
    rule = parse_rule(
        r"drive.google.com engine=gdown "
        r"rewrite=^https?://drive\.google\.com/folderview\?id=([A-Za-z0-9_-]+).*$"
        r"=>https://drive.google.com/drive/folders/\1"
    )
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / "dest", dry_run=False)
    calls: list[list[str]] = []

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None):
        calls.append(list(args))
        target = Path(args[args.index("-O") + 1].rstrip("\\/"))
        target.mkdir(parents=True, exist_ok=True)
        (target / "clip.mp4").write_bytes(b"x" * 200_000)
        return 0, ""

    monkeypatch.setattr(worker_module, "run", fake)
    monkeypatch.setattr(
        worker_module, "drive_folder_name", lambda fid, timeout=15.0: "aih kob"
    )
    worker = Worker(paths, settings, Engines(gdown="gdown"), knowledge(rule))

    verdict = worker.download(
        "https://drive.google.com/folderview?id=0B6mvlPjq2f4UbW1xNkdWSnQ0NHc&usp=sharing",
        dest=tmp_path / "dest",
        lane_log=tmp_path / "lane1.log",
        result=tmp_path / "lane1.result",
        archive=tmp_path / "lane1.archive",
    )

    assert verdict == "OK|gdown"
    assert "--folder" in calls[0]
    assert (
        "https://drive.google.com/drive/folders/0B6mvlPjq2f4UbW1xNkdWSnQ0NHc"
        in calls[0]
    )


def test_a_deleted_drive_file_is_offline_not_failed(tmp_path, monkeypatch):
    """gdown says the same thing for a deleted file and a throttled one."""
    rule = parse_rule("drive.google.com engine=gdown")
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / "dest", dry_run=False)

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None):
        return 1, (
            "Failed to retrieve file url: Cannot retrieve the public link of the "
            "file. You may need to change the permission to 'Anyone with the "
            "link', or have had many accesses."
        )

    monkeypatch.setattr(worker_module, "run", fake)
    monkeypatch.setattr(
        worker_module, "drive_file_gone", lambda url, timeout=15.0: True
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

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None):
        return 1, (
            "Cannot retrieve the public link of the file. You may need to change "
            "the permission to 'Anyone with the link', or have had many accesses."
        )

    monkeypatch.setattr(worker_module, "run", fake)
    monkeypatch.setattr(
        worker_module, "drive_file_gone", lambda url, timeout=15.0: False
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


def test_a_drive_folder_is_named_after_the_folder_not_its_id(tmp_path, monkeypatch):
    rule = parse_rule('drive.google.com engine=gdown')
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / 'dest', dry_run=False)
    paths.cookies.parent.mkdir(parents=True, exist_ok=True)
    paths.cookies.write_text('# Netscape HTTP Cookie File\n', encoding='utf-8')
    calls: list[list[str]] = []

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None):
        calls.append(list(args))
        target = Path(args[args.index('-O') + 1])
        target.mkdir(parents=True, exist_ok=True)
        (target / 'clip.mp4').write_bytes(b'x' * 10)
        return 0, 'Download completed'

    monkeypatch.setattr(worker_module, 'run', fake)
    monkeypatch.setattr(
        worker_module, 'drive_folder_name', lambda fid, timeout=15.0: '加长HMV'
    )
    worker = Worker(paths, settings, Engines(gdown='gdown'), knowledge(rule))
    verdict = worker.download(
        'https://drive.google.com/drive/folders/FOLDERID?usp=sharing',
        dest=tmp_path / 'dest',
        lane_log=tmp_path / 'lane1.log',
        result=tmp_path / 'lane1.result',
        archive=tmp_path / 'lane1.archive',
    )

    assert verdict == 'OK|gdown'
    assert Path(calls[0][calls[0].index('-O') + 1]).name == '加长HMV'


def test_a_drive_folder_falls_back_to_the_id(monkeypatch):
    class Fake:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return b'not a drive page'

    monkeypatch.setattr(worker_module.urllib.request, 'urlopen', lambda *a, **k: Fake())
    assert worker_module.drive_folder_name('abc123') == ''


def test_a_drive_folder_name_is_cleaned(monkeypatch):
    class Fake:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return b'<title>a/b: c &#x27;d&#x27; - Google Drive</title>'

    monkeypatch.setattr(worker_module.urllib.request, 'urlopen', lambda *a, **k: Fake())
    assert worker_module.drive_folder_name('abc123') == "a_b_ c 'd'"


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

    links = listing_page_links(gallery, None, [3, 459, 461, 462])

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

    assert listing_page_links(gallery, None, [3, 12]) is None


def test_a_page_list_on_a_gallery_is_fetched_as_image_page_links(tmp_path, monkeypatch):
    """The page list becomes /s/ links, one gallery-dl call with --range 1 each."""
    rule = parse_rule("e-hentai.org engine=gdl")
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / "dest", dry_run=False)
    calls: list[list[str]] = []

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None):
        calls.append(list(args))
        return 0, ""

    monkeypatch.setattr(worker_module, "run", fake)
    monkeypatch.setattr(
        worker_module, "listing_page_links",
        lambda url, cookies, pages, timeout=20.0: [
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
    rule = parse_rule("e-hentai.org engine=gdl")
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / "dest", dry_run=False)
    hashes = {459: "c339d6c4b6", 461: "52f2b498fb"}

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None):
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
        lambda url, cookies, pages, timeout=20.0: [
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
    rule = parse_rule("e-hentai.org engine=gdl")
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / "dest", dry_run=False)
    calls: list[list[str]] = []

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None):
        calls.append(list(args))
        return 0, ""

    monkeypatch.setattr(worker_module, "run", fake)
    monkeypatch.setattr(
        worker_module, "listing_page_links", lambda url, cookies, pages, timeout=20.0: None,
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

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None):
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

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None):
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


def test_a_pending_import_is_parked_with_its_text(tmp_path, monkeypatch):
    """The archive has the post but not its files yet: park it, keep the text.

    gallery-dl answers every file URL with 404 while it warns "Incomplete/Missing
    file import ('pending')". Retrying that is pointless until the mirror
    imports the post, so the link goes to skip.txt - but the post text is worth
    saving now, because it is all that exists.
    """
    behaviour = {"gdl": {
        "rc": 1,
        "text": (
            "[pawchive][warning] 1: Incomplete/Missing file import ('pending')\n"
            "[download][error] Failed to download 1_title_01_001.jpg"
        ),
        "files": [],
        "info": {
            "id": "1",
            "title": "A pending post",
            "content": "<p>coming soon</p>",
            "published": "2026-06-10T22:00:00",
        },
        "info_dir": "creator/1",
    }}

    verdict, root = run(
        tmp_path, monkeypatch, behaviour, url="https://example.com/post/1",
        preview_description="on",
    )

    assert verdict == "PENDING|gallery-dl"
    description = root / "dest" / "creator" / "1" / "1_A pending post.description"
    assert description.exists()
    assert "coming soon" in description.read_text(encoding="utf-8")


def test_a_scraped_import_with_only_previews_is_parked(tmp_path, monkeypatch):
    """The size-limit note in gallery-dl's own words: retryable, not dead.

    A post whose full files exceed pawchive's archive size limit answers with
    "Incomplete/Missing file import ('scraped')" and preview-only skips. The
    site says the files can arrive later (favorite the creator), so the link is
    parked in skip.txt - unlike a preview-only post with no such warning.
    """
    behaviour = {"gdl": {
        "rc": 0,
        "text": (
            "[pawchive][warning] 1: Incomplete/Missing file import ('scraped')\n"
            "[pawchive][info] 1: Skipping abc.jpg ('preview only')"
        ),
        "files": [],
        "info": {
            "id": "1",
            "title": "An oversized post",
            "content": "<p>one file is too big</p>",
            "published": "2026-10-01T04:00:11",
        },
        "info_dir": "creator/1",
    }}

    verdict, root = run(
        tmp_path, monkeypatch, behaviour, url="https://example.com/post/1",
        preview_description="on",
    )

    assert verdict == "PENDING|gallery-dl"
    description = root / "dest" / "creator" / "1" / "1_An oversized post.description"
    assert description.exists()
    assert "one file is too big" in description.read_text(encoding="utf-8")


def test_a_description_rule_writes_one_description_and_no_json(tmp_path, monkeypatch):
    """`description` on the rule: one <id>_<title>.description, no info.json.

    gallery-dl is asked for --write-info-json (one file per post) instead of the
    per-file metadata postprocessor; Dredge turns that into the plain-text
    sidecar and removes the json again, so the post folder keeps exactly one
    description.
    """
    rule = parse_rule("example.com engine=gdl description")
    behaviour = {"gdl": {
        "rc": 0,
        "files": ["a.jpg"],
        "info": {
            "id": "1",
            "title": "A post",
            "content": "<p>hello &amp; welcome</p>",
            "published": "2026-01-01T00:00:00",
        },
        "info_dir": "creator/1",
    }}

    verdict, root = run(
        tmp_path, monkeypatch, behaviour, rule=rule,
        url="https://example.com/post/1",
    )

    assert verdict == "OK|gallery-dl"
    folder = root / "dest" / "creator" / "1"
    description = folder / "1_A post.description"
    assert description.exists()
    assert "hello & welcome" in description.read_text(encoding="utf-8")
    assert not (folder / "info.json").exists()
    assert not list(folder.glob("*.json"))


def test_a_description_rule_does_not_ask_for_info_json_on_a_creator_page(
    tmp_path, monkeypatch
):
    """A creator page would leave one info.json per post behind."""
    rule = parse_rule(
        "example.com engine=gdl description playlist=user postid=^(\\d+)_ "
        "posturl=https://{host}/{service}/user/{user}/post/{id}"
    )
    calls: list[list[str]] = []

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None):
        calls.append(list(args))
        return 0, ""

    monkeypatch.setattr(worker_module, "run", fake)
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / "dest", dry_run=False)
    worker = Worker(paths, settings, Engines(gdl="gallery-dl"), knowledge(rule))
    worker.download(
        "https://example.com/patreon/user/12345",
        dest=tmp_path / "dest",
        lane_log=tmp_path / "lane1.log",
        result=tmp_path / "lane1.result",
        archive=tmp_path / "lane1.archive",
    )

    assert calls
    assert all("--write-info-json" not in call for call in calls)


def test_a_private_video_is_parked_not_failed(tmp_path, monkeypatch):
    """yt-dlp names the condition, and no retry can change it: skip.txt, not fail.txt."""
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

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None):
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

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None):
        calls.append(list(args))
        target = Path(args[args.index('-O') + 1])
        target.mkdir(parents=True, exist_ok=True)
        (target / 'clip.mp4').write_bytes(b'x' * 200_000)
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


def test_a_private_drive_link_falls_back_to_the_cookie_jar(tmp_path, monkeypatch):
    rule = parse_rule('drive.google.com engine=gdown')
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / 'dest', dry_run=False)
    paths.cookies.parent.mkdir(parents=True, exist_ok=True)
    paths.cookies.write_text('# Netscape HTTP Cookie File\n', encoding='utf-8')
    calls: list[list[str]] = []

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None):
        calls.append(list(args))
        if '--no-cookies' not in args:
            target = Path(args[args.index('-O') + 1])
            target.mkdir(parents=True, exist_ok=True)
            (target / 'clip.mp4').write_bytes(b'x' * 200_000)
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

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None):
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


def test_a_killed_mega_download_keeps_its_partial_file(tmp_path, monkeypatch):
    rule = parse_rule('mega.nz engine=megadl')
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / 'dest', dry_run=False)

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None):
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

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None):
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


def test_a_mega_folder_uses_its_online_name(tmp_path, monkeypatch):
    rule = parse_rule("mega.nz engine=megadl")
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / "dest", dry_run=False)
    targets: list[Path] = []

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None):
        target = Path(args[args.index("--path") + 1])
        targets.append(target)
        (target / "clip.mp4").write_bytes(b"x" * 200_000)
        return 0, ""

    monkeypatch.setattr(worker_module, "run", fake)
    monkeypatch.setattr(worker_module, "mega_folder_name", lambda url: "VR")
    worker = Worker(
        paths, settings, Engines(megadl="megatools"), knowledge(rule),
        filehosts=("mega.nz",),
    )
    verdict = worker.download(
        "https://mega.nz/folder/ABC#key",
        dest=tmp_path / "dest",
        lane_log=tmp_path / "lane1.log",
        result=tmp_path / "lane1.result",
        archive=tmp_path / "lane1.archive",
    )

    assert verdict == "OK|megadl"
    assert targets == [tmp_path / "dest" / "VR"]
    assert (tmp_path / "dest" / "VR" / "clip.mp4").exists()


def test_gallery_dl_uses_the_ytdlp_display_name_for_the_author_folder(
    tmp_path, monkeypatch
):
    rule = parse_rule("iwara.tv engine=gdl author=yt-dlp")
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / "dest", dry_run=False)
    calls: list[list[str]] = []

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None):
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

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None):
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

    Without the pin the same failure retries as yt-dlp-native, then the
    all-extractor pass, then gallery-dl - three attempts that can only repeat
    the answer, which is what made every iwara file look like it "used" four
    engines.
    """
    rule = parse_rule("example.com engine=yt-dlp")
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / "dest", dry_run=False)
    calls: list[list[str]] = []

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None):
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

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None):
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

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None):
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

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None):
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
    assert (tmp_path / "dest" / "clip.mp4").is_file()


def test_a_drive_folder_link_gets_a_folder_named_by_its_id(tmp_path, monkeypatch):
    rule = parse_rule("drive.google.com engine=gdown")
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / "dest", dry_run=False)
    calls: list[list[str]] = []

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None):
        calls.append(list(args))
        target = Path(args[args.index("-O") + 1])
        target.mkdir(parents=True, exist_ok=True)
        (target / "clip.mp4").write_bytes(b"x" * 200_000)
        return 0, ""

    monkeypatch.setattr(worker_module, "run", fake)
    # No network in a unit test: an empty name keeps the id-based fallback.
    monkeypatch.setattr(
        worker_module, "drive_folder_name", lambda fid, timeout=15.0: ""
    )
    worker = Worker(paths, settings, Engines(gdown="gdown"), knowledge(rule))
    verdict = worker.download(
        "https://drive.google.com/drive/folders/15uNXeRBIhVvZJIhL4yTw4IsStMhUaaxl",
        dest=tmp_path / "dest",
        lane_log=tmp_path / "lane1.log",
        result=tmp_path / "lane1.result",
        archive=tmp_path / "lane1.archive",
    )

    assert verdict == "OK|gdown"
    assert calls[0][calls[0].index("-O") + 1] == str(
        tmp_path / "dest" / "15uNXeRBIhVvZJIhL4yTw4IsStMhUaaxl"
    )
    assert (tmp_path / "dest" / "15uNXeRBIhVvZJIhL4yTw4IsStMhUaaxl" / "clip.mp4").is_file()


def test_a_drive_file_with_no_extension_is_still_a_download(tmp_path, monkeypatch):
    """Drive keeps whatever name it was given, and plenty carry no extension."""
    rule = parse_rule("drive.google.com engine=gdown")
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / "dest", dry_run=False)

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None):
        target = Path(args[args.index("-O") + 1])
        target.mkdir(parents=True, exist_ok=True)
        (target / "60FPS_LOWBIT").write_bytes(b"x" * 200_000)
        return 0, ""

    monkeypatch.setattr(worker_module, "run", fake)
    monkeypatch.setattr(
        worker_module, "drive_folder_name", lambda fid, timeout=15.0: "olaol"
    )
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

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None):
        target = Path(args[args.index("-O") + 1])
        target.mkdir(parents=True, exist_ok=True)
        (target / "mine.mp4").write_bytes(b"x" * 200_000)
        # Another lane, another link, the same destination root.
        other = tmp_path / "dest" / "Phel" / "159011225"
        other.mkdir(parents=True, exist_ok=True)
        (other / "theirs.jpg").write_bytes(b"x" * 1000)
        return 0, ""

    monkeypatch.setattr(worker_module, "run", fake)
    monkeypatch.setattr(
        worker_module, "drive_folder_name", lambda fid, timeout=15.0: "olaol"
    )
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

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None):
        calls.append(list(args))
        target = Path(args[args.index("-O") + 1])
        target.mkdir(parents=True, exist_ok=True)
        (target / "clip.mp4").write_bytes(b"x" * 200_000)
        return 0, ""

    monkeypatch.setattr(worker_module, "run", fake)
    monkeypatch.setattr(
        worker_module, "resolve_short_url", lambda url, hosts: final
    )
    monkeypatch.setattr(
        worker_module, "drive_folder_name", lambda fid, timeout=15.0: ""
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
    assert calls[0][calls[0].index("-O") + 1] == str(
        tmp_path / "dest" / "15uNXeRBIhVvZJIhL4yTw4IsStMhUaaxl"
    )
    assert (tmp_path / "dest" / "15uNXeRBIhVvZJIhL4yTw4IsStMhUaaxl" / "clip.mp4").is_file()


def test_gdown_uses_a_throwaway_copy_of_the_cookies(tmp_path, monkeypatch):
    rule = parse_rule("drive.google.com engine=gdown")
    paths = Paths(tmp_path)
    paths.ensure()
    settings = Settings.load(paths, dest_default=tmp_path / "dest", dry_run=False)
    paths.cookies.parent.mkdir(parents=True, exist_ok=True)
    paths.cookies.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")
    calls: list[list[str]] = []
    contents: list[str] = []

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None):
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

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None):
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
    assert gallery_key(
        "https://exhentai.org/g/3342879/0a285f5372/#?page=3"
    ) == ("3342879", "0a285f5372")
    assert gallery_key(
        "https://e-hentai.org/g/3342879/0a285f5372/"
    ) == ("3342879", "0a285f5372")
    assert gallery_key("https://e-hentai.org/s/7265af9aec/3342879-1") is None


def test_low_quality_asks_gallery_dl_for_the_resized_copy(tmp_path, monkeypatch):
    rule = parse_rule("exhentai.org engine=gdl also=e-hentai.org")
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
    rule = parse_rule("exhentai.org engine=gdl also=e-hentai.org")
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


def test_a_peak_gallery_waits_instead_of_paying_gp(tmp_path, monkeypatch):
    rule = parse_rule("exhentai.org engine=gdl serial=2 also=e-hentai.org")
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
    monkeypatch.setattr(worker_module, "peak_ends", lambda moment: end)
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
    rule = parse_rule("exhentai.org engine=gdl also=e-hentai.org")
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


def test_a_post_with_no_files_is_recorded_with_its_text(tmp_path, monkeypatch):
    """--write-info-json alone is not a success; the .description row is."""
    rule = parse_rule("pawchive.pw engine=gdl description")
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / "dest", dry_run=False)

    def fake(args, **kwargs):
        if "--write-info-json" in args:
            folder = Path(args[args.index("-d") + 1]) / "7pupu" / "168050383"
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "info.json").write_text(
                json.dumps({"id": "168050383", "title": "Monthly announcement",
                            "content": "just text"}),
                encoding="utf-8",
            )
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

    assert verdict == "OK|gallery-dl"
    kept = tmp_path / "dest" / "7pupu" / "168050383" / "168050383_Monthly announcement.description"
    assert kept.is_file()
    assert not (kept.parent / "info.json").exists()
    archive = (tmp_path / "lane1.archive").read_text(encoding="utf-8")
    assert "pawchive.pw/patreon/user/26103371/post/168050383" in archive
    assert kept.name in archive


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
    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None):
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


def test_an_archive_skip_with_files_on_disk_stays_a_success(tmp_path, monkeypatch):
    """Nothing to fix when the skipped files really are there."""
    rule = parse_rule("pawchive.pw engine=gdl description")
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

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None):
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

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None):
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

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None):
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
    rule = parse_rule("pawchive.pw playlist=user engine=gdl")
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / "dest", dry_run=False)
    known = knowledge(rule)
    seen = set(known.keys("https://pawchive.pw/patreon/user/9/post/222"))
    worker = Worker(paths, settings, Engines(gdl="gallery-dl"), known, seen=seen)

    monkeypatch.setattr(
        worker, "_get_json",
        lambda url: [{"id": "111"}, {"id": "222"}, {"id": "333"}],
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


def test_a_post_url_is_not_expanded_and_an_api_failure_falls_back(tmp_path, monkeypatch):
    rule = parse_rule("pawchive.pw playlist=user engine=gdl")
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / "dest", dry_run=False)
    calls: list[list[str]] = []

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None):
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
    monkeypatch.setattr(worker, "_get_json", lambda url: None)
    creator = worker.download(
        "https://pawchive.pw/patreon/user/9",
        dest=tmp_path / "dest",
        lane_log=tmp_path / "lane2.log",
        result=tmp_path / "lane2.result",
        archive=tmp_path / "lane2.archive",
    )
    assert calls
    assert not creator.startswith("OK|expanded")


def test_a_429_for_a_missing_file_does_not_park_the_host(tmp_path, monkeypatch):
    """pawchive answers a missing file with 429 and then 404 for that same URL."""
    rule = parse_rule("pawchive.pw engine=gdl")
    paths = Paths(tmp_path)
    settings = Settings.load(paths, dest_default=tmp_path / "dest", dry_run=False)
    url = "https://n4.pawchive.pw/data/18b/d7/x.jpg"
    text = (
        f"[downloader.http][warning] '429 Too Many Requests' for '{url}' (1/5)\n"
        f"[downloader.http][warning] '404 Not Found' for '{url}'\n"
        "[download][error] Failed to download 20221007.jpg"
    )

    def fake(args, *, cwd=None, sink=None, timeout=None, stop_on=None, stall=None):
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

    assert page_from_fragment("https://exhentai.org/s/0d7a67fffe/4298993-106") == "1"
    assert page_from_fragment("https://e-hentai.org/s/0d7a67fffe/4298993-15") == "1"
    # a gallery link keeps meaning "the whole gallery"
    assert page_from_fragment("https://exhentai.org/g/4298993/0a285f5372/") is None
    # another site's /s/ path is not an e-hentai page
    assert page_from_fragment("https://example.com/s/abcdef/1-2") is None


def test_an_iwara_not_found_is_offline_not_a_login_wall(tmp_path, monkeypatch):
    """A logged-in iwara API answers errors.notFound for a deleted video."""
    verdict, _ = run(
        tmp_path, monkeypatch,
        {"yt": {"rc": 1, "text": (
            "ERROR: [iwara] r8gywcr2ekhd1lgr2: Iwara says: errors.notFound"
        )}},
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
        url="https://www.iwara.tv/video/omxw9eW9BF5tdg",
    )

    assert verdict == "OFFLINE"


def test_a_text_only_post_keeps_its_description_and_is_recorded(tmp_path, monkeypatch):
    """gallery-dl exits 0 and writes nothing; the post text is the download."""
    url = "https://pawchive.pw/patreon/user/19506050/post/121480171"
    info = {
        "id": "121480171",
        "title": "A text-only update",
        "content": "<p>Hello <b>world</b>.</p>",
        "published": "2026-12-01T12:00:00",
    }

    verdict, root = run(
        tmp_path, monkeypatch,
        {"gdl": {"rc": 0, "text": "", "info": info, "info_dir": "121480171"}},
        rule=parse_rule("pawchive.pw description"),
        url=url,
    )

    assert verdict == "OK|gallery-dl"
    descriptions = list(root.rglob("*.description"))
    assert len(descriptions) == 1
    text = descriptions[0].read_text(encoding="utf-8")
    assert "A text-only update" in text
    assert "Hello world." in text
    archive = (root / "lane1.archive").read_text(encoding="utf-8")
    assert "pawchive.pw/patreon/user/19506050/post/121480171" in archive
    assert descriptions[0].name in archive
