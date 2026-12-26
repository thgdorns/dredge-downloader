import time

from dredge import clipboard
from dredge.clipboard import extract_urls


def test_extract_urls_dedupes_and_trims_punctuation():
    text = "look: https://example.com/a). and https://example.com/b?x=1, twice https://example.com/a"
    assert extract_urls(text) == ["https://example.com/a", "https://example.com/b?x=1"]


def test_ignores_non_urls():
    assert extract_urls("no links here") == []


def test_extract_urls_accepts_bare_links_and_adds_https():
    text = (
        "mega.nz/folder/rUtWgSyT#tt9bHcsSjrF52iyS6vvZvg\n"
        "  mediafire.com/folder/kyd995ipbxa7i  \n"
    )
    assert extract_urls(text) == [
        "https://mega.nz/folder/rUtWgSyT#tt9bHcsSjrF52iyS6vvZvg",
        "https://mediafire.com/folder/kyd995ipbxa7i",
    ]


def test_a_bare_link_keeps_its_tab_author():
    assert extract_urls("mega.nz/folder/abc#key\tAdemar440") == [
        "https://mega.nz/folder/abc#key\tAdemar440"
    ]


def test_the_same_link_with_and_without_scheme_is_one():
    text = "mega.nz/folder/abc#key\nhttps://mega.nz/folder/abc#key\n"
    assert extract_urls(text) == ["https://mega.nz/folder/abc#key"]


def test_a_tab_after_the_url_keeps_the_destination():
    assert extract_urls("https://example.com/a\tSome Author") == [
        "https://example.com/a\tSome Author"
    ]
    assert extract_urls("https://example.com/a\tG:\\Downloads\\Author") == [
        "https://example.com/a\tG:\\Downloads\\Author"
    ]


def test_an_empty_destination_keeps_a_third_referrer_column():
    line = "https://mega.nz/folder/abc#key/file/x\t\tMMD_upload/2022_04/clip.mp4"
    assert extract_urls(line) == [line]


def test_tab_separated_destination_and_referrer_columns_are_kept():
    line = "https://example.com/a\tAuthor\tMMD_upload/clip.mp4"
    assert extract_urls(line) == [line]


def test_text_after_the_url_without_a_tab_is_ignored():
    assert extract_urls("https://example.com/a and some words") == [
        "https://example.com/a"
    ]


def test_a_copy_that_arrives_twice_is_one_event(monkeypatch):
    """The same copy carries two flavours; only one should reach the queue.

    The plain-text and rich-text flavour of one copy differ by padding, so the
    text hash differs and the URL is delivered twice - which looked like "queued,
    then already in the queue".
    """
    seq = iter([1, 2, 3])
    texts = iter(["https://example.com/a", "https://example.com/a\n"])
    monkeypatch.setattr(clipboard, "_sequence_number", lambda: next(seq))
    monkeypatch.setattr(clipboard, "_paste", lambda: next(texts))
    watcher = clipboard.ClipboardWatcher()

    assert watcher.poll() == ["https://example.com/a"]
    assert watcher.poll() == []


def test_a_different_url_is_not_swallowed_by_the_window(monkeypatch):
    seq = iter([1, 2])
    texts = iter(["https://example.com/a", "https://example.com/b"])
    monkeypatch.setattr(clipboard, "_sequence_number", lambda: next(seq))
    monkeypatch.setattr(clipboard, "_paste", lambda: next(texts))
    watcher = clipboard.ClipboardWatcher()

    assert watcher.poll() == ["https://example.com/a"]
    assert watcher.poll() == ["https://example.com/b"]


def test_the_window_expires(monkeypatch):
    seq = iter([1, 2])
    texts = iter(["https://example.com/a", "https://example.com/a\n"])
    monkeypatch.setattr(clipboard, "_sequence_number", lambda: next(seq))
    monkeypatch.setattr(clipboard, "_paste", lambda: next(texts))
    watcher = clipboard.ClipboardWatcher(dedupe_seconds=0)

    assert watcher.poll() == ["https://example.com/a"]
    assert watcher.poll() == ["https://example.com/a"]


def test_capture_appends_polled_urls_to_the_inbox(tmp_path, monkeypatch):
    class FakeWatcher:
        def __init__(self, interval: float = 0.25) -> None:
            self.sent = False

        def poll(self):
            if self.sent:
                return []
            self.sent = True
            return ["https://example.com/a"]

    monkeypatch.setattr(clipboard, "ClipboardWatcher", FakeWatcher)
    inbox = tmp_path / "clip-inbox.txt"
    capture = clipboard.Capture(inbox, interval=0.01)
    capture.start()
    try:
        for _ in range(100):
            if inbox.exists() and inbox.read_text(encoding="utf-8").strip():
                break
            time.sleep(0.01)
    finally:
        capture.stop()

    assert inbox.read_text(encoding="utf-8").splitlines() == ["https://example.com/a"]


def test_capture_idles_while_disabled_and_starts_when_enabled(tmp_path, monkeypatch):
    """Clipboard monitoring can be toggled live without restarting Dredge."""

    class FakeWatcher:
        def __init__(self, interval: float = 0.25) -> None:
            self.sent = False

        def poll(self):
            if self.sent:
                return []
            self.sent = True
            return ["https://example.com/a"]

    monkeypatch.setattr(clipboard, "ClipboardWatcher", FakeWatcher)
    enabled = {"on": False}
    inbox = tmp_path / "clipboard.txt"
    capture = clipboard.Capture(
        inbox, interval=0.01, enabled=lambda: enabled["on"]
    )
    capture.start()
    try:
        time.sleep(0.05)
        assert not inbox.exists() or inbox.read_text(encoding="utf-8").strip() == ""
        enabled["on"] = True
        for _ in range(100):
            if inbox.exists() and inbox.read_text(encoding="utf-8").strip():
                break
            time.sleep(0.01)
    finally:
        capture.stop()

    assert inbox.read_text(encoding="utf-8").splitlines() == ["https://example.com/a"]


def test_capture_reports_what_it_just_staged(tmp_path, monkeypatch):
    """The console says a copy landed in clipboard.txt, as it lands."""

    class FakeWatcher:
        def __init__(self, interval: float = 0.25) -> None:
            self.sent = False

        def poll(self):
            if self.sent:
                return []
            self.sent = True
            return ["https://example.com/a"]

    monkeypatch.setattr(clipboard, "ClipboardWatcher", FakeWatcher)
    staged: list[list[str]] = []
    capture = clipboard.Capture(
        tmp_path / "clipboard.txt", interval=0.01, on_added=staged.append
    )
    capture.start()
    try:
        for _ in range(100):
            if staged:
                break
            time.sleep(0.01)
    finally:
        capture.stop()

    assert staged == [["https://example.com/a"]]


def test_a_url_already_in_the_file_is_not_staged_twice(tmp_path, monkeypatch):
    """Copying a link twice is one line: clipboard.txt dedupes like queue.txt."""

    class FakeWatcher:
        def __init__(self, interval: float = 0.25) -> None:
            self.left = 2

        def poll(self):
            if not self.left:
                return []
            self.left -= 1
            return ["https://example.com/a"]

    monkeypatch.setattr(clipboard, "ClipboardWatcher", FakeWatcher)
    inbox = tmp_path / "clipboard.txt"
    inbox.write_text("https://example.com/a\n", encoding="utf-8")
    staged: list[list[str]] = []
    duplicates: list[list[str]] = []
    capture = clipboard.Capture(
        inbox, interval=0.01, on_added=staged.append, on_duplicate=duplicates.append
    )
    capture.start()
    try:
        for _ in range(50):
            time.sleep(0.01)
    finally:
        capture.stop()

    assert inbox.read_text(encoding="utf-8").splitlines() == ["https://example.com/a"]
    assert staged == []
    assert duplicates == [["https://example.com/a"], ["https://example.com/a"]]


def test_a_mixed_batch_stages_the_new_url_and_reports_the_duplicate(
    tmp_path, monkeypatch
):
    class FakeWatcher:
        def __init__(self, interval: float = 0.25) -> None:
            self.sent = False

        def poll(self):
            if self.sent:
                return []
            self.sent = True
            return [
                "https://example.com/a",
                "https://example.com/b",
                "https://example.com/b",
            ]

    monkeypatch.setattr(clipboard, "ClipboardWatcher", FakeWatcher)
    inbox = tmp_path / "clipboard.txt"
    inbox.write_text("https://example.com/a\n", encoding="utf-8")
    staged: list[list[str]] = []
    duplicates: list[list[str]] = []
    capture = clipboard.Capture(
        inbox, interval=0.01, on_added=staged.append, on_duplicate=duplicates.append
    )
    capture.start()
    try:
        for _ in range(50):
            if staged and duplicates:
                break
            time.sleep(0.01)
    finally:
        capture.stop()

    assert staged == [["https://example.com/b"]]
    assert duplicates == [["https://example.com/a"]]
    assert inbox.read_text(encoding="utf-8").splitlines() == [
        "https://example.com/a", "https://example.com/b",
    ]


def test_a_url_copied_twice_in_one_burst_is_one_line(tmp_path, monkeypatch):
    class FakeWatcher:
        def __init__(self, interval: float = 0.25) -> None:
            self.sent = False

        def poll(self):
            if self.sent:
                return []
            self.sent = True
            return ["https://example.com/a", "https://example.com/a"]

    monkeypatch.setattr(clipboard, "ClipboardWatcher", FakeWatcher)
    inbox = tmp_path / "clipboard.txt"
    staged: list[list[str]] = []
    capture = clipboard.Capture(inbox, interval=0.01, on_added=staged.append)
    capture.start()
    try:
        for _ in range(50):
            if staged:
                break
            time.sleep(0.01)
    finally:
        capture.stop()

    assert inbox.read_text(encoding="utf-8").splitlines() == ["https://example.com/a"]
    assert staged == [["https://example.com/a"]]


def test_a_failing_reporter_does_not_kill_capture(tmp_path, monkeypatch):
    class FakeWatcher:
        def __init__(self, interval: float = 0.25) -> None:
            self.sent = False

        def poll(self):
            if self.sent:
                return []
            self.sent = True
            return ["https://example.com/a"]

    def boom(urls):
        raise RuntimeError("printer fault")

    monkeypatch.setattr(clipboard, "ClipboardWatcher", FakeWatcher)
    inbox = tmp_path / "clipboard.txt"
    capture = clipboard.Capture(inbox, interval=0.01, on_added=boom)
    capture.start()
    try:
        for _ in range(100):
            if inbox.exists() and inbox.read_text(encoding="utf-8").strip():
                break
            time.sleep(0.01)
    finally:
        capture.stop()

    assert inbox.read_text(encoding="utf-8").splitlines() == ["https://example.com/a"]
