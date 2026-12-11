"""The panel page helpers that do not need a browser (log rendering)."""

from dredge.panel.app import _render_log


def test_log_lines_render_urls_as_links_and_escape_html():
    rendered = _render_log([
        "FAILED <script>alert(1)</script> https://example.com/a?x=1&y=2",
    ])

    assert "<script>" not in rendered
    assert "&lt;script&gt;" in rendered
    assert 'href="https://example.com/a?x=1&amp;y=2"' in rendered
    assert 'target="_blank"' in rendered
    assert ">https://example.com/a?x=1&amp;y=2</a>" in rendered


def test_log_lines_are_joined_with_breaks():
    rendered = _render_log(["one", "two"])

    assert rendered == "one<br>two"


def test_a_line_without_a_url_is_escaped_only():
    assert _render_log(["a & b"]) == "a &amp; b"


def test_log_warnings_render_first_in_amber():
    rendered = _render_log(["a"], warnings=["mega.nz: its links wait until 23:21"])

    assert rendered.startswith('<span class="text-amber-3 font-bold">')
    assert "mega.nz: its links wait until 23:21" in rendered


def test_a_single_file_path_becomes_a_file_link():
    rendered = _render_log(
        [r"OK|yt-dlp  https://example.com/1 -> E:\Downloads\creator\clip one.mp4"]
    )

    assert 'href="file:///E:/Downloads/creator/clip%20one.mp4"' in rendered
    assert ">clip one.mp4</a>" in rendered
    assert "color:#fff" in rendered


def test_a_batch_links_its_folder():
    rendered = _render_log(
        [r"OK|gallery-dl  https://example.com/2 -> 40 files in E:\Downloads\creator"]
    )

    assert 'href="file:///E:/Downloads/creator"' in rendered
    assert ">40 files</a>" in rendered


def test_a_bare_name_without_a_path_stays_text():
    rendered = _render_log(["OK|yt-dlp  https://example.com/3 -> clip.mp4"])

    assert "file://" not in rendered
    assert "clip.mp4</a>" not in rendered
    assert "clip.mp4" in rendered
