import time
from pathlib import Path

from dredge import clipboard, state
from dredge.config import Paths
from dredge.destinations import load_domains
from dredge.panel import actions
from dredge.support import Support, host_matches


def root(tmp_path: Path, *, strict: bool = True) -> Paths:
    paths = Paths(tmp_path)
    paths.ensure()
    paths.config.mkdir(parents=True, exist_ok=True)
    paths.settings.write_text(
        "[dest:default]\npath = E:\\Downloads\n"
        f"strict_generic = {'on' if strict else 'off'}\n",
        encoding="utf-8",
    )
    return paths


def test_load_domains_ignores_inline_comments(tmp_path):
    path = tmp_path / "domains.txt"
    path.write_text("example.com  # a note\n# comment\nother.org\n", encoding="utf-8")

    assert load_domains(path) == ("example.com", "other.org")


def test_support_matches_domains_subdomains_labels_and_config_lists(tmp_path):
    paths = root(tmp_path)
    paths.supported_sites.write_text(
        "engine.example  # generated\nvideo\n", encoding="utf-8"
    )
    paths.generic_sites.write_text("generic.example  # allowed generic\n", encoding="utf-8")
    paths.sites.write_text("rule.example keep=all\n", encoding="utf-8")
    paths.shorteners.write_text("tiny.example\n", encoding="utf-8")
    paths.filehosts.write_text("files.example\n", encoding="utf-8")
    support = Support.load(paths)

    assert support.supports("https://engine.example/a")
    assert support.supports("https://www.sub.engine.example/a")
    assert support.supports("https://video.tv/1")
    assert support.supports("https://generic.example/x")
    assert support.supports("https://rule.example/x")
    assert support.supports("https://tiny.example/x")
    assert support.supports("https://files.example/x")
    assert not support.supports("http://eae.com/")


def test_host_matches_does_not_match_a_partial_label():
    assert not host_matches("notevideo.example", ("video",))
    assert not host_matches("eae.com", ("youtube", "generic.example"))


def test_strict_mode_filters_queue_clipboard_single(tmp_path):
    paths = root(tmp_path)
    paths.supported_sites.write_text("youtube.com\n", encoding="utf-8")
    paths.clipboard.write_text(
        "https://youtube.com/watch?v=abc\nhttp://eae.com/\n", encoding="utf-8"
    )

    assert actions.queue_clipboard(paths, "https://youtube.com/watch?v=abc") == "queued"
    assert actions.queue_clipboard(paths, "http://eae.com/") == "unsupported"
    assert paths.queue.read_text(encoding="utf-8").splitlines() == [
        "https://youtube.com/watch?v=abc"
    ]
    assert paths.clipboard.read_text(encoding="utf-8").splitlines() == [
        "http://eae.com/"
    ]


def test_strict_mode_filters_clipboard_batch(tmp_path):
    paths = root(tmp_path)
    paths.supported_sites.write_text("youtube.com\n", encoding="utf-8")
    paths.clipboard.write_text(
        "https://youtube.com/watch?v=abc\nhttp://eae.com/\n", encoding="utf-8"
    )

    assert actions.queue_all_clipboard(paths) == (1, 1, 0)
    assert paths.queue.read_text(encoding="utf-8").splitlines() == [
        "https://youtube.com/watch?v=abc"
    ]
    assert paths.clipboard.read_text(encoding="utf-8").splitlines() == [
        "http://eae.com/"
    ]


def test_strict_mode_off_keeps_the_old_queue_behavior(tmp_path):
    paths = root(tmp_path, strict=False)
    paths.clipboard.write_text("http://eae.com/\n", encoding="utf-8")

    assert actions.queue_clipboard(paths, "http://eae.com/") == "queued"
    assert paths.queue.read_text(encoding="utf-8").strip() == "http://eae.com/"


def test_strict_mode_filters_edit_clipboard_queueing(tmp_path):
    paths = root(tmp_path)
    paths.supported_sites.write_text("youtube.com\n", encoding="utf-8")
    paths.clipboard.write_text(
        "https://youtube.com/watch?v=abc\nhttp://eae.com/\n", encoding="utf-8"
    )
    said: list[str] = []

    moved = state.edit_clipboard(
        paths, opener=lambda path: None, ask=lambda prompt: "y",
        out=said.append,
    )

    assert moved == 1
    assert paths.queue.read_text(encoding="utf-8").splitlines() == [
        "https://youtube.com/watch?v=abc"
    ]
    assert paths.clipboard.read_text(encoding="utf-8").splitlines() == [
        "http://eae.com/"
    ]
    assert any("unsupported link(s) filtered" in line for line in said)


def test_queue_clipboard_compares_the_url_only(tmp_path):
    paths = root(tmp_path, strict=False)
    paths.clipboard.write_text("https://example.com/a\tfolder-one\n", encoding="utf-8")
    paths.queue.write_text("https://example.com/a\tfolder-two\n", encoding="utf-8")

    assert actions.queue_clipboard(
        paths, "https://example.com/a\tfolder-one"
    ) == "already queued"
    assert paths.clipboard.read_text(encoding="utf-8").strip() == ""


def test_queue_all_clipboard_dedupes_by_url_not_destination(tmp_path):
    paths = root(tmp_path, strict=False)
    paths.clipboard.write_text(
        "https://example.com/a\tfolder-one\nhttps://example.com/a\tfolder-two\n",
        encoding="utf-8",
    )

    assert actions.queue_all_clipboard(paths) == (1, 1, 0)
    assert paths.queue.read_text(encoding="utf-8").splitlines() == [
        "https://example.com/a\tfolder-one"
    ]


def test_add_links_compares_the_url_only(tmp_path):
    paths = root(tmp_path, strict=False)
    paths.clipboard.write_text("https://example.com/a\tfolder-one\n", encoding="utf-8")

    added = actions.add_links(paths, "https://example.com/a\tfolder-two\n")

    assert added == 0
    assert paths.clipboard.read_text(encoding="utf-8").splitlines() == [
        "https://example.com/a\tfolder-one"
    ]


def test_edit_clipboard_dedupes_by_url_not_destination(tmp_path):
    paths = root(tmp_path, strict=False)
    paths.clipboard.write_text(
        "https://example.com/a\tfolder-one\nhttps://example.com/a\tfolder-two\n",
        encoding="utf-8",
    )

    moved = state.edit_clipboard(
        paths, opener=lambda path: None, ask=lambda prompt: "y",
        out=lambda message: None,
    )

    assert moved == 1
    assert paths.queue.read_text(encoding="utf-8").splitlines() == [
        "https://example.com/a\tfolder-one"
    ]


def test_extract_urls_compares_the_url_only():
    assert clipboard.extract_urls(
        "https://example.com/a\tfolder-one\nhttps://example.com/a\tfolder-two"
    ) == ["https://example.com/a\tfolder-one"]


def test_queue_clipboard_catches_a_canonical_queued_duplicate(tmp_path):
    paths = root(tmp_path, strict=False)
    paths.queue.write_text(
        "https://www.example.com/a/?utm_source=x\tfolder\n", encoding="utf-8"
    )
    paths.clipboard.write_text("https://example.com/a\n", encoding="utf-8")

    assert actions.queue_clipboard(paths, "https://example.com/a") == "already queued"
    assert paths.clipboard.read_text(encoding="utf-8").strip() == ""


def test_queue_clipboard_refuses_links_in_fail_offline_or_later(tmp_path):
    paths = root(tmp_path, strict=False)
    paths.fail.write_text("https://example.com/failed\n", encoding="utf-8")
    paths.offline.write_text("https://example.com/offline\n", encoding="utf-8")
    paths.skip.write_text("https://example.com/parked\n", encoding="utf-8")
    paths.clipboard.write_text(
        "https://example.com/failed\nhttps://example.com/offline\n"
        "https://example.com/parked\n",
        encoding="utf-8",
    )

    assert actions.queue_clipboard(paths, "https://example.com/failed") == "known failed"
    assert actions.queue_clipboard(paths, "https://example.com/offline") == "known failed"
    assert actions.queue_clipboard(paths, "https://example.com/parked") == "parked"
    assert not paths.queue.exists() or paths.queue.read_text(encoding="utf-8") == ""
    assert paths.clipboard.read_text(encoding="utf-8").strip() == ""


def test_queue_all_clipboard_skips_canonical_known_lists(tmp_path):
    paths = root(tmp_path, strict=False)
    paths.queue.write_text("https://www.example.com/queued\n", encoding="utf-8")
    paths.fail.write_text("https://example.com/failed\n", encoding="utf-8")
    paths.offline.write_text("https://example.com/offline\n", encoding="utf-8")
    paths.skip.write_text("https://example.com/parked\n", encoding="utf-8")
    paths.clipboard.write_text(
        "https://example.com/new\n"
        "https://example.com/queued?utm_source=x\n"
        "https://example.com/failed/\n"
        "https://example.com/offline/#frag\n"
        "https://example.com/parked\n",
        encoding="utf-8",
    )

    assert actions.queue_all_clipboard(paths) == (1, 4, 0)
    assert paths.queue.read_text(encoding="utf-8").splitlines() == [
        "https://www.example.com/queued",
        "https://example.com/new",
    ]


def test_queue_clipboard_matches_mirror_and_site_id_duplicates(tmp_path):
    paths = root(tmp_path, strict=False)
    paths.sites.write_text("example.com id=(\\d{6,})\n", encoding="utf-8")
    paths.mirrors.write_text("alias mirror.example example.com\n", encoding="utf-8")
    paths.queue.write_text(
        "https://example.com/videos/abc-1234567\n", encoding="utf-8"
    )
    paths.clipboard.write_text(
        "https://mirror.example/videos/other-1234567\n", encoding="utf-8"
    )

    assert actions.queue_clipboard(
        paths, "https://mirror.example/videos/other-1234567"
    ) == "already queued"


def test_edit_clipboard_skips_canonical_known_links(tmp_path):
    paths = root(tmp_path, strict=False)
    paths.queue.write_text("https://www.example.com/a/\n", encoding="utf-8")
    paths.fail.write_text("https://example.com/failed\n", encoding="utf-8")
    paths.clipboard.write_text(
        "https://example.com/a?utm_source=x\n"
        "https://example.com/failed\n"
        "https://example.com/new\n",
        encoding="utf-8",
    )
    said: list[str] = []

    moved = state.edit_clipboard(
        paths, opener=lambda path: None, ask=lambda prompt: "y", out=said.append,
    )

    assert moved == 1
    assert paths.queue.read_text(encoding="utf-8").splitlines() == [
        "https://www.example.com/a/",
        "https://example.com/new",
    ]
    assert any("duplicate/failed/parked" in line for line in said)


def test_capture_does_not_stage_the_same_url_with_another_folder(tmp_path, monkeypatch):
    class FakeWatcher:
        def __init__(self, interval: float = 0.25) -> None:
            self.sent = False

        def poll(self):
            if self.sent:
                return []
            self.sent = True
            return ["https://example.com/a\tfolder-two"]

    monkeypatch.setattr(clipboard, "ClipboardWatcher", FakeWatcher)
    inbox = tmp_path / "clipboard.txt"
    inbox.write_text("https://example.com/a\tfolder-one\n", encoding="utf-8")
    duplicates: list[list[str]] = []
    capture = clipboard.Capture(
        inbox, interval=0.01, on_duplicate=duplicates.append
    )
    capture.start()
    try:
        for _ in range(50):
            if duplicates:
                break
            time.sleep(0.01)
    finally:
        capture.stop()

    assert inbox.read_text(encoding="utf-8").splitlines() == [
        "https://example.com/a\tfolder-one"
    ]
    assert duplicates == [["https://example.com/a\tfolder-two"]]
