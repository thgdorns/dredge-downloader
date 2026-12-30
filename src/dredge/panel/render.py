"""Rendering helpers and static page assets for the web panel.

Kept free of NiceGUI widget construction so row formatting, log rendering and
the HTML/CSS assets can be tested without a browser or the UI extra.
"""

from __future__ import annotations

import html as html_lib
import re
import urllib.parse
from pathlib import Path

from ..config import Settings
from ..urls import Knowledge
from . import model

# A clickable URL cell. Vue renders one of these per row, so the href is the
# row's own field; nothing is built (or sent) per row from Python. The archive
# stores scheme-less URLs, and a bare one would resolve against this panel's own
# origin (127.0.0.1:8765), so add https:// when the row has no scheme. Record
# tab URLs already carry one and pass through untouched.
_URL_SLOT = """
<q-td :props="props" :title="props.value">
  <a v-if="props.value"
     :href="props.value.includes('://') ? props.value : 'https://' + props.value"
     target="_blank" rel="noopener noreferrer"
     style="text-decoration:none" class="text-blue-4">{{ props.value }}</a>
</q-td>
"""

# A scanned-link referrer is a full URL, shown as a convenience link to the
# post the link came from. Other text (e.g. a MEGA folder/file path staged
# from ``megatools dl --list``) stays plain text, not a relative link.
_REFERRER_SLOT = """
<q-td :props="props" :title="props.value">
  <a v-if="props.value && props.value.includes('://')"
     :href="props.value"
     target="_blank" rel="noopener noreferrer"
     style="text-decoration:none" class="text-blue-4">{{ props.value }}</a>
  <span v-else>{{ props.value }}</span>
</q-td>
"""

# Plain text cells ellipsize to one line; the title keeps the full value on hover.
_TEXT_SLOT = """
<q-td :props="props" :title="props.value">{{ props.value }}</q-td>
"""

# Inline broom instead of a Material Icons ligature, so it renders even when
# the icon font is missing or stale in one browser.
_BROOM_SVG = (
    '<svg viewBox="0 0 24 24" width="1em" height="1em" fill="currentColor" '
    'aria-hidden="true"><path d="M16,11h-1V3c0-1.1-0.9-2-2-2h-2C9.9,1,9,1.9,9,3v8H8'
    'c-2.76,0-5,2.24-5,5v7h18v-7C21,13.24,18.76,11,16,11z M19,21h-2v-3'
    'c0-0.55-0.45-1-1-1s-1,0.45-1,1v3h-2v-3c0-0.55-0.45-1-1-1s-1,0.45-1,1v3H9v-3'
    'c0-0.55-0.45-1-1-1s-1,0.45-1,1v3H5v-5c0-1.65,1.35-3,3-3h8c1.65,0,3,1.35,3,3V21z'
    '"/></svg>'
)

_PAGE_CSS = """
<style>
  .nicegui-content {
    max-width: 1500px; width: 100%; margin: 0 auto; padding: 6px 32px; gap: 6px;
  }
  .nicegui-header {
    max-width: 1500px; margin: 0 auto;
    padding-left: 32px !important; padding-right: 32px !important;
  }
  html, body { overflow-x: hidden; }
  .q-table__container { max-width: 100%; }
  /* Fixed layout so the percentages below are honoured and the table always
     fits the page; long URLs and file names wrap instead of scrolling. */
  .q-table { table-layout: fixed; width: 100%; }
  .q-table--dense .q-table tbody tr { height: 20px !important; }
  .q-table tbody td {
    height: 20px !important; padding: 0 6px; font-size: 11px;
    line-height: 1.1; white-space: nowrap; overflow: hidden;
    text-overflow: ellipsis; border-bottom: 0;
  }
  .q-table tbody td .q-btn {
    height: 18px !important; min-height: 18px !important;
    max-height: 18px !important; padding: 0 4px !important; font-size: 10px !important;
  }
  .q-table tbody td .q-btn .q-btn__content { line-height: 16px !important; }
  .q-table tbody td .q-btn .q-icon { font-size: 15px !important; }
  .q-table tbody tr:hover { background: rgba(255, 255, 255, 0.045); }
  /* The row actions appear only under the pointer (or keyboard focus); keeping
     them in the layout means no column jumps and no per-row JavaScript. */
  .q-table tbody td .row {
    opacity: 0; pointer-events: none; transition: opacity 0.1s linear;
  }
  .q-table tbody tr:hover td .row,
  .q-table tbody tr:focus-within td .row { opacity: 1; pointer-events: auto; }
  @media (hover: none) {
    .q-table tbody td .row { opacity: 1; pointer-events: auto; }
  }
  .q-table thead th {
    padding: 2px 8px; font-size: 11px;
    position: sticky; top: 0; z-index: 1; background: var(--q-dark, #1d1d1d);
  }
  .q-tab { min-height: 34px; }
  .clipboard-alert .q-icon { color: #ff5252 !important; }
  .q-btn.btn-delete,
  .q-btn.btn-delete .q-btn__content,
  .q-btn.btn-delete .q-icon { color: #ff5252 !important; }
  .q-btn.btn-done { margin-left: 14px !important; }
  .broom-icon { display: inline-flex; width: 17px; height: 17px; margin-right: 4px; }
  .broom-icon svg { width: 100%; height: 100%; display: block; }
  /* Quasar paints these at 10px inline; the four page jumps need to be hit. */
  .q-table__bottom button[aria-label="First page"],
  .q-table__bottom button[aria-label="Previous page"],
  .q-table__bottom button[aria-label="Next page"],
  .q-table__bottom button[aria-label="Last page"] {
    font-size: 26px !important;
    min-width: 34px; min-height: 34px; padding: 2px;
  }
  /* A lane gets two text lines: the URL, folder and file wrap instead of
     truncating after one 20 px row. The file column gave half its width to URL
     and folder (split evenly), then lost another 20% to folder; now folder
     gives a fifth of its width back to file. */
  .tbl-lanes .q-table tbody tr,
  .tbl-lanes .q-table tbody td { height: 40px !important; }
  .tbl-lanes .q-table tbody td {
    vertical-align: middle; overflow: hidden;
    white-space: normal; overflow-wrap: anywhere; text-overflow: clip;
  }
  /* Hovering a record row un-clamps it in place (CSS only, no per-row
     listeners). The row grows inside the scroll pane; the pager stays put. */
  .tbl-queue .q-table tbody tr:hover td:not(.cell-actions),
  .tbl-fail .q-table tbody tr:hover td:not(.cell-actions),
  .tbl-skip .q-table tbody tr:hover td:not(.cell-actions),
  .tbl-offline .q-table tbody tr:hover td:not(.cell-actions),
  .tbl-clipboard .q-table tbody tr:hover td:not(.cell-actions),
  .tbl-history .q-table tbody tr:hover td:not(.cell-actions),
  .tbl-search .q-table tbody tr:hover td:not(.cell-actions) {
    white-space: normal; overflow: visible; text-overflow: clip;
    overflow-wrap: anywhere;
  }
  .tbl-lanes th:nth-child(1) { width: 2%; }
  .tbl-lanes th:nth-child(2) { width: 37.5%; }
  .tbl-lanes th:nth-child(3) { width: 14.16%; }
  .tbl-lanes th:nth-child(4) { width: 5%; }
  .tbl-lanes th:nth-child(5) { width: 9%; }
  .tbl-lanes th:nth-child(6) { width: 8%; }
  .tbl-lanes th:nth-child(7) { width: 12.34%; }
  .tbl-lanes th:nth-child(8) { width: 12%; }
  .tbl-queue th:nth-child(1), .tbl-fail th:nth-child(1),
  .tbl-skip th:nth-child(1), .tbl-offline th:nth-child(1) { width: 56%; }
  .tbl-queue th:nth-child(2), .tbl-fail th:nth-child(2),
  .tbl-skip th:nth-child(2), .tbl-offline th:nth-child(2) { width: 14%; }
  .tbl-queue th:nth-child(3), .tbl-fail th:nth-child(3),
  .tbl-skip th:nth-child(3), .tbl-offline th:nth-child(3) { width: 30%; }
  /* The record tables scroll their rows inside a fixed-height pane, so the
     pager stays put on every page (short last pages and 100-row pages alike)
     and the page itself does not scroll. Lanes keeps its auto height: its
     rows are fixed 40px and the log below is its own scroll box. */
  .tbl-queue .q-table__middle,
  .tbl-fail .q-table__middle,
  .tbl-skip .q-table__middle,
  .tbl-offline .q-table__middle,
  .tbl-clipboard .q-table__middle,
  .tbl-history .q-table__middle,
  .tbl-search .q-table__middle {
    height: calc(100vh - 290px);
    min-height: 180px; max-width: 100%;
    overflow-y: auto; overflow-x: hidden !important;
  }
  /* Offline has no toolbar above its table; its pane takes that space too so
     the pager lines up with Queue instead of ending 46px higher. */
  .tbl-offline .q-table__middle { height: calc(100vh - 244px); }
  /* Clipboard only: keep the standard 20 px row, but make the queue/delete
     buttons fill it; the URL column pays for the wider actions column. */
  .tbl-clipboard .q-table tbody tr,
  .tbl-clipboard .q-table tbody td { height: 20px !important; }
  .tbl-clipboard .q-table tbody td { vertical-align: middle; }
  .tbl-clipboard .q-table tbody td .q-btn {
    height: 20px !important; min-height: 20px !important;
    max-height: 20px !important; padding: 0 8px !important;
    font-size: 11px !important;
  }
  .tbl-clipboard .q-table tbody td .q-btn .q-btn__content {
    line-height: 14px !important;
  }
  .tbl-clipboard .q-table tbody td .q-btn .q-icon { font-size: 16px !important; }
  .tbl-clipboard th:nth-child(1) { width: 38%; }
  .tbl-clipboard th:nth-child(2) { width: 16%; }
  .tbl-clipboard th:nth-child(3) { width: 26%; }
  .tbl-clipboard th:nth-child(4) { width: 20%; }
  .tbl-history th:nth-child(1) { width: 10%; }
  .tbl-history th:nth-child(2) { width: 34%; }
  .tbl-history th:nth-child(3) { width: 18%; }
  .tbl-history th:nth-child(4) { width: 29%; }
  .tbl-history th:nth-child(5) { width: 9%; }
  .tbl-search th:nth-child(1) { width: 22%; }
  .tbl-search th:nth-child(2) { width: 7%; }
  .tbl-search th:nth-child(3) { width: 71%; }
</style>
"""

_URL_COLUMN = {"name": "url", "label": "URL", "field": "url", "align": "left"}
_FOLDER_COLUMN = {"name": "folder", "label": "folder", "field": "folder", "align": "left"}
_REFERRER_COLUMN = {
    "name": "referrer", "label": "referrer", "field": "referrer", "align": "left",
}
_ACTIONS_COLUMN = {"name": "actions", "label": "", "field": "actions", "align": "right"}

_URL_TOKEN = re.compile(r"https?://[^\s<>\"']+")
# "-> 40 files in E:\Downloads\creator" from the engine's multi-file summary.
_MULTI = re.compile(r"^(\d+) files in (.+)$")
# The engine's own wait messages, highlighted in the log pane.
_HIGHLIGHT = ("wait until", "out of quota", "quota window over", "free to download again")

# A secret per panel process: browsers refuse http -> file:// navigation, so the
# file link asks the panel to open the path with the OS. The token stops another
# page on the machine from triggering /open with a crafted path.
_OPEN_TOKEN = {"value": ""}

# A failed row action restores the browser-side optimistic hide: Vue does not
# own the inline display style the click handler set, so a plain refresh would
# leave the row invisible until the page is reloaded.
_RESTORE_ROWS_JS = (
    "document.querySelectorAll('tr[data-dredge-hidden]').forEach((tr) => {"
    " tr.style.removeProperty('display');"
    " tr.removeAttribute('data-dredge-hidden');"
    " });"
)

# The edit prompt is one raw record line. Tab normally moves focus; insert a
# literal tab instead so URL<TAB>folder (and a clipboard referrer) can be
# typed. The native input event keeps Vue/QInput and the server value in sync.
_EDIT_TAB_JS = """(e) => {
  if (e.key !== 'Tab') return;
  e.preventDefault();
  const el = e.target;
  if (!el) return;
  const start = el.selectionStart ?? el.value.length;
  const end = el.selectionEnd ?? start;
  el.value = el.value.slice(0, start) + '\\t' + el.value.slice(end);
  el.selectionStart = el.selectionEnd = start + 1;
  el.dispatchEvent(new Event('input', { bubbles: true }));
}"""


def _linkify(text: str) -> str:
    """Escape a line and turn its URLs into anchors."""
    parts: list[str] = []
    last = 0
    for match in _URL_TOKEN.finditer(text):
        parts.append(html_lib.escape(text[last:match.start()]))
        url = match.group(0)
        parts.append(
            f'<a href="{html_lib.escape(url)}" target="_blank" '
            f'rel="noopener noreferrer" class="text-blue-4">{html_lib.escape(url)}</a>'
        )
        last = match.end()
    parts.append(html_lib.escape(text[last:]))
    return "".join(parts)


def _open_href(value: str) -> str | None:
    """A panel link that opens the path with the OS (browsers block file://)."""
    text = value.strip()
    if not text or not Path(text).is_absolute():
        return None
    href = "/open?path=" + urllib.parse.quote(text)
    if _OPEN_TOKEN["value"]:
        href += "&token=" + _OPEN_TOKEN["value"]
    return href


def _open_anchor(href: str, label: str) -> str:
    """A white link that asks the panel to open the file, keeping the log font."""
    return (
        f'<a href="{html_lib.escape(href)}" onclick="fetch(this.href);return false;" '
        f'style="color:#fff;text-decoration:underline">{html_lib.escape(label)}</a>'
    )


def _file_link(tail: str) -> str:
    """The engine's "-> ..." tail: open the file, or its folder for a batch.

    The path comes straight from the run log (a file for one, its folder for
    several). A plain ``file://`` link would be refused by the browser - "Not
    allowed to load local resource" - because the panel is served over http, so
    the click goes to ``/open`` and the server hands the path to the OS.
    """
    text = tail.strip()
    multi = _MULTI.match(text)
    if multi:
        href = _open_href(multi.group(2).strip())
        return _open_anchor(href, f"{multi.group(1)} files") if href else html_lib.escape(text)
    href = _open_href(text)
    if not href:
        return html_lib.escape(text)
    return _open_anchor(href, text.replace("\\", "/").rsplit("/", 1)[-1])


def _render_log(lines: tuple[str, ...] | list[str]) -> str:
    """Run-log lines as escaped HTML: URLs blue, files/folders white links.

    The engine's wait messages ("host: its links wait until HH:MM", "out of
    quota") are highlighted, because they answer "why is nothing downloading
    while Resume is on?".
    """
    rendered: list[str] = []
    for line in lines:
        if "Removed from queue:" in line:
            rendered.append(
                f'<span style="color:red;font-weight:700">'
                f"{html_lib.escape(line)}</span>"
            )
            continue
        if " -> " in line:
            head, tail = line.rsplit(" -> ", 1)
            rendered.append(f"{_linkify(head)} -> {_file_link(tail)}")
            continue
        body = _linkify(line)
        if any(marker in line for marker in _HIGHLIGHT):
            rendered.append(f'<span class="text-amber-3 font-bold">{body}</span>')
        else:
            rendered.append(body)
    return "<br>".join(rendered)


def _size(mb: float) -> str:
    if mb >= 1024:
        return f"{mb / 1024:.2f} GB"
    return f"{mb:.1f} MB"


def _speed(bytes_per_second: float) -> str:
    if bytes_per_second <= 0:
        return ""
    value = bytes_per_second / 1024 / 1024
    return f"{value:.2f} MB/s" if value >= 1 else f"{bytes_per_second / 1024:.0f} KB/s"


def _choose_directory(initial: str) -> str | None:
    """Open the OS folder picker for the panel's default download directory."""
    try:
        import tkinter as tk
        from tkinter import filedialog
    except ImportError:
        return None
    root = tk.Tk()
    root.withdraw()
    try:
        try:
            root.attributes("-topmost", True)
        except tk.TclError:
            pass
        start = initial if initial and Path(initial).is_dir() else str(Path.home())
        chosen = filedialog.askdirectory(
            parent=root, initialdir=start, title="Default download directory"
        )
    finally:
        root.destroy()
    return chosen or None


def _lane_rows(snap: model.Snapshot, settings: Settings, lane_count: int) -> list[dict]:
    """One row per configured lane; an idle lane is an empty row, not hidden."""
    by_slot = {lane.slot: lane for lane in snap.lanes}
    queue_lines: dict[str, str] = {}
    for line in snap.queue:
        url = line.partition("\t")[0].strip()
        queue_lines.setdefault(url, line)
    rows = []
    for slot in range(1, lane_count + 1):
        lane = by_slot.get(slot)
        if lane is None or not lane.active:
            rows.append({
                "slot": slot, "url": "", "folder": "", "engine": "", "progress": "",
                "speed": "", "target": "",
            })
            continue
        if lane.total:
            shown = lane.percent_text or f"{lane.percent:.0f}%"
            if lane.total >= 1024**3:
                progress = (
                    f"{shown}  {lane.done / 1024**3:.1f}"
                    f"/{lane.total / 1024**3:.1f} GB"
                )
            else:
                progress = (
                    f"{shown}  {lane.done / 1e6:.0f}"
                    f"/{lane.total / 1e6:.0f} MB"
                )
        elif lane.done:
            progress = _size(lane.done / 1e6)
        else:
            progress = ""
        speed = _speed(lane.speed)
        if not speed and lane.engine == "megatools":
            # megatools prints "0 bytes/s" while it finalizes; show the zero
            # rather than an empty cell, so the lane visibly has no throughput.
            speed = "0 KB/s"
        rows.append({
            "slot": lane.slot,
            "url": lane.url,
            "line": queue_lines.get(lane.url, lane.url),
            "folder": model.destination_relative(
                lane.target_path or lane.dest,
                settings,
                is_file=bool(lane.target_path),
            ),
            "engine": lane.engine,
            "progress": progress,
            "speed": speed,
            "target": lane.target,
        })
    return rows


def _url_rows(lines: tuple[str, ...], knowledge: Knowledge,
              settings: Settings) -> list[dict]:
    """Rows for a record list: the URL shown, the raw line kept for the actions."""
    rows = []
    for line in lines:
        url = line.partition("\t")[0].strip()
        rows.append({
            "url": url,
            "folder": model.folder_label(line, knowledge, settings),
            "line": line,
        })
    return rows


def _clipboard_rows(lines: tuple[str, ...], knowledge: Knowledge,
                    settings: Settings) -> list[dict]:
    """Clipboard rows: URL, folder and referrer (the third column)."""
    rows = []
    for line in lines:
        url, _folder, referrer = model.clipboard_fields(line)
        rows.append({
            "url": url,
            "folder": model.folder_label(line, knowledge, settings),
            "referrer": referrer,
            "line": line,
        })
    return rows
