"""The panel page helpers that do not need a browser (log rendering)."""

from pathlib import Path

from dredge.config import Destination, Settings
from dredge.panel import model
from dredge.panel.app import (
    _BROOM_SVG,
    _EDIT_TAB_JS,
    _PAGE_CSS,
    _RESTORE_ROWS_JS,
    _lane_rows,
    _render_log,
)
from dredge.panel.render import _REFERRER_SLOT, _TEXT_SLOT, _URL_SLOT


def _lane(**overrides):
    values = {
        "slot": 1,
        "engine": "megatools",
        "url": "https://mega.nz/file/abc#key",
        "active": True,
        "done": 535340,
        "total": 2.7 * 1024**3,
        "speed": 501.2 * 1024,
        "target": "Adios.rar",
        "percent_text": "0.02%",
    }
    values.update(overrides)
    return model.Lane(**values)


def test_a_megatools_lane_shows_progress_and_speed():
    rows = _lane_rows(
        model.Snapshot(lanes=(_lane(),)), Settings(root=Path(".")), 1
    )

    assert rows[0]["progress"].startswith("0.02%")
    assert rows[0]["speed"] == "501 KB/s"


def test_a_lane_row_keeps_the_raw_queue_line_for_actions():
    rows = _lane_rows(
        model.Snapshot(
            queue=("https://example.com/v\tAuthor",),
            lanes=(_lane(url="https://example.com/v"),),
        ),
        Settings(root=Path(".")),
        1,
    )

    assert rows[0]["line"] == "https://example.com/v\tAuthor"


def test_a_lane_folder_shows_the_relative_download_directory():
    settings = Settings(
        root=Path("."),
        destinations={
            "default": Destination("default", Path("E:/Downloads"), "creator"),
        },
        default_dest="default",
    )
    lane = _lane(
        target="38.png",
        target_path=r"E:\Downloads\Hurry-Workshop\Yaoyorozu momo1\38.png",
    )

    rows = _lane_rows(model.Snapshot(lanes=(lane,)), settings, 1)

    assert rows[0]["folder"] == r"Hurry-Workshop\Yaoyorozu momo1"


def test_a_megatools_lane_stalled_at_zero_shows_zero():
    rows = _lane_rows(
        model.Snapshot(lanes=(_lane(done=0, speed=0, percent_text="0.00%"),)),
        Settings(root=Path(".")),
        1,
    )

    assert rows[0]["speed"] == "0 KB/s"


def test_the_referrer_cell_links_urls_and_leaves_other_text_plain():
    assert ':href="props.value"' in _REFERRER_SLOT
    assert 'target="_blank"' in _REFERRER_SLOT
    assert "props.value.includes('://')" in _REFERRER_SLOT
    assert "<span v-else>{{ props.value }}</span>" in _REFERRER_SLOT


def test_plain_cells_keep_the_full_value_in_a_title():
    assert ':title="props.value"' in _TEXT_SLOT
    assert "{{ props.value }}" in _TEXT_SLOT


def test_record_rows_clamp_to_one_line_with_a_scroll_pane():
    assert "white-space: nowrap" in _PAGE_CSS
    assert "text-overflow: ellipsis" in _PAGE_CSS
    assert ".tbl-queue .q-table__middle" in _PAGE_CSS
    assert "height: calc(100vh - 290px)" in _PAGE_CSS
    assert "overflow-y: auto" in _PAGE_CSS
    assert "tr:hover td:not(.cell-actions)" in _PAGE_CSS
    assert ".tbl-offline .q-table__middle { height: calc(100vh - 244px); }" in _PAGE_CSS
    assert "overflow-x: hidden !important" in _PAGE_CSS
    assert "vertical-align: top" not in _PAGE_CSS


def test_the_remove_duplicates_button_ships_its_own_broom_svg():
    assert "<svg" in _BROOM_SVG
    assert 'fill="currentColor"' in _BROOM_SVG
    assert "M16,11h-1V3" in _BROOM_SVG


def test_the_url_cell_adds_https_to_a_scheme_less_archive_url():
    """History stores pawchive.pw/...; a bare href would point at the panel."""
    assert (
        "props.value.includes('://') ? props.value : 'https://' + props.value"
        in _URL_SLOT
    )
    assert ':href="props.value"' not in _URL_SLOT


def test_failed_row_actions_restore_the_optimistically_hidden_row():
    assert "tr[data-dredge-hidden]" in _RESTORE_ROWS_JS
    assert "removeProperty('display')" in _RESTORE_ROWS_JS


def test_edit_prompt_turns_tab_into_a_tab_character():
    assert "e.key !== 'Tab'" in _EDIT_TAB_JS
    assert "e.preventDefault()" in _EDIT_TAB_JS
    assert "'\\t'" in _EDIT_TAB_JS
    assert "new Event('input', { bubbles: true })" in _EDIT_TAB_JS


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


def test_a_removed_queue_line_is_rendered_red():
    rendered = _render_log([
        "[12:00:00] Removed from queue: https://example.com/x (known failed).",
    ])

    assert rendered.startswith('<span style="color:red;font-weight:700">')
    assert "Removed from queue: https://example.com/x (known failed)." in rendered


def test_a_line_without_a_url_is_escaped_only():
    assert _render_log(["a & b"]) == "a &amp; b"


def test_a_wait_message_is_highlighted():
    rendered = _render_log(["[02:26:44] mega.nz: its links wait until 02:31."])

    assert rendered.startswith('<span class="text-amber-3 font-bold">')
    assert "mega.nz: its links wait until 02:31." in rendered


def test_a_single_file_path_becomes_an_open_link():
    rendered = _render_log(
        [r"OK|yt-dlp  https://example.com/1 -> E:\Downloads\creator\clip one.mp4"]
    )

    assert 'href="/open?path=E%3A%5CDownloads%5Ccreator%5Cclip%20one.mp4' in rendered
    assert "onclick=\"fetch(this.href);return false;\"" in rendered
    assert ">clip one.mp4</a>" in rendered
    assert "color:#fff" in rendered


def test_a_batch_links_its_folder():
    rendered = _render_log(
        [r"OK|gallery-dl  https://example.com/2 -> 40 files in E:\Downloads\creator"]
    )

    assert 'href="/open?path=E%3A%5CDownloads%5Ccreator' in rendered
    assert ">40 files</a>" in rendered


def test_a_bare_name_without_a_path_stays_text():
    rendered = _render_log(["OK|yt-dlp  https://example.com/3 -> clip.mp4"])

    assert "/open" not in rendered
    assert "clip.mp4</a>" not in rendered
    assert "clip.mp4" in rendered
