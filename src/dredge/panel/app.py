"""A local web panel for a running Dredge (NiceGUI front-end).

The page is a thin renderer over :mod:`dredge.panel.model` and
:mod:`dredge.panel.actions`; every control writes the same file the console menu
does. It binds 127.0.0.1 only.

Layout: lanes first (each row is the URL a lane took), then the record lists as
tabs. Every URL is a link; every row carries the buttons its list allows.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import gc
import hmac
import html as html_lib
import inspect
import os
import re
import secrets
import subprocess
import sys
import time
import urllib.parse
from pathlib import Path

try:
    from fastapi import HTTPException
    from fastapi.responses import Response
    from nicegui import app as nicegui_app
    from nicegui import run as nicegui_run
    from nicegui import ui
except ImportError:  # pragma: no cover - only when the optional extra is absent
    ui = None  # type: ignore[assignment]
    nicegui_run = None  # type: ignore[assignment]
    nicegui_app = None  # type: ignore[assignment]
    HTTPException = None  # type: ignore[assignment,misc]
    Response = None  # type: ignore[assignment,misc]

from ..config import (
    WHEN_DONE_ACTIONS,
    WHEN_DONE_LABELS,
    Paths,
    Settings,
    read_mega_login,
    remove_custom_destination,
    save_custom_destination,
    save_destination_layout,
    save_destination_path,
    save_mega_login,
    save_setting,
)
from ..engines import Engines
from ..sites import load_rules, save_site_destination
from ..state import (
    archive_signature as file_signature,
)
from ..state import (
    clear_live_options,
    clipboard_probe_on,
    migrate_clipboard,
    read_clipboard_notice,
    read_live_options,
    records_check_on,
    scan_links_on,
    set_live_option,
)
from ..support import start_archive_warm
from ..urls import Knowledge
from . import actions, model

_REFRESH = 1.0
# The selected "records per page" is a preference for this panel session, not a
# saved setting: every table starts from the last value chosen anywhere.
_ROWS_PER_PAGE = {"value": 30}
# The hard stop: pause, give the running extractors five seconds, then kill.
_STOP_TIMEOUT = 5.0
# Clipboard rows clicked one after another join one batch; the check starts
# after this quiet window with no new queued row.
_QUEUE_DEBOUNCE_SECONDS = 20.0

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


def build(paths: Paths, port: int = 8765) -> None:
    """Define the page; ``ui.run`` is the caller's job (:func:`main`)."""

    settings = Settings.load(paths, dest_default=None, dest_flat=None)
    migrate_clipboard(paths)
    # A stop request the engine wrote while no panel was running is stale: this
    # is a new panel session and must not shut itself down when its watcher
    # starts.
    try:
        paths.panel_stop.unlink()
    except OSError:
        pass

    _OPEN_TOKEN["value"] = secrets.token_urlsafe(16)

    def watch_panel_stop() -> None:
        """Shut the panel down when the engine chose "close ..." (no client needed)."""
        if not paths.panel_stop.exists():
            return
        try:
            paths.panel_stop.unlink()
        except OSError:
            return
        nicegui_app.shutdown()

    nicegui_app.timer(1.0, watch_panel_stop)

    @nicegui_app.get("/open")
    def open_path(path: str, token: str = ""):
        """Open a log's path with the OS (browsers block file:// from http pages)."""
        if not hmac.compare_digest(token, _OPEN_TOKEN["value"]):
            raise HTTPException(status_code=403, detail="bad token")
        target = Path(path)
        if not target.is_absolute() or not target.exists():
            raise HTTPException(status_code=404, detail="not there")
        if sys.platform == "win32":
            os.startfile(str(target))
        else:
            subprocess.Popen(["xdg-open", str(target)])
        return Response(status_code=204)
    knowledge = Knowledge.load(paths.config)
    knowledge_sig = [
        (file_signature(paths.sites), file_signature(paths.mirrors))
    ]
    engines = Engines.discover(settings)
    start_archive_warm(paths)

    @ui.page("/")
    def index() -> None:
        ui.dark_mode(True)
        ui.add_head_html(_PAGE_CSS)
        shown: dict[str, object] = {"tail": ()}
        notice_seen = read_clipboard_notice(paths)
        refresh_scheduled = {"value": False}
        # Clipboard duplicate checks can load the whole downloads.tsv. One
        # background worker drains this queue, so rapid clicks are checked one
        # link at a time and every UI event handler returns immediately.
        queue_jobs: asyncio.Queue[tuple[str, object]] = asyncio.Queue()
        queue_results: list[tuple[str, object]] = []
        client_closed = {"value": False}
        pending_queue_lines: list[str] = []
        pending_queue_timer: dict[str, object] = {"handle": None}
        checking_toast: dict[str, object] = {"element": None}

        def show_checking_toast() -> None:
            if checking_toast["element"] is None:
                checking_toast["element"] = ui.notification(
                    "checking records...", spinner=True, timeout=None
                )

        def dismiss_checking_toast() -> None:
            toast = checking_toast["element"]
            checking_toast["element"] = None
            if toast is not None:
                with contextlib.suppress(Exception):
                    toast.dismiss()  # type: ignore[union-attr]

        def clear_pending_queue() -> None:
            handle = pending_queue_timer.get("handle")
            if handle is not None:
                handle.cancel()  # type: ignore[union-attr]
                pending_queue_timer["handle"] = None
            pending_queue_lines.clear()
            dismiss_checking_toast()

        def flush_pending_queue() -> None:
            handle = pending_queue_timer.get("handle")
            if handle is not None:
                handle.cancel()  # type: ignore[union-attr]
                pending_queue_timer["handle"] = None
            if not pending_queue_lines:
                dismiss_checking_toast()
                return
            lines = pending_queue_lines[:]
            pending_queue_lines.clear()
            if len(lines) == 1:
                queue_jobs.put_nowait(("pending_line", lines[0]))
            else:
                queue_jobs.put_nowait(("lines", lines))

        def schedule_pending_queue(line: str) -> None:
            if line not in pending_queue_lines:
                pending_queue_lines.append(line)
            handle = pending_queue_timer.get("handle")
            if handle is not None:
                handle.cancel()  # type: ignore[union-attr]
            show_checking_toast()
            pending_queue_timer["handle"] = asyncio.get_running_loop().call_later(
                _QUEUE_DEBOUNCE_SECONDS, flush_pending_queue
            )

        async def clipboard_queue_worker() -> None:
            while True:
                if client_closed["value"] and queue_jobs.empty():
                    return
                try:
                    kind, line = await asyncio.wait_for(
                        queue_jobs.get(), timeout=0.5
                    )
                except TimeoutError:
                    continue
                try:
                    if kind in ("line", "pending_line"):
                        result = await nicegui_run.io_bound(
                            actions.queue_clipboard, paths, line
                        )
                    elif kind == "lines":
                        result = await nicegui_run.io_bound(
                            actions.queue_clipboard_batch, paths, line
                        )
                    elif kind == "delete_all":
                        result = await nicegui_run.io_bound(
                            actions.delete_all_clipboard, paths
                        )
                    else:
                        result = await nicegui_run.io_bound(
                            actions.queue_all_clipboard, paths
                        )
                except Exception as exc:  # noqa: BLE001 - report, keep worker alive
                    result = exc
                if not client_closed["value"]:
                    queue_results.append((kind, result))
                queue_jobs.task_done()

        async def edit_records(action):
            """Run a queue edit without making the user pause Dredge.

            The pass notices ``state/paused`` within one loop tick, writes the
            queue once and then leaves the record files alone for the rest of
            the pass. Wait for planning to finish first: a pass still planning
            rewrites queue.txt from its snapshot when it reaches the loop and
            would overwrite an edit made during those seconds. Then wait for
            the pause freeze, apply the edit, and resume only when this helper
            was the one that paused. Record-file edits (fail, skip, offline)
            do not come here: they use the writer lock and are safe live.
            """
            if not model.running(paths):
                result = action()
                if inspect.isawaitable(result):
                    result = await result
                return result
            paused_here = not paths.paused.exists()
            if paused_here:
                actions.set_paused(paths, True)
            try:
                deadline = time.monotonic() + 60.0
                while paths.planning.exists() and model.running(paths):
                    if time.monotonic() >= deadline:
                        raise actions.PanelError(
                            "Dredge is still planning the queue; try the edit again in a moment"
                        )
                    await asyncio.sleep(0.25)
                await asyncio.sleep(1.5)
                result = action()
                if inspect.isawaitable(result):
                    result = await result
                return result
            finally:
                if paused_here:
                    actions.set_paused(paths, False)

        async def handle_row(tab: str, args, key: str) -> None:
            row = args[0] if isinstance(args, (list, tuple)) else args
            url = (row or {}).get("url") or ""
            line = (row or {}).get("line") or url
            if key == "edit":
                begin_edit(tab, row or {})
                return
            if not url:
                if tab != "lanes":
                    ui.run_javascript(_RESTORE_ROWS_JS)
                ui.notify("this row has no URL", type="warning")
                return
            if tab == "lanes" and key == "delete":
                slot = (row or {}).get("slot")
                actions.delete_queued_url(paths, url, line)
                asked = actions.cancel_lane(paths, slot, url)
                if asked:
                    ui.notify(
                        "stopping lane and excluding the URL",
                        type="positive",
                    )
                    refresh()
                else:
                    ui.notify(
                        "could not stop this lane: no active slot",
                        type="negative",
                    )
                return
            if tab == "clipboard" and key == "queue":
                if records_check_on(paths):
                    schedule_pending_queue(line)
                else:
                    queue_jobs.put_nowait(("line", line))
                return
            drop_row = False
            try:
                if key == "delete":
                    if tab == "clipboard":
                        if line in pending_queue_lines:
                            pending_queue_lines.remove(line)
                            if not pending_queue_lines:
                                clear_pending_queue()
                        removed = actions.delete_clipboard(paths, line)
                    else:
                        source = {
                            "lanes": paths.queue, "queue": paths.queue,
                            "fail": paths.fail, "skip": paths.skip,
                            "offline": paths.offline,
                        }.get(tab)
                        if source == paths.queue:
                            removed = bool(source) and await edit_records(
                                lambda: actions.delete_line(paths, source, line)
                            )
                        else:
                            removed = bool(source) and actions.delete_line(
                                paths, source, line
                            )
                    drop_row = bool(removed)
                    done, kind = ("removed", "positive") if removed else (
                        "not in that list any more", "warning"
                    )
                elif key == "skip":
                    if tab in ("queue", "lanes"):
                        moved = await edit_records(
                            lambda: actions.skip_one(paths, line)
                        )
                    else:
                        moved = actions.skip_one(paths, line)
                    drop_row = bool(moved)
                    done, kind = ("saved for later", "positive") if moved else ("not found", "warning")
                elif key == "done":
                    if tab == "queue":
                        moved = await edit_records(
                            lambda: actions.mark_done(paths, paths.queue, line)
                        )
                    else:
                        source = {
                            "fail": paths.fail, "skip": paths.skip,
                            "offline": paths.offline,
                        }.get(tab)
                        moved = bool(source) and actions.mark_done(paths, source, line)
                    drop_row = bool(moved)
                    done, kind = ("marked as done", "positive") if moved else ("not found", "warning")
                elif key == "redownload":
                    queued = actions.redownload(
                        paths, url, str((row or {}).get("folder") or "")
                    )
                    drop_row = False
                    done, kind = (
                        ("queued for redownload", "positive") if queued
                        else ("not queued", "warning")
                    )
                else:  # retry
                    source = {
                        "fail": paths.fail, "skip": paths.skip, "offline": paths.offline,
                    }.get(tab)
                    moved = bool(source) and actions.retry_line(paths, source, line)
                    drop_row = bool(moved)
                    done, kind = ("back in the queue", "positive") if moved else (
                        "not found", "warning"
                    )
            except actions.PanelError as exc:
                if tab != "lanes":
                    ui.run_javascript(_RESTORE_ROWS_JS)
                ui.notify(str(exc), type="negative")
                return
            if tab == "lanes" and key in ("delete", "skip") and url:
                actions.cancel_lane(paths, (row or {}).get("slot"), url)
            # Lanes are live rows: delete/skip also asks the pass to cancel the
            # active lane (state/cancel-lane-<slot>), so leave the row until the
            # lane actually ends. Every list tab removes its row locally.
            if tab != "lanes":
                if drop_row:
                    view = tab_tables.get(tab)
                    if view is not None:
                        remove_table_line(view, line)
                else:
                    ui.run_javascript(_RESTORE_ROWS_JS)
            ui.notify(done, type=kind)
            if tab == "lanes":
                refresh()
            else:
                refresh_soon()

        def clipboard_sort() -> None:
            """Sort clipboard.txt alphabetically (writer lock keeps new adds)."""
            count = actions.sort_clipboard(paths)
            if not count:
                ui.notify("the clipboard is empty", type="warning")
            else:
                ui.notify(f"{count} link(s) sorted in clipboard.txt", type="positive")
            clear_table(clipboard_table)
            refresh_soon()

        async def clipboard_all(key: str) -> None:
            """Queue or drop every staged line (the Clipboard tab's all buttons)."""
            if key == "queue":
                clear_pending_queue()
                queue_jobs.put_nowait(("all", ""))
                return
            # A row clicked for queueing is hidden in the webview while its
            # duplicate check runs, but it is still in clipboard.txt until the
            # check finishes. Flush those queued rows to the same FIFO worker
            # first, then let delete-all run after them under the check lock;
            # clearing the file directly here deleted the in-flight rows too.
            flush_pending_queue()
            show_checking_toast()
            queue_jobs.put_nowait(("delete_all", ""))

        async def queue_remove_duplicates() -> None:
            """Remove duplicate/already-downloaded lines from queue.txt (background)."""
            note = ui.notification("checking queue for duplicates...", spinner=True)
            try:
                removed = await edit_records(
                    lambda: nicegui_run.io_bound(
                        actions.remove_duplicates, paths
                    )
                )
            except actions.PanelError as exc:
                note.dismiss()
                ui.notify(str(exc), type="negative")
                return
            note.dismiss()
            if removed:
                ui.notify(
                    f"{removed} duplicate(s) removed from queue.txt", type="positive"
                )
            else:
                ui.notify("no duplicates in queue.txt", type="info")
            refresh()

        edit_state: dict[str, object] = {
            "tab": "", "file": "", "line": "", "busy": False,
        }
        edit_files = {
            "clipboard": ("clipboard.txt", paths.clipboard),
            "queue": ("queue.txt", paths.queue),
            "skip": ("later.txt", paths.skip),
            "fail": ("fail.txt", paths.fail),
        }

        def begin_edit(tab: str, row: dict) -> None:
            line = str(row.get("line") or "")
            if not line:
                ui.notify("this row has no line to edit", type="warning")
                return
            label, source = edit_files.get(tab, (tab, None))
            if source is None:
                ui.notify("this list cannot be edited", type="warning")
                return
            edit_state["tab"] = tab
            edit_state["file"] = label
            edit_state["line"] = line
            edit_title.set_text(f"edit {label}")
            edit_input.value = line
            edit_input.update()
            edit_dialog.open()

        async def save_edit() -> None:
            if edit_state.get("busy"):
                return
            tab = str(edit_state.get("tab") or "")
            old_line = str(edit_state.get("line") or "")
            new_line = edit_input.value or ""
            entry = edit_files.get(tab)
            if not entry or not old_line:
                edit_dialog.close()
                return
            label, source = entry
            edit_state["busy"] = True
            try:
                if source == paths.queue:
                    changed = await edit_records(
                        lambda: actions.edit_line(paths, source, old_line, new_line)
                    )
                else:
                    changed = actions.edit_line(paths, source, old_line, new_line)
            except actions.PanelError as exc:
                ui.notify(str(exc), type="negative")
                return
            finally:
                edit_state["busy"] = False
            edit_dialog.close()
            edit_state["line"] = ""
            if changed:
                ui.notify(f"updated {label}", type="positive")
            else:
                ui.notify(f"that line is no longer in {label}", type="warning")
            refresh_soon()

        tables: list[ui.table] = []
        tab_tables: dict[str, ui.table] = {}
        # The full rows stay here; only one page is serialized to the browser.
        # Sending queue/skip in full made the webview parse thousands of rows on
        # every one-second refresh.
        table_data: dict[ui.table, list[dict]] = {}

        def show_page(view: ui.table, page: int, rows_per_page: int) -> None:
            """Serialize only the visible page; total stays in ``rowsNumber``."""
            data = table_data.get(view, [])
            previous = view.pagination or {}
            total = len(data)
            size = max(1, int(rows_per_page or _ROWS_PER_PAGE["value"]))
            pages = max(1, (total + size - 1) // size)
            page = max(1, min(int(page or 1), pages))
            start = (page - 1) * size
            chunk = data[start:start + size]
            wanted = {
                **previous,
                "page": page,
                "rowsPerPage": size,
                "rowsNumber": total,
            }
            changed = False
            if view.rows != chunk:
                view.rows = chunk
                changed = True
            if view.pagination != wanted:
                view.pagination = wanted
                changed = True
            if changed:
                view.update()
                if previous.get("page") not in (None, page) or (
                    previous.get("rowsPerPage") not in (None, size)
                ):
                    ui.run_javascript(
                        "setTimeout(() => {"
                        f" const el = document.querySelector('#{view.html_id} .q-table__middle');"
                        " if (el) el.scrollTop = 0;"
                        " }, 0);"
                    )

        def remove_table_line(view: ui.table, line: str) -> None:
            """Drop a row locally so the click feels instant; refresh confirms."""
            data = table_data.get(view, [])
            kept = [row for row in data if row.get("line") != line]
            if len(kept) == len(data):
                return
            table_data[view] = kept
            current = view.pagination or {}
            show_page(
                view,
                current.get("page") or 1,
                current.get("rowsPerPage") or _ROWS_PER_PAGE["value"],
            )

        def clear_table(view: ui.table) -> None:
            table_data[view] = []
            current = view.pagination or {}
            show_page(
                view,
                current.get("page") or 1,
                current.get("rowsPerPage") or _ROWS_PER_PAGE["value"],
            )

        def request_page(view: ui.table, event) -> None:
            """Quasar's ``@request`` for server-side pagination."""
            payload = event.args if isinstance(event.args, dict) else {}
            page_info = payload.get("pagination") or payload
            page = page_info.get("page") or 1
            size = page_info.get("rowsPerPage") or _ROWS_PER_PAGE["value"]
            if isinstance(size, int) and size > 0 and size != _ROWS_PER_PAGE["value"]:
                _ROWS_PER_PAGE["value"] = size
                for other in tables:
                    if other is not view:
                        show_page(other, 1, size)
            show_page(view, page, size)

        def pagination_changed(event) -> None:
            """Keep one records-per-page value for the session; jump to the top.

            NiceGUI 4.x forwards Quasar's ``update:pagination`` here. A real size
            change has ``rowsPerPage`` different from ``previous_value``; a mount
            repeats the table's initial value (possibly stale), so it adopts the
            session value instead of overwriting it. The chosen size is written
            to every other table now and to every table built later. The table
            only holds the current page, hence ``show_page`` rather than a raw
            pagination assignment.
            """
            value = event.value or {}
            previous = event.previous_value or {}
            rows = value.get("rowsPerPage")
            previous_rows = previous.get("rowsPerPage")
            page = value.get("page") or 1
            prev_page = previous.get("page") or 1
            if isinstance(rows, int) and rows != previous_rows:
                _ROWS_PER_PAGE["value"] = rows
                for other in tables:
                    show_page(other, 1 if other is not event.sender else page, rows)
            elif isinstance(rows, int) and rows != _ROWS_PER_PAGE["value"]:
                # Mounted from a stale prop (its tab was not shown yet): catch up.
                show_page(event.sender, 1, _ROWS_PER_PAGE["value"])
            else:
                show_page(event.sender, page, rows or _ROWS_PER_PAGE["value"])
            if previous and (page != prev_page or rows != previous_rows):
                ui.run_javascript(
                    "window.scrollTo({top: 0, behavior: 'smooth'})"
                )

        def fail_all(key: str) -> None:
            """Retry, skip or delete every line in fail.txt."""
            try:
                if key == "retry":
                    moved = actions.retry_failed(paths)
                    done = f"{moved} link(s) moved to queue.txt"
                elif key == "skip":
                    moved = actions.skip_all_failed(paths)
                    done = f"{moved} link(s) moved to later.txt"
                else:
                    moved = actions.delete_all_failed(paths)
                    done = f"{moved} link(s) removed from fail.txt"
            except actions.PanelError as exc:
                ui.notify(str(exc), type="negative")
                return
            if not moved:
                ui.notify("fail.txt is empty", type="warning")
            else:
                ui.notify(done, type="positive")
            clear_table(fail_table)
            refresh_soon()

        def skipped_all(key: str) -> None:
            """Retry or delete every line in later.txt."""
            try:
                if key == "retry":
                    moved = actions.retry_skipped(paths)
                    done = f"{moved} link(s) moved to queue.txt"
                else:
                    moved = actions.delete_all_skipped(paths)
                    done = f"{moved} link(s) removed from later.txt"
            except actions.PanelError as exc:
                ui.notify(str(exc), type="negative")
                return
            if not moved:
                ui.notify("later.txt is empty", type="warning")
            else:
                ui.notify(done, type="positive")
            clear_table(skip_table)
            refresh_soon()

        def table(columns: list[dict], *, key: str, tab: str,
                  buttons: list[tuple[str, str, str]], per_page: int | None = None,
                  pager: bool = True) -> ui.table:
            size = _ROWS_PER_PAGE["value"] if per_page is None else per_page
            view = ui.table(
                columns=columns, rows=[], row_key=key,
                pagination={"rowsPerPage": size},
                on_pagination_change=pagination_changed if pager else None,
            ).props(
                'dense flat :rows-per-page-options="[10,20,30,50,100]"'
            ).classes(f"w-full tbl-{tab}")
            table_data[view] = []
            tab_tables[tab] = view
            if pager:
                tables.append(view)
                view.on("request", lambda event, v=view: request_page(v, event))
            if any(column["name"] == "url" for column in columns):
                view.add_slot("body-cell-url", _URL_SLOT)
            if any(column["name"] == "referrer" for column in columns):
                view.add_slot("body-cell-referrer", _REFERRER_SLOT)
            for column in columns:
                if column["name"] not in ("url", "referrer", "actions"):
                    view.add_slot(f"body-cell-{column['name']}", _TEXT_SLOT)
            if buttons:
                with (
                    view.add_slot("body-cell-actions"),
                    view.cell("actions").classes("cell-actions"),
                    ui.row().classes("gap-0 flex-nowrap"),
                ):
                    for action_key, label, icon in buttons:
                        # Clipboard edits get a browser-side optimistic hide:
                        # the server round-trip can take a tick, and the row
                        # should leave the list at once. A failed action is
                        # restored by the deferred refresh.
                        js = "() => emit(props.row)"
                        if tab != "lanes" and action_key not in ("edit", "redownload"):
                            # Every list-tab action removes or moves this row.
                            # Paint that at once; the deferred refresh confirms
                            # (or restores it if the action changed nothing).
                            # Editing leaves the row visible behind the dialog.
                            js = (
                                "(e) => { emit(props.row);"
                                " const tr = e?.target?.closest('tr');"
                                " if (tr) { tr.setAttribute('data-dredge-hidden', '1');"
                                " tr.style.display = 'none'; } }"
                            )
                        button = ui.button(label, icon=icon).props(
                            "dense flat size=sm no-caps"
                        )
                        if action_key == "delete":
                            button.classes("btn-delete")
                        elif action_key == "done":
                            button.classes("btn-done")
                        button.on(
                            "click",
                            js_handler=js,
                            handler=lambda event, k=action_key: handle_row(tab, event.args, k),
                        )
            return view

        with ui.dialog() as edit_dialog, ui.card().classes(
            "w-[900px] max-w-[95vw] bg-grey-9 gap-2"
        ):
            edit_title = ui.label("edit line").classes("text-sm font-bold")
            edit_input = ui.textarea(
                placeholder="URL<TAB>folder",
            ).props("outlined autogrow").classes("w-full").style(
                "font-family: monospace; font-size: 12px"
            )
            edit_input.on("keydown", js_handler=_EDIT_TAB_JS)
            ui.label(
                "One line. Tab inserts a tab character: URL<TAB>folder "
                "(clipboard lines may keep a third referrer column)."
            ).classes("text-xs opacity-60")
            with ui.row().classes("w-full justify-end gap-2"):
                ui.button("cancel", on_click=edit_dialog.close).props(
                    "flat no-caps"
                )
                ui.button("save", icon="save", on_click=save_edit).props(
                    "unelevated no-caps"
                )

        with ui.header().classes("items-center gap-3 px-3 py-1"):
            ui.label("Dredge").classes("text-base font-bold")
            status_label = ui.label("").classes("text-xs")
            paused_badge = ui.label("PAUSED").classes("text-xs font-bold text-amber-300")
            planning_badge = ui.label("PLANNING...").classes(
                "text-xs font-bold text-light-blue-3"
            )
            run_button = ui.button(
                "Stop", icon="stop", on_click=lambda: run_click()
            ).props("color=negative no-caps")
            pause_button = ui.button("Pause", icon="pause", on_click=lambda: pause_or_resume())
            ui.space()
            counts_label = ui.label("").classes("text-xs opacity-70")
            ui.button(
                icon="close",
                on_click=lambda: shutdown_dialog.open(),
            ).props(
                "color=negative round unelevated size=lg"
            ).classes("text-2xl").tooltip("shut down or restart the web interface")

        with ui.row().classes(
            "w-full items-center gap-2 rounded bg-red-100 px-3 py-1 text-red-900"
        ) as stopped_row:
            ui.icon("warning", size="sm")
            stopped_label = ui.label("").classes("text-xs")
        archive_label = ui.label("").classes("text-[11px] opacity-60")

        with ui.tabs().classes("w-full") as tabs:
            clipboard_tab = ui.tab("Clipboard").classes("clipboard-alert")
            lanes_tab = ui.tab("Lanes")
            queue_tab = ui.tab("Queue")
            fail_tab = ui.tab("Failed")
            skip_tab = ui.tab("Saved for later")
            offline_tab = ui.tab("Offline")
            history_tab = ui.tab("History")
            search_tab = ui.tab("Search")
            options_tab = ui.tab("Options")

        with ui.tab_panels(tabs, value=clipboard_tab).classes("w-full"):
            with ui.tab_panel(clipboard_tab).classes("p-0"):
                with ui.row().classes("w-full justify-end items-center gap-2 px-2 py-1"):
                    records_clipboard_switch = ui.switch(
                        "records check",
                        value=records_check_on(paths),
                        on_change=lambda event: saved_bool_changed(
                            "records_check", event.value, restart=False
                        ),
                    ).props("dense").classes("text-xs").tooltip(
                        "Check clipboard links for duplicates in queue.txt, "
                        "fail/offline/later and downloads.tsv when queueing them; "
                        "persists across restarts."
                    )
                    strict_clipboard_switch = ui.switch(
                        "strict mode", value=bool(settings.strict_generic),
                        on_change=lambda event: saved_bool_changed(
                            "strict_generic", event.value, restart=False
                        ),
                    ).props("dense").classes("text-xs").tooltip(
                        "Filter unsupported hosts when queueing clipboard links; "
                        "the generic yt-dlp tier only runs on generic-sites.txt hosts."
                    )
                    probe_clipboard_switch = ui.switch(
                        "Probe mode",
                        value=clipboard_probe_on(paths),
                        on_change=lambda event: saved_bool_changed(
                            "clipboard_probe", event.value, restart=False
                        ),
                    ).props("dense").classes("text-xs mr-auto").tooltip(
                        "While on, queueing a container URL (MEGA folder, "
                        "gallery-dl/yt-dlp page) expands it into its constituent "
                        "rows in clipboard.txt instead of queueing it. yt-dlp "
                        "playlist/profile pages list their video page links with "
                        "the video title as referrer. Existing lines are expanded "
                        "when queued. Applies immediately."
                    )
                    ui.button(
                        "sort", icon="sort_by_alpha",
                        on_click=lambda: clipboard_sort(),
                    ).props("dense flat size=sm no-caps").tooltip(
                        "Sort clipboard.txt alphabetically."
                    )
                    ui.button(
                        "queue all", icon="playlist_add",
                        on_click=lambda: clipboard_all("queue"),
                    ).props("dense flat size=sm no-caps")
                    ui.button(
                        "delete all", icon="delete_sweep",
                        on_click=lambda: clipboard_all("delete"),
                    ).props("dense flat size=sm no-caps").classes("btn-delete")
                clipboard_table = table(
                    [_URL_COLUMN, _FOLDER_COLUMN, _REFERRER_COLUMN, _ACTIONS_COLUMN],
                    key="line", tab="clipboard",
                    buttons=[("edit", "edit", "edit"),
                             ("queue", "queue", "playlist_add"),
                             ("delete", "delete", "delete")],
                )
            with ui.tab_panel(lanes_tab).classes("p-0"):
                lanes_table = table(
                    [
                        {"name": "slot", "label": "#", "field": "slot", "align": "left"},
                        _URL_COLUMN,
                        _FOLDER_COLUMN,
                        {"name": "engine", "label": "engine", "field": "engine", "align": "left"},
                        {"name": "progress", "label": "progress", "field": "progress",
                         "align": "left"},
                        {"name": "speed", "label": "speed", "field": "speed", "align": "left"},
                        {"name": "target", "label": "file", "field": "target", "align": "left"},
                        _ACTIONS_COLUMN,
                    ],
                    key="slot", tab="lanes",
                    buttons=[("delete", "delete", "delete"), ("skip", "later", "block")],
                )
                lanes_hint = ui.label("nothing downloading right now").classes(
                    "text-xs opacity-60 p-2"
                )
                ui.label("Last run").classes("text-xs font-bold mt-2")
                run_label = ui.label("").classes("text-[11px] opacity-70")
                log_box = ui.html("", sanitize=False).classes(
                    "w-full h-40 overflow-auto font-mono text-[11px] bg-black/20 p-2 rounded"
                )

            with ui.tab_panel(queue_tab).classes("p-0"):
                with (
                    ui.row().classes("w-full justify-end items-center gap-2 px-2 py-1"),
                    ui.button(
                        on_click=lambda: queue_remove_duplicates(),
                    ).props("dense flat size=sm no-caps").tooltip(
                        "Remove duplicate queue lines and links already in "
                        "later.txt, offline.txt, fail.txt or downloads.tsv."
                    ),
                ):
                    ui.html(_BROOM_SVG, sanitize=False).classes("broom-icon")
                    ui.label("remove duplicates")
                queue_table = table(
                    [_URL_COLUMN, _FOLDER_COLUMN, _ACTIONS_COLUMN], key="line", tab="queue",
                    buttons=[("edit", "edit", "edit"), ("skip", "later", "block"),
                             ("done", "mark as done", "thumb_up"),
                             ("delete", "delete", "delete")],
                )
            with ui.tab_panel(fail_tab).classes("p-0"):
                with ui.row().classes("w-full items-center gap-2 px-2 py-1"):
                    ui.button("check mega offline", on_click=lambda: mega_check()).props(
                        "dense flat size=sm"
                    )
                    mega_label = ui.label("").classes("text-xs opacity-70")
                    ui.space()
                    ui.button(
                        "retry all", icon="refresh",
                        on_click=lambda: fail_all("retry"),
                    ).props("dense flat size=sm no-caps")
                    ui.button(
                        "later all", icon="block",
                        on_click=lambda: fail_all("skip"),
                    ).props("dense flat size=sm no-caps")
                    ui.button(
                        "delete all", icon="delete_sweep",
                        on_click=lambda: fail_all("delete"),
                    ).props("dense flat size=sm no-caps").classes("btn-delete")
                fail_table = table(
                    [_URL_COLUMN, _FOLDER_COLUMN, _ACTIONS_COLUMN], key="line", tab="fail",
                    buttons=[("edit", "edit", "edit"), ("retry", "retry", "refresh"),
                             ("skip", "later", "block"),
                             ("done", "mark as done", "thumb_up"),
                             ("delete", "delete", "delete")],
                )
            with ui.tab_panel(skip_tab).classes("p-0"):
                with ui.row().classes("w-full justify-end items-center gap-2 px-2 py-1"):
                    ui.button(
                        "retry all", icon="refresh",
                        on_click=lambda: skipped_all("retry"),
                    ).props("dense flat size=sm no-caps")
                    ui.button(
                        "delete all", icon="delete_sweep",
                        on_click=lambda: skipped_all("delete"),
                    ).props("dense flat size=sm no-caps").classes("btn-delete")
                skip_table = table(
                    [_URL_COLUMN, _FOLDER_COLUMN, _ACTIONS_COLUMN], key="line", tab="skip",
                    buttons=[("edit", "edit", "edit"), ("retry", "retry", "refresh"),
                             ("done", "mark as done", "thumb_up"),
                             ("delete", "delete", "delete")],
                )
            with ui.tab_panel(offline_tab).classes("p-0"):
                offline_table = table(
                    [_URL_COLUMN, _FOLDER_COLUMN, _ACTIONS_COLUMN], key="line", tab="offline",
                    buttons=[("retry", "retry", "refresh"),
                             ("done", "mark as done", "thumb_up"),
                             ("delete", "delete", "delete")],
                )
            with ui.tab_panel(history_tab).classes("p-0"):
                with ui.row().classes("w-full items-center gap-2 p-2"):
                    history_search = ui.input(
                        placeholder="filter URL, file, folder or date",
                        on_change=lambda _: history_search_changed(),
                    ).props("dense outlined clearable").classes("w-96")
                    history_status = ui.label("loading archive...").classes("text-xs opacity-70")
                    history_prev = ui.button("prev", on_click=lambda: history_page(-1)).props(
                        "dense flat size=sm"
                    )
                    history_next = ui.button("next", on_click=lambda: history_page(1)).props(
                        "dense flat size=sm"
                    )
                history_table = table(
                    [
                        {"name": "time", "label": "date", "field": "time", "align": "left"},
                        _URL_COLUMN,
                        _FOLDER_COLUMN,
                        {"name": "names", "label": "files", "field": "names", "align": "left"},
                        _ACTIONS_COLUMN,
                    ],
                    key="url", tab="history",
                    buttons=[("redownload", "redownload", "file_download")],
                    per_page=0, pager=False,
                )
            with ui.tab_panel(search_tab).classes("p-0"):
                with ui.row().classes("w-full items-center gap-2 p-2"):
                    search_input = ui.input(
                        placeholder="search all records and logs",
                    ).props("dense outlined clearable").classes("w-96")
                    search_input.on(
                        "keydown.enter", lambda _event: search_now()
                    )
                    search_button = ui.button(
                        "search", icon="search",
                        on_click=lambda: search_now(),
                    ).props("dense flat size=sm no-caps")
                    search_status = ui.label(
                        "searches downloads.tsv, fail.txt, later.txt, offline.txt, "
                        "queue.txt and every log"
                    ).classes("text-xs opacity-70")
                    search_prev = ui.button(
                        "prev", on_click=lambda: search_page(-1)
                    ).props("dense flat size=sm")
                    search_next = ui.button(
                        "next", on_click=lambda: search_page(1)
                    ).props("dense flat size=sm")
                    search_prev.enabled = False
                    search_next.enabled = False
                search_table = table(
                    [
                        {"name": "source", "label": "file", "field": "source",
                         "align": "left"},
                        {"name": "line", "label": "line", "field": "line",
                         "align": "right"},
                        {"name": "text", "label": "matching line", "field": "text",
                         "align": "left"},
                    ],
                    key="id", tab="search", buttons=[], per_page=0, pager=False,
                )
            with ui.tab_panel(options_tab).classes("p-0"):
                live = read_live_options(paths)
                saved = Settings.load(paths, dest_default=None, dest_flat=None)
                mega_login_saved, mega_password_saved = read_mega_login(paths.mega_ini)
                syncing = {"value": False}
                text_dirty: dict[str, bool] = {}
                custom_dest_state: dict[str, object] = {
                    "names": [], "path_dirty": False, "next": None,
                }
                site_map_state: dict[str, object] = {
                    "page": 1, "sig": None, "options": None,
                }
                site_boxes: dict[str, object] = {}
                current_site = {"value": "e(x)-hentai"}

                def load_saved() -> Settings:
                    return Settings.load(paths, dest_default=None, dest_flat=None)

                def saved_flag(raw: object) -> bool:
                    return str(raw or "").strip().lower() not in (
                        "", "off", "no", "false", "0",
                    )

                # Startup-only settings cannot be re-read on resume; everything
                # else is picked up from dredge.conf at the next pass start.
                RESTART_ONLY_KEYS = {
                    "check_engine_updates", "cookies_browser",
                }

                def restart_toast(key: str) -> None:
                    if key in RESTART_ONLY_KEYS:
                        ui.notify(
                            "saved to dredge.conf; applies after a Dredge restart",
                            type="warning",
                        )
                    else:
                        ui.notify(
                            "saved to dredge.conf; applies when Dredge resumes "
                            "(or on next start)",
                            type="positive",
                        )

                def option_changed(key: str, value: bool | str) -> None:
                    if syncing["value"]:
                        return
                    if key == "scan_links":
                        save_setting(
                            paths.settings, "scan_links", "on" if value else "off"
                        )
                        ui.notify("saved; the next download uses it", type="positive")
                    elif key == "when_done":
                        set_live_option(paths, key, str(value))
                        ui.notify("saved; this run only", type="positive")
                    else:
                        set_live_option(paths, key, bool(value))
                        ui.notify("saved; the next pass uses it", type="positive")
                    refresh()

                def saved_bool_changed(key: str, value: bool, *,
                                        restart: bool = True) -> None:
                    if syncing["value"]:
                        return
                    if saved_flag(getattr(load_saved(), key, "")) == bool(value):
                        return
                    save_setting(paths.settings, key, "on" if value else "off")
                    if restart:
                        restart_toast(key)
                    else:
                        ui.notify("saved; applies immediately", type="positive")
                    refresh()

                def saved_select_changed(key: str, value: object) -> None:
                    if syncing["value"] or value is None:
                        return
                    wanted = str(value)
                    if str(getattr(load_saved(), key, "")) == wanted:
                        return
                    save_setting(paths.settings, key, wanted)
                    restart_toast(key)
                    refresh()

                def saved_number_changed(
                    key: str, raw: object, low: int, high: int
                ) -> None:
                    if syncing["value"]:
                        return
                    try:
                        if raw is None:
                            raise ValueError
                        number = int(raw)
                        if float(raw) != number:
                            raise ValueError
                    except (TypeError, ValueError):
                        ui.notify("enter a whole number", type="negative")
                        refresh()
                        return
                    if number < low or number > high:
                        ui.notify(f"must be between {low} and {high}", type="negative")
                        refresh()
                        return
                    if int(getattr(load_saved(), key)) == number:
                        return
                    save_setting(paths.settings, key, str(number))
                    restart_toast(key)
                    refresh()

                def saved_text_changed(
                    key: str, value: str, *, fallback: bool = False
                ) -> None:
                    if syncing["value"]:
                        return
                    raw = (value or "").strip()
                    current = load_saved()
                    if fallback:
                        parts = [
                            part.strip().rstrip("\\/")
                            for part in raw.split(",")
                        ]
                        parts = [part for part in parts if part]
                        if any(not re.fullmatch(r"[A-Za-z]:", part) for part in parts):
                            ui.notify(
                                "use drive letters separated by commas, "
                                "example: C:,D:,E:",
                                type="negative",
                            )
                            refresh()
                            return
                        wanted = ",".join(part.upper() for part in parts)
                        if ",".join(current.dest_fallback) == wanted:
                            return
                    else:
                        wanted = raw
                        if str(getattr(current, key)) == wanted:
                            return
                    text_dirty[key] = False
                    save_setting(paths.settings, key, wanted)
                    restart_toast(key)
                    refresh()

                def mark_text_dirty(key: str) -> None:
                    if syncing["value"]:
                        return
                    text_dirty[key] = True

                def site_changed(value: object) -> None:
                    if value is None:
                        return
                    current_site["value"] = str(value)
                    for name, box in site_boxes.items():
                        box.set_visibility(name == current_site["value"])

                def sync_switch(switch, value: bool) -> None:
                    if switch.value == value:
                        return
                    syncing["value"] = True
                    try:
                        switch.value = value
                    finally:
                        syncing["value"] = False
                    switch.update()

                def sync_select(select, value: str) -> None:
                    if select.value == value:
                        return
                    syncing["value"] = True
                    try:
                        select.value = value
                    finally:
                        syncing["value"] = False
                    select.update()

                def sync_number(number, value: int) -> None:
                    if number.value == value:
                        return
                    syncing["value"] = True
                    try:
                        number.value = value
                    finally:
                        syncing["value"] = False
                    number.update()

                def sync_text(field, key: str, value: str) -> None:
                    if text_dirty.get(key):
                        return
                    if (field.value or "") == value:
                        return
                    syncing["value"] = True
                    try:
                        field.value = value
                    finally:
                        syncing["value"] = False
                    field.update()

                def add_option(title: str, description: str, value: bool, key: str):
                    with ui.column().classes(
                        "w-full gap-0 border-b border-gray-700 py-2"
                    ):
                        switch = ui.switch(
                            title, value=value,
                            on_change=lambda event, k=key: option_changed(
                                k, event.value
                            ),
                        )
                        ui.label(description).classes(
                            "text-xs opacity-60 ml-12 -mt-2"
                        )
                    return switch

                def add_choice(title: str, description: str, value: str, key: str):
                    with ui.column().classes(
                        "w-full gap-0 border-b border-gray-700 py-2"
                    ):
                        # A label beside the dropdown (a switch carries its own
                        # title); the description sits below, not under the menu.
                        with ui.row().classes("w-full items-center gap-3"):
                            ui.label(title).classes("text-sm")
                            select = ui.select(
                                {action: WHEN_DONE_LABELS[action]
                                 for action in WHEN_DONE_ACTIONS},
                                value=value,
                                on_change=lambda event, k=key: option_changed(
                                    k, event.value
                                ),
                            ).props("dense outlined").classes("w-72")
                        ui.label(description).classes("text-xs opacity-60")
                    return select

                def add_saved_switch(title: str, description: str, value: bool,
                                     key: str, *, restart: bool = True):
                    with ui.column().classes(
                        "w-full gap-0 border-b border-gray-700 py-2"
                    ):
                        switch = ui.switch(
                            title, value=value,
                            on_change=lambda event, k=key, r=restart:
                            saved_bool_changed(k, event.value, restart=r),
                        )
                        ui.label(description).classes(
                            "text-xs opacity-60 ml-12 -mt-2"
                        )
                    return switch

                def add_saved_choice(title: str, description: str,
                                     options: dict[str, str], value: str,
                                     key: str):
                    with ui.column().classes(
                        "w-full gap-0 border-b border-gray-700 py-2"
                    ):
                        with ui.row().classes("w-full items-center gap-3"):
                            ui.label(title).classes("text-sm")
                            select = ui.select(
                                options, value=value,
                                on_change=lambda event, k=key: saved_select_changed(
                                    k, event.value
                                ),
                            ).props("dense outlined").classes("w-72")
                        ui.label(description).classes("text-xs opacity-60")
                    return select

                def add_saved_number(title: str, description: str, value: int,
                                     key: str, low: int, high: int):
                    with ui.column().classes(
                        "w-full gap-0 border-b border-gray-700 py-2"
                    ):
                        with ui.row().classes("w-full items-center gap-3"):
                            ui.label(title).classes("text-sm")
                            number = ui.number(
                                value=value, min=low, max=high, step=1,
                                precision=0,
                                on_change=(
                                    lambda event, k=key, lo=low, hi=high:
                                    saved_number_changed(k, event.value, lo, hi)
                                ),
                            ).props("dense outlined").classes("w-36")
                        ui.label(description).classes("text-xs opacity-60")
                    return number

                def add_saved_text(title: str, description: str, value: str,
                                   key: str, *, fallback: bool = False,
                                   field_classes: str = "w-full max-w-xl"):
                    with ui.column().classes(
                        "w-full gap-0 border-b border-gray-700 py-2"
                    ):
                        field = ui.input(
                            title, value=value,
                            on_change=lambda _event, k=key: mark_text_dirty(k),
                        ).props("dense outlined").classes(field_classes)
                        commit = (
                            lambda _event=None, f=field, k=key, fb=fallback:
                            saved_text_changed(k, f.value or "", fallback=fb)
                        )
                        field.on("blur", commit)
                        field.on("keydown.enter", commit)
                        ui.label(description).classes("text-xs opacity-60")
                    return field

                async def browse_default_dir() -> None:
                    current = load_saved()
                    dest_name = current.default_dest
                    current_path = str(current.destinations[dest_name].path)
                    try:
                        chosen = await nicegui_run.io_bound(
                            _choose_directory, current_path
                        )
                    except Exception as exc:  # noqa: BLE001 - report a dialog fault
                        ui.notify(
                            f"could not open the folder picker: {exc}",
                            type="negative",
                        )
                        return
                    if not chosen:
                        return
                    chosen_path = str(Path(chosen))
                    if chosen_path == current_path:
                        return
                    save_destination_path(paths.settings, dest_name, chosen_path)
                    restart_toast("default_dest_dir")
                    refresh()

                def site_destination_options(
                    settings_obj: Settings,
                ) -> dict[str, str]:
                    names = sorted(
                        settings_obj.destinations,
                        key=lambda name: (name != settings_obj.default_dest, name),
                    )
                    return {name: name for name in names}

                def custom_destination_names(settings_obj: Settings) -> list[str]:
                    return sorted(
                        name for name in settings_obj.destinations
                        if name not in ("default", "flat")
                    )

                def destination_base(settings_obj: Settings) -> Path:
                    dest = settings_obj.destinations.get(settings_obj.default_dest)
                    return dest.path if dest else paths.root

                def resolve_custom_dest_path(value: str, base: Path) -> Path:
                    candidate = Path(value.strip()).expanduser()
                    if not candidate.is_absolute():
                        candidate = base / candidate
                    return candidate

                def destination_layout_changed(
                    dest_name: object, checked: bool
                ) -> None:
                    if syncing["value"]:
                        return
                    name = str(dest_name or "").strip().lower()
                    if not name:
                        return
                    current = load_saved()
                    dest = current.destinations.get(name)
                    wanted = "creator" if checked else "flat"
                    if dest is None or dest.layout == wanted:
                        return
                    try:
                        save_destination_layout(paths.settings, name, wanted)
                    except (OSError, ValueError) as exc:
                        ui.notify(
                            f"could not save destination layout: {exc}",
                            type="negative",
                        )
                        refresh()
                        return
                    restart_toast("custom_dest")
                    refresh()

                def custom_dest_path_changed(_event=None) -> None:
                    if not syncing["value"]:
                        custom_dest_state["path_dirty"] = True

                def custom_dest_commit(_event=None) -> None:
                    if syncing["value"]:
                        return
                    custom_dest_state["path_dirty"] = False
                    name = custom_dest_select.value
                    if not name:
                        return
                    raw = (custom_dest_path.value or "").strip()
                    if not raw:
                        ui.notify("enter a folder path", type="negative")
                        refresh()
                        return
                    current = load_saved()
                    resolved = resolve_custom_dest_path(
                        raw, destination_base(current)
                    )
                    dest = current.destinations.get(str(name))
                    if dest and dest.path == resolved:
                        return
                    try:
                        save_custom_destination(
                            paths.settings, str(name), str(resolved)
                        )
                    except (OSError, ValueError) as exc:
                        ui.notify(
                            f"could not save destination: {exc}", type="negative"
                        )
                        refresh()
                        return
                    restart_toast("custom_dest")
                    refresh()

                def custom_dest_selected(_event=None) -> None:
                    if syncing["value"]:
                        return
                    custom_dest_state["path_dirty"] = False
                    show_custom_destination(load_saved(), force=True)

                def custom_dest_remove_clicked() -> None:
                    name = custom_dest_select.value
                    if not name:
                        return
                    current = load_saved()
                    names = custom_destination_names(current)
                    index = names.index(name) if name in names else 0
                    try:
                        removed = remove_custom_destination(
                            paths.settings, str(name)
                        )
                    except OSError as exc:
                        ui.notify(
                            f"could not update dredge.conf: {exc}",
                            type="negative",
                        )
                        return
                    if not removed:
                        ui.notify(
                            f"destination '{name}' was not found in dredge.conf",
                            type="warning",
                        )
                        return
                    custom_dest_state["names"] = []
                    custom_dest_state["path_dirty"] = False
                    remaining = [n for n in names if n != name]
                    custom_dest_state["next"] = (
                        remaining[min(index, len(remaining) - 1)]
                        if remaining else None
                    )
                    ui.notify(
                        f"removed custom destination '{name}'; its sites use "
                        "the default directory",
                        type="positive",
                    )
                    restart_toast("custom_dest")
                    refresh()

                def add_custom_destination() -> None:
                    name = (new_dest_name.value or "").strip().lower()
                    raw = (new_dest_path.value or "").strip()
                    if not re.fullmatch(r"[a-z0-9][a-z0-9._-]*", name):
                        ui.notify(
                            "name must use letters, numbers, '.', '-' or '_' only",
                            type="negative",
                        )
                        return
                    if name in ("default", "flat"):
                        ui.notify(
                            "'default' and 'flat' are reserved destination names",
                            type="negative",
                        )
                        return
                    if not raw:
                        ui.notify("enter a folder path", type="negative")
                        return
                    current = load_saved()
                    if name in current.destinations:
                        ui.notify(
                            f"destination '{name}' already exists",
                            type="negative",
                        )
                        return
                    resolved = resolve_custom_dest_path(
                        raw, destination_base(current)
                    )
                    try:
                        save_custom_destination(
                            paths.settings, name, str(resolved),
                            layout=(
                                "creator" if new_dest_layout.value else "flat"
                            ),
                        )
                    except (OSError, ValueError) as exc:
                        ui.notify(
                            f"could not save destination: {exc}", type="negative"
                        )
                        return
                    new_dest_name.value = ""
                    new_dest_path.value = ""
                    new_dest_layout.value = True
                    add_dest_dialog.close()
                    custom_dest_state["names"] = []
                    custom_dest_state["path_dirty"] = False
                    custom_dest_state["next"] = name
                    restart_toast("custom_dest")
                    ui.notify(
                        f"saved custom destination '{name}'", type="positive"
                    )
                    refresh()

                def show_custom_destination(
                    current_settings: Settings, *, force: bool = False,
                ) -> None:
                    names = custom_destination_names(current_settings)
                    preferred = custom_dest_state.get("next")
                    target = custom_dest_select.value
                    if preferred in names:
                        target = preferred
                        custom_dest_state["next"] = None
                    if target not in names:
                        target = names[0] if names else None
                    if names != custom_dest_state.get("names"):
                        syncing["value"] = True
                        try:
                            custom_dest_select.set_options(
                                {name: name for name in names}, value=target
                            )
                        finally:
                            syncing["value"] = False
                        custom_dest_state["names"] = list(names)
                    elif custom_dest_select.value != target:
                        syncing["value"] = True
                        try:
                            custom_dest_select.value = target
                        finally:
                            syncing["value"] = False
                        custom_dest_select.update()
                    active = bool(names)
                    for control in (
                        custom_dest_select, custom_dest_path,
                        custom_dest_layout, custom_dest_remove,
                    ):
                        if control.enabled != active:
                            control.enabled = active
                            control.update()
                    if not active:
                        if custom_dest_path.value:
                            syncing["value"] = True
                            try:
                                custom_dest_path.value = ""
                            finally:
                                syncing["value"] = False
                            custom_dest_path.update()
                        if custom_dest_layout.value:
                            syncing["value"] = True
                            try:
                                custom_dest_layout.value = False
                            finally:
                                syncing["value"] = False
                            custom_dest_layout.update()
                        return
                    dest = current_settings.destinations.get(str(target))
                    wanted_layout = bool(dest and dest.layout != "flat")
                    if custom_dest_layout.value != wanted_layout:
                        syncing["value"] = True
                        try:
                            custom_dest_layout.value = wanted_layout
                        finally:
                            syncing["value"] = False
                        custom_dest_layout.update()
                    if not force and custom_dest_state.get("path_dirty"):
                        return
                    text = str(dest.path) if dest else ""
                    if (custom_dest_path.value or "") == text:
                        return
                    syncing["value"] = True
                    try:
                        custom_dest_path.value = text
                    finally:
                        syncing["value"] = False
                    custom_dest_path.update()

                initial_custom_names = custom_destination_names(saved)
                initial_custom_name = (
                    initial_custom_names[0] if initial_custom_names else None
                )
                initial_custom_path = ""
                initial_custom_layout = True
                if initial_custom_name:
                    initial_dest = saved.destinations.get(initial_custom_name)
                    if initial_dest:
                        initial_custom_path = str(initial_dest.path)
                        initial_custom_layout = initial_dest.layout != "flat"
                custom_dest_state["names"] = list(initial_custom_names)

                with ui.column().classes("w-full gap-1 p-4"):
                    ui.label("Options").classes("text-base font-bold")
                    ui.label(
                        "Run-only switches apply to the running Dredge and reset when it "
                        "restarts. Saved settings apply after Dredge restarts."
                    ).classes("text-xs opacity-60 pb-2")
                    with ui.tabs().props("dense align=left").classes("w-full") as option_tabs:
                        general_subtab = ui.tab("General")
                        downloads_subtab = ui.tab("Downloads")
                        storage_subtab = ui.tab("Storage")
                        destinations_subtab = ui.tab("Site destinations")
                        network_subtab = ui.tab("Network")
                        sites_subtab = ui.tab("Site-specific")
                    with ui.tab_panels(option_tabs, value=general_subtab).classes("w-full"):
                        with ui.tab_panel(general_subtab).classes("p-0"):
                            clipboard_switch = add_saved_switch(
                                "Monitor clipboard",
                                "Watch copied URLs and stage them in clipboard.txt; "
                                "they wait there until you queue them. Applies "
                                "immediately.",
                                saved_flag(saved.clipboard_monitor),
                                "clipboard_monitor", restart=False,
                            )
                            records_switch = add_saved_switch(
                                "Records check",
                                "Check clipboard links for duplicates in queue.txt, "
                                "fail/offline/later and downloads.tsv when queueing "
                                "them. Applies immediately and persists across restarts.",
                                bool(saved.records_check), "records_check",
                                restart=False,
                            )
                            scan_switch = add_option(
                                "Scan downloaded URL for more links",
                                "Reads the .description/JSON sidecars every download writes, "
                                "stages their links in clipboard.txt, then recycles them.",
                                scan_links_on(paths), "scan_links",
                            )
                            strict_switch = add_saved_switch(
                                "Strict mode",
                                "Filters unsupported hosts when clipboard links are "
                                "queued, and the generic yt-dlp tier only runs on "
                                "generic-sites.txt hosts. Applies immediately and "
                                "persists across restarts.",
                                saved_flag(saved.strict_generic), "strict_generic",
                                restart=False,
                            )
                            when_select = add_choice(
                                "When done:",
                                "What this run does when the queue is empty or no destination "
                                "drive has room: nothing, close Dredge and this panel, sleep, "
                                "or shut the PC down. This run only.",
                                str(live["when_done"]), "when_done",
                            )
                            check_update_switch = add_saved_switch(
                                "Check for engine updates on startup",
                                "Updates yt-dlp, gallery-dl, megatools, "
                                "mediafire_rs and gdown when Dredge starts "
                                "(plus winget ffmpeg / Node.js when permitted) "
                                "and prints a clickable changelog link when a "
                                "version changes. Applies after Dredge restarts.",
                                saved_flag(saved.check_engine_updates),
                                "check_engine_updates",
                            )
                            options_hint = ui.label("").classes(
                                "text-xs text-amber-3 pt-2"
                            )
                        with ui.tab_panel(downloads_subtab).classes("p-0"):
                            lanes_number = add_saved_number(
                                "Lanes:",
                                "Concurrent downloads, 1-16. Applies when Dredge "
                                "resumes (or on next start).",
                                int(saved.max_downloads), "max_downloads", 1, 16,
                            )
                            per_site_number = add_saved_number(
                                "Max downloads per site:",
                                "Maximum simultaneous downloads for one site, "
                                "0 = no limit, 1-16. Applies when Dredge resumes "
                                "(or on next start).",
                                int(saved.max_per_site), "max_per_site", 0, 16,
                            )
                            warn_number = add_saved_number(
                                "Warn page listing at:",
                                "Warn when one URL produces this many files or more "
                                "(0 turns the warning off). Applies when Dredge "
                                "resumes (or on next start).",
                                int(saved.warn_page_listing), "warn_page_listing",
                                0, 1000,
                            )
                        with ui.tab_panel(storage_subtab).classes("p-0"):
                            with ui.column().classes(
                                "w-full gap-0 border-b border-gray-700 py-2"
                            ):
                                with ui.row().classes(
                                    "w-full items-center gap-3 flex-wrap"
                                ):
                                    ui.label("Default download directory:").classes(
                                        "text-sm w-52 shrink-0 whitespace-nowrap"
                                    )
                                    default_dir_field = ui.input(
                                        value=str(
                                            saved.destinations[saved.default_dest].path
                                        )
                                    ).props("dense outlined readonly").classes(
                                        "shrink-0"
                                    ).style("width: 40.75rem")
                                    default_layout_check = ui.checkbox(
                                        "Separate by uploader",
                                        value=(
                                            saved.destinations[saved.default_dest]
                                            .layout != "flat"
                                        ),
                                        on_change=lambda event:
                                            destination_layout_changed(
                                                load_saved().default_dest,
                                                bool(event.value),
                                            ),
                                    ).props("dense")
                                    default_layout_check.tooltip(
                                        "One folder per uploader/creator "
                                        "(layout = creator)"
                                    )
                                    ui.button(
                                        "Choose folder",
                                        icon="folder_open",
                                        on_click=lambda: browse_default_dir(),
                                    ).props("dense unelevated no-caps")
                                ui.label(
                                    "Where downloads go. 'Separate by uploader' "
                                    "puts each download in a folder named after its "
                                    "uploader/creator; unchecked writes files "
                                    "directly in this directory. Saved to "
                                    "dredge.conf; applies when Dredge resumes "
                                    "(or on next start)."
                                ).classes("text-xs opacity-60")
                            with ui.column().classes(
                                "w-full gap-0 border-b border-gray-700 py-2"
                            ):
                                with ui.row().classes(
                                    "w-full items-center gap-3 flex-wrap"
                                ):
                                    ui.label("Custom destination:").classes(
                                        "text-sm w-52 shrink-0 whitespace-nowrap"
                                    )
                                    custom_dest_select = ui.select(
                                        {name: name for name in initial_custom_names},
                                        value=initial_custom_name,
                                        on_change=lambda _event: custom_dest_selected(),
                                    ).props("dense outlined").classes(
                                        "w-48 shrink-0"
                                    )
                                    custom_dest_path = ui.input(
                                        value=initial_custom_path,
                                        placeholder="folder path or subfolder name",
                                        on_change=lambda _event: custom_dest_path_changed(),
                                    ).props("dense outlined").classes(
                                        "w-full max-w-md shrink-0"
                                    )
                                    custom_dest_path.on(
                                        "blur", lambda _event: custom_dest_commit()
                                    )
                                    custom_dest_path.on(
                                        "keydown.enter",
                                        lambda _event: custom_dest_commit(),
                                    )
                                    custom_dest_layout = ui.checkbox(
                                        "Separate by uploader",
                                        value=bool(initial_custom_layout),
                                        on_change=lambda event:
                                            destination_layout_changed(
                                                custom_dest_select.value,
                                                bool(event.value),
                                            ),
                                    ).props("dense")
                                    custom_dest_layout.tooltip(
                                        "One folder per uploader/creator "
                                        "(layout = creator)"
                                    )
                                    custom_dest_remove = ui.button(
                                        icon="close",
                                        on_click=lambda: custom_dest_remove_clicked(),
                                    ).props("dense flat round color=negative")
                                    custom_dest_remove.tooltip(
                                        "Exclude this custom destination"
                                    )
                                    ui.button(
                                        "New destination", icon="add",
                                        on_click=lambda: add_dest_dialog.open(),
                                    ).props("dense unelevated no-caps")
                                ui.label(
                                    "Custom destinations are the [dest:NAME] sections "
                                    "in dredge.conf. A subfolder name is placed inside "
                                    "the default directory and saved as a full path; a "
                                    "full path (for example D:\\Music) is used as "
                                    "entered. 'Separate by uploader' puts each download "
                                    "in an uploader/creator subfolder; unchecked writes "
                                    "files directly in the destination. Removing one "
                                    "sends its sites to the default directory. Applies "
                                    "when Dredge resumes (or on next start)."
                                ).classes("text-xs opacity-60")
                            with ui.dialog() as add_dest_dialog, \
                                    ui.card().classes("bg-grey-9"):
                                ui.label("New custom destination").classes(
                                    "text-sm font-bold"
                                )
                                new_dest_name = ui.input(
                                    "Name", placeholder="e.g. music",
                                ).props("dense outlined").classes("w-72")
                                new_dest_path = ui.input(
                                    "Folder path or subfolder name",
                                    placeholder="e.g. music or D:\\Music",
                                ).props("dense outlined").classes("w-72")
                                new_dest_layout = ui.checkbox(
                                    "Separate by uploader", value=True,
                                ).props("dense")
                                ui.label(
                                    "A subfolder name is placed inside the default "
                                    "directory and saved as a full path; a full path "
                                    "is used as entered. 'Separate by uploader' puts "
                                    "each download in an uploader/creator subfolder; "
                                    "unchecked writes files directly in the "
                                    "destination."
                                ).classes("text-xs opacity-60 max-w-sm")
                                with ui.row().classes("w-full justify-end"):
                                    ui.button(
                                        "Cancel", on_click=add_dest_dialog.close,
                                    ).props("flat")
                                    ui.button(
                                        "Add",
                                        on_click=lambda: add_custom_destination(),
                                    ).props("color=primary")
                            fallback_field = add_saved_text(
                                "Fallback drives:",
                                "Drives used when the primary drive fills up, "
                                "separated by commas. example: C:,D:,E: "
                                "Applies when Dredge resumes (or on next start).",
                                ",".join(saved.dest_fallback), "dest_fallback",
                                fallback=True,
                            )
                            floor_number = add_saved_number(
                                "Stop below free space (GB):",
                                "If no destination has this many GB free, the pass "
                                "stops and waits, 0-20. Applies when Dredge resumes "
                                "(or on next start).",
                                int(saved.dest_fallback_below_gb),
                                "dest_fallback_below_gb", 0, 20,
                            )
                        with ui.tab_panel(destinations_subtab).classes("p-0"):
                            @ui.refreshable
                            def site_rows_ui() -> None:
                                current = load_saved()
                                options = site_destination_options(current)
                                default_name = current.default_dest
                                rules = load_rules(str(paths.sites))
                                rows = sorted(
                                    (
                                        host,
                                        rule.dest
                                        if rule.dest in options else default_name,
                                    )
                                    for host, rule in rules.items()
                                )
                                counts = {name: 0 for name in options}
                                for _, dest in rows:
                                    counts[dest] = counts.get(dest, 0) + 1
                                ui.label("Destinations:").classes(
                                    "text-xs font-bold opacity-80"
                                )
                                with ui.column().classes(
                                    "w-full gap-0 border-b border-gray-800 pb-1"
                                ):
                                    for name in options:
                                        dest = current.destinations.get(name)
                                        if dest is None:
                                            continue
                                        mode = (
                                            "flat"
                                            if dest.layout == "flat"
                                            else "separate by uploader"
                                        )
                                        ui.label(
                                            f"{name} → {dest.path} ({mode})"
                                        ).classes("font-mono text-xs opacity-70")
                                ui.label(
                                    f"{len(rows)} site(s)   " + "   ".join(
                                        f"{name}: {counts.get(name, 0)}"
                                        for name in options
                                    )
                                ).classes("text-xs opacity-70")
                                query = (site_search.value or "").strip().lower()
                                filtered = [
                                    (host, dest) for host, dest in rows
                                    if not query or query in host.lower()
                                    or query in dest.lower()
                                ]
                                per_page = 25
                                pages = max(
                                    1, (len(filtered) + per_page - 1) // per_page
                                )
                                page = max(
                                    1,
                                    min(int(site_map_state.get("page", 1)), pages),
                                )
                                site_map_state["page"] = page
                                if not filtered:
                                    ui.label("No sites match.").classes(
                                        "text-xs opacity-60"
                                    )
                                start = (page - 1) * per_page
                                for host, dest in filtered[start:start + per_page]:
                                    with ui.row().classes(
                                        "w-full items-center gap-3 "
                                        "border-b border-gray-800 py-0.5"
                                    ):
                                        ui.label(host).classes(
                                            "font-mono text-xs w-72"
                                        )
                                        ui.select(
                                            options, value=dest,
                                            on_change=lambda event, h=host:
                                                site_dest_changed(h, event.value),
                                        ).props("dense outlined").classes("w-40")
                                with ui.row().classes(
                                    "w-full items-center gap-2 py-1"
                                ):
                                    prev_button = ui.button(
                                        "prev", icon="chevron_left",
                                        on_click=lambda: site_page(-1),
                                    ).props("dense flat size=sm")
                                    prev_button.enabled = page > 1
                                    ui.label(
                                        f"page {page} / {pages}   "
                                        f"{len(filtered)} matching site(s)"
                                    ).classes("text-xs opacity-60")
                                    next_button = ui.button(
                                        "next", icon="chevron_right",
                                        on_click=lambda: site_page(1),
                                    ).props("dense flat size=sm")
                                    next_button.enabled = page < pages

                            def site_filter_changed(_event=None) -> None:
                                site_map_state["page"] = 1
                                site_rows_ui.refresh()

                            def site_page(step: int) -> None:
                                site_map_state["page"] = int(
                                    site_map_state.get("page", 1)
                                ) + step
                                site_rows_ui.refresh()

                            def site_dest_changed(host: str, dest: object) -> None:
                                current = load_saved()
                                default_name = current.default_dest
                                wanted = str(dest or default_name)
                                target = (
                                    "default" if wanted == default_name else wanted
                                )
                                try:
                                    changed = save_site_destination(
                                        paths.sites, host, target
                                    )
                                except (OSError, ValueError) as exc:
                                    ui.notify(
                                        f"could not update sites.txt: {exc}",
                                        type="negative",
                                    )
                                    site_rows_ui.refresh()
                                    return
                                if changed:
                                    site_map_state["sig"] = None
                                    restart_toast("site_destination")
                                    ui.notify(
                                        f"{host} -> {wanted}", type="positive"
                                    )
                                    site_rows_ui.refresh()

                            def add_site_mapping() -> None:
                                raw = (site_add_host.value or "").strip().lower()
                                raw = re.sub(r"^https?://", "", raw)
                                host = raw.split("/", 1)[0].rstrip(".")
                                host = host.removeprefix("www.")
                                if not re.fullmatch(
                                    r"[a-z0-9][a-z0-9.-]*\.[a-z0-9-]+", host
                                ):
                                    ui.notify(
                                        "enter a bare site host, e.g. example.com",
                                        type="negative",
                                    )
                                    return
                                current = load_saved()
                                default_name = current.default_dest
                                wanted = str(site_add_dest.value or default_name)
                                target = (
                                    "default" if wanted == default_name else wanted
                                )
                                try:
                                    changed = save_site_destination(
                                        paths.sites, host, target, create=True
                                    )
                                except (OSError, ValueError) as exc:
                                    ui.notify(
                                        f"could not update sites.txt: {exc}",
                                        type="negative",
                                    )
                                    return
                                site_add_host.value = ""
                                site_map_state["page"] = 1
                                site_map_state["sig"] = None
                                restart_toast("site_destination")
                                ui.notify(
                                    f"{host} -> {wanted}" if changed
                                    else f"{host} already uses {wanted}",
                                    type="positive" if changed else "warning",
                                )
                                site_rows_ui.refresh()

                            with ui.column().classes("w-full gap-2 p-4"):
                                ui.label("Sites by destination").classes(
                                    "text-sm font-bold"
                                )
                                ui.label(
                                    "Changing a row updates dest=NAME on that "
                                    "site's line in config/sites.txt. Applies when "
                                    "Dredge resumes (or on next start)."
                                ).classes("text-xs opacity-60")
                                with ui.row().classes(
                                    "w-full items-center gap-2 flex-wrap"
                                ):
                                    site_search = ui.input(
                                        placeholder="Filter sites...",
                                        on_change=lambda _event:
                                            site_filter_changed(),
                                    ).props(
                                        "dense outlined clearable"
                                    ).classes("w-72")
                                    ui.label("Add site:").classes(
                                        "text-xs opacity-60"
                                    )
                                    site_add_host = ui.input(
                                        placeholder="example.com",
                                    ).props("dense outlined").classes("w-56")
                                    site_add_dest = ui.select(
                                        {
                                            name: name
                                            for name in site_destination_options(
                                                saved
                                            )
                                        },
                                        value=saved.default_dest,
                                    ).props("dense outlined").classes("w-40")
                                    ui.button(
                                        "Add", icon="add",
                                        on_click=lambda: add_site_mapping(),
                                    ).props("dense unelevated no-caps")
                                site_rows_ui()
                        with ui.tab_panel(network_subtab).classes("p-0"):
                            timeout_number = add_saved_number(
                                "Timeout block (minutes):",
                                "How long a stalled host waits before retrying, "
                                "0-60. Applies when Dredge resumes (or on next start).",
                                int(saved.timeout_block_minutes),
                                "timeout_block_minutes", 0, 60,
                            )
                            cookies_field = add_saved_text(
                                "Cookies browser:",
                                "Browser Dredge exports cookies from at startup, "
                                "passed to gallery-dl (e.g. floorp, firefox, chrome, "
                                "edge). Dredge does not detect installed browsers. "
                                "Applies after Dredge restarts.",
                                str(saved.cookies_browser), "cookies_browser",
                                field_classes="w-48",
                            )
                        with ui.tab_panel(sites_subtab).classes("p-0"), \
                                ui.column().classes("w-full gap-1 py-2"):
                            with ui.row().classes("w-full items-center gap-3"):
                                ui.label("Site:").classes("text-sm")
                                ui.select(
                                    ["e(x)-hentai", "Pixiv", "MEGA"],
                                    value=current_site["value"],
                                    on_change=lambda event: site_changed(
                                        event.value
                                    ),
                                ).props("dense outlined").classes("w-72")
                            ui.label(
                                "Options for the selected site. Saved to "
                                "dredge.conf; applies when Dredge resumes "
                                "(or on next start)."
                            ).classes("text-xs opacity-60")
                            with ui.column().classes(
                                "w-full gap-1 py-2"
                            ) as exhentai_box:
                                exhentai_choice = add_saved_choice(
                                    "Quality:",
                                    "High asks for originals (costs GP and can "
                                    "fail); Low takes the free 1280px resized "
                                    "copy. Applies when Dredge resumes.",
                                    {
                                        "high": "High (originals, costs GP)",
                                        "low": "Low (1280px resized copy)",
                                    },
                                    str(saved.exhentai_quality),
                                    "exhentai_quality",
                                )
                                save_gp_switch = add_saved_switch(
                                    "Save GP in peak hours",
                                    "Old e-hentai galleries wait for the free "
                                    "off-peak window instead of spending GP. "
                                    "Applies when Dredge resumes.",
                                    str(saved.save_gp_peak).strip().lower()
                                    in ("on", "yes", "true", "1"),
                                    "save_gp_peak",
                                )
                            site_boxes["e(x)-hentai"] = exhentai_box
                            with ui.column().classes(
                                "w-full gap-1 py-2"
                            ) as pixiv_box:
                                ugoira_choice = add_saved_choice(
                                    "Ugoira quality:",
                                    "High keeps the original ugoira frames; "
                                    "Low re-encodes to a smaller webm/mp4. "
                                    "Applies when Dredge resumes.",
                                    {
                                        "high": "High (keep original)",
                                        "low": "Low (re-encode to webm)",
                                    },
                                    str(saved.ugoira_quality),
                                    "ugoira_quality",
                                )
                            pixiv_box.set_visibility(False)
                            site_boxes["Pixiv"] = pixiv_box
                            with ui.column().classes(
                                "w-full gap-1 py-2"
                            ) as mega_box:
                                mega_login_field = ui.input(
                                    "Login (email)",
                                    value=mega_login_saved,
                                    on_change=lambda _event:
                                        mark_text_dirty("mega_login"),
                                ).props("dense outlined").classes("w-72")
                                mega_password_field = ui.input(
                                    "Password",
                                    value=mega_password_saved,
                                    password=True,
                                    password_toggle_button=True,
                                    on_change=lambda _event:
                                        mark_text_dirty("mega_password"),
                                ).props("dense outlined").classes("w-72")

                                def save_mega_clicked() -> None:
                                    try:
                                        save_mega_login(
                                            paths.mega_ini,
                                            mega_login_field.value or "",
                                            mega_password_field.value or "",
                                        )
                                    except (OSError, ValueError) as exc:
                                        ui.notify(
                                            f"could not save mega.ini: {exc}",
                                            type="negative",
                                        )
                                        return
                                    text_dirty["mega_login"] = False
                                    text_dirty["mega_password"] = False
                                    ui.notify(
                                        "saved to mega.ini; the next MEGA "
                                        "link uses it",
                                        type="positive",
                                    )
                                    refresh()

                                ui.button(
                                    "Save login",
                                    icon="save",
                                    on_click=lambda: save_mega_clicked(),
                                ).props("dense unelevated no-caps")
                                ui.label(
                                    "megatools' account login, saved to "
                                    "mega.ini in plain text. Public MEGA links "
                                    "work anonymously; a MEGA Pro plan's transfer "
                                    "quota applies only when logged in. Applies "
                                    "to the next MEGA link."
                                ).classes("text-xs opacity-60")
                            mega_box.set_visibility(False)
                            site_boxes["MEGA"] = mega_box

        history: dict[str, object] = {
            "page": 0, "seq": 0, "sig": None, "shown": False,
        }

        def archive_signature() -> tuple[int, int] | None:
            """Archive identity so tab selection can skip an unchanged reload."""
            try:
                stat = paths.archive.stat()
            except OSError:
                return None
            return stat.st_mtime_ns, stat.st_size

        async def history_slice() -> None:
            """Stream the requested History page from downloads.tsv.

            The archive is never kept in memory: each page/filter request scans
            the file in a worker thread and returns only the visible 30 rows.
            """
            history["seq"] = int(history["seq"]) + 1
            seq = int(history["seq"])
            query = (history_search.value or "").strip()
            page = max(0, int(history["page"]))
            per_page = 30
            history_status.set_text("loading archive...")
            while True:
                total, matched, chunk = await nicegui_run.io_bound(
                    model.archive_page, paths, query, page, per_page
                )
                if seq != int(history["seq"]):
                    return
                pages = max(1, (matched + per_page - 1) // per_page)
                clamped = max(0, min(page, pages - 1))
                if clamped == page:
                    break
                page = clamped
            history["page"] = page
            history["sig"] = archive_signature()
            history["shown"] = True
            history_table.rows = []
            for line in chunk:
                row = model.archive_fields(line)
                history_table.rows.append(
                    {"time": row[0], "url": row[1], "names": row[2], "folder": row[4]}
                )
            history_table.update()
            history_status.set_text(
                f"{matched:,} of {total:,} rows · page {page + 1}/{pages}"
            )
            history_prev.enabled = page > 0
            history_next.enabled = page + 1 < pages

        async def history_tab_selected(event) -> None:
            """Load downloads.tsv when the History tab is picked and it changed."""
            if event.value != history_tab._props.get("name"):
                return
            sig = archive_signature()
            if history["shown"] and sig == history["sig"]:
                return
            await history_slice()

        tabs.on_value_change(history_tab_selected)

        def lanes_tab_selected(event) -> None:
            """Show the newest run-log lines when the Lanes tab is picked."""
            if event.value != lanes_tab._props.get("name"):
                return
            ui.run_javascript(
                "setTimeout(() => {"
                f" const el = document.getElementById('{log_box.html_id}');"
                " if (el) el.scrollTop = el.scrollHeight;"
                "}, 50);"
            )

        tabs.on_value_change(lanes_tab_selected)

        async def history_page(step: int) -> None:
            history["page"] = max(0, int(history["page"]) + step)
            await history_slice()

        async def history_search_changed(_event=None) -> None:
            history["page"] = 0
            await history_slice()

        search_state: dict[str, object] = {
            "matches": [], "counts": {}, "page": 0, "seq": 0, "query": "",
        }

        def search_slice() -> None:
            matches = search_state["matches"] or []
            per_page = 50
            pages = max(1, (len(matches) + per_page - 1) // per_page)
            page = max(0, min(int(search_state["page"]), pages - 1))
            search_state["page"] = page
            start = page * per_page
            chunk = matches[start:start + per_page]
            search_table.rows = [
                {
                    "id": start + offset,
                    "source": match.source,
                    "line": match.line,
                    "text": match.text,
                }
                for offset, match in enumerate(chunk)
            ]
            search_table.update()
            counts = search_state["counts"] or {}
            breakdown = " · ".join(
                f"{name} {counts.get(name, 0):,}"
                for name in (
                    "downloads.tsv", "fail.txt", "later.txt",
                    "offline.txt", "queue.txt", "logs",
                )
            )
            query = str(search_state["query"])
            search_status.set_text(
                f"{len(matches):,} match(es) for {query!r} · page {page + 1}/{pages} · "
                f"{breakdown}"
            )
            search_prev.enabled = page > 0
            search_next.enabled = page + 1 < pages

        async def search_now() -> None:
            query = (search_input.value or "").strip()
            search_state["seq"] = int(search_state["seq"]) + 1
            seq = search_state["seq"]
            if not query:
                search_state["matches"] = []
                search_state["counts"] = {}
                search_state["query"] = ""
                search_state["page"] = 0
                search_table.rows = []
                search_table.update()
                search_status.set_text("type a string to search the records and logs")
                search_prev.enabled = False
                search_next.enabled = False
                search_button.enabled = True
                return
            search_state["query"] = query
            search_status.set_text(f"searching every record file and log for {query!r}...")
            search_button.enabled = False
            try:
                matches, counts = await nicegui_run.io_bound(model.search_all, paths, query)
            finally:
                if seq == search_state["seq"]:
                    search_button.enabled = True
            if seq != search_state["seq"]:
                return
            search_state["matches"] = matches
            search_state["counts"] = counts
            search_state["page"] = 0
            search_slice()

        def search_page(step: int) -> None:
            search_state["page"] = int(search_state["page"]) + step
            search_slice()

        with ui.dialog() as close_dialog, ui.card().classes("bg-grey-9"):
            ui.label("Stop Dredge?").classes("text-sm font-bold")
            ui.label(
                "It pauses, waits up to five seconds for the running extractors, then kills "
                "the process. Anything half-downloaded resumes next time."
            ).classes("text-xs max-w-sm")
            with ui.row().classes("w-full justify-end"):
                ui.button("Cancel", on_click=close_dialog.close).props("flat")
                ui.button("Stop Dredge", on_click=lambda: close_engine()).props("color=negative")

        async def shutdown_panel() -> None:
            """Stop the panel server; Dredge is a separate process and keeps going."""
            shutdown_dialog.close()
            ui.notify(
                "shutting down the web interface - Dredge keeps running",
                type="info",
            )
            # Give the toast a moment to reach the browser before the server
            # stops; the tab then shows the usual lost-connection state.
            await asyncio.sleep(0.2)
            try:
                nicegui_app.shutdown()
            except Exception as exc:  # noqa: BLE001 - report it instead of dying silently
                ui.notify(f"could not shut down the panel: {exc}", type="negative")

        async def restart_panel() -> None:
            """Launch a replacement panel once this process exits, then stop."""
            shutdown_dialog.close()
            ui.notify(
                "restarting the web interface - Dredge keeps running",
                type="info",
            )
            # Give the toast a moment to reach the browser before the server
            # stops; the helper waits for this pid and relaunches the panel.
            await asyncio.sleep(0.2)
            try:
                actions.restart_panel(paths, port)
            except OSError as exc:
                ui.notify(
                    f"could not restart the web interface: {exc}",
                    type="negative",
                )
                return
            try:
                nicegui_app.shutdown()
            except Exception as exc:  # noqa: BLE001 - report it instead of dying silently
                ui.notify(f"could not shut down the panel: {exc}", type="negative")

        with ui.dialog() as shutdown_dialog, ui.card().classes("bg-grey-9"):
            ui.label("Restart or shut down?").classes(
                "text-sm font-bold text-white"
            )
            ui.label(
                "Restart reloads the web interface (Dredge keeps running). "
                "Shutdown stops the web interface only; Dredge keeps running."
            ).classes("text-xs max-w-sm text-grey-3")
            with ui.row().classes("w-full justify-end items-center gap-2"):
                ui.button(
                    "Cancel", icon="cancel", on_click=shutdown_dialog.close,
                ).props("outline no-caps no-wrap").classes("w-40")
                ui.button(
                    "Restart", icon="refresh", on_click=restart_panel,
                ).props("color=primary no-caps no-wrap").classes("w-40")
                ui.button(
                    "Shutdown", icon="power_settings_new", on_click=shutdown_panel,
                ).props("color=negative no-caps no-wrap").classes("w-40")

        def toggle_pause() -> None:
            actions.set_paused(paths, not paths.paused.exists())
            ui.notify("paused" if paths.paused.exists() else "resumed")
            refresh()

        async def pause_or_resume() -> None:
            """Resume also brings the engine up when it is not running."""
            if not paths.paused.exists() and not model.running(paths):
                await start()
                return
            if paths.paused.exists():
                actions.set_paused(paths, False)
                ui.notify("resumed")
                if model.running(paths):
                    refresh()
                else:
                    await start()
                return
            actions.set_paused(paths, True)
            ui.notify("paused")
            refresh()

        def run_click() -> None:
            if model.running(paths):
                close_dialog.open()
            else:
                refresh()

        async def start() -> None:
            run_button.enabled = False
            try:
                pid = await nicegui_run.io_bound(actions.start_engine, paths)
            except actions.PanelError as exc:
                ui.notify(str(exc), type="negative")
            else:
                ui.notify(f"Dredge started (pid {pid})", type="positive")
            refresh()

        async def close_engine() -> None:
            close_dialog.close()
            note = ui.notification("closing Dredge...", spinner=True)
            result = await nicegui_run.io_bound(actions.stop_engine, paths, _STOP_TIMEOUT)
            # A hard stop may not run the engine's own cleanup; clear here so
            # the Options tab shows the next run's defaults, not stale switches.
            clear_live_options(paths)
            note.dismiss()
            ui.notify(result, type="positive")
            refresh()

        async def mega_check() -> None:
            if not engines.megadl:
                ui.notify("megatools not found", type="negative")
                return
            note = ui.notification("probing failed MEGA links...", spinner=True)
            checked, moved = await nicegui_run.io_bound(
                actions.probe_mega_offline, paths, engines.megadl
            )
            note.dismiss()
            mega_label.set_text(f"{moved} of {checked} moved to offline")
            ui.notify(f"{moved} link(s) moved to offline", type="positive")
            refresh()

        def set_rows(view: ui.table, rows: list[dict]) -> None:
            """Replace the full data; the browser receives only the current page."""
            table_data[view] = rows
            current = view.pagination or {}
            show_page(
                view,
                current.get("page") or 1,
                current.get("rowsPerPage") or _ROWS_PER_PAGE["value"],
            )

        row_cache: dict[str, tuple[object, tuple[str, ...], list[dict]]] = {}

        def cached_rows(name: str, key: object, lines: tuple[str, ...], builder):
            """Reuse a record table's row dicts while its lines and config last."""
            cached = row_cache.get(name)
            if cached is not None and cached[0] == key and cached[1] == lines:
                return cached[2]
            rows = builder()
            row_cache[name] = (key, lines, rows)
            return rows

        def drain_queue_results() -> None:
            """Show the outcome of finished background clipboard checks."""
            while queue_results:
                kind, payload = queue_results.pop(0)
                if kind in ("pending_line", "lines", "delete_all"):
                    dismiss_checking_toast()
                if isinstance(payload, Exception):
                    dismiss_checking_toast()
                    ui.run_javascript(_RESTORE_ROWS_JS)
                    ui.notify(
                        f"clipboard duplicate check failed: {payload}",
                        type="negative",
                    )
                    continue
                if kind == "delete_all":
                    ui.run_javascript(_RESTORE_ROWS_JS)
                    if not payload:
                        ui.notify("the clipboard is empty", type="warning")
                    else:
                        ui.notify(
                            f"{payload} link(s) removed from clipboard.txt",
                            type="positive",
                        )
                    continue
                if kind == "pending_line":
                    ui.run_javascript(_RESTORE_ROWS_JS)
                    if payload == "unsupported":
                        ui.notify(
                            "filtered: unsupported host (strict mode); left in clipboard",
                            type="warning",
                        )
                    elif payload == "expanded":
                        ui.notify(
                            "URL expanded in clipboard.txt - review the new rows",
                            type="positive",
                        )
                    else:
                        ui.notify("URLs checked and queued!", type="positive")
                    continue
                if kind == "lines":
                    ui.run_javascript(_RESTORE_ROWS_JS)
                    if isinstance(payload, tuple) and len(payload) == 3:
                        moved, skipped, expanded = payload
                        text = f"{moved} link(s) moved to queue.txt"
                        if expanded:
                            text += f"; {expanded} expanded in clipboard.txt for review"
                        if skipped:
                            text += f"; {skipped} not queued"
                        ui.notify(text, type="positive" if moved or expanded else "warning")
                    else:
                        ui.notify("URLs checked and queued!", type="positive")
                    continue
                if kind == "all":
                    moved, skipped, expanded = payload
                    ui.run_javascript(_RESTORE_ROWS_JS)
                    if not moved and not skipped and not expanded:
                        ui.notify("the clipboard is empty", type="warning")
                        continue
                    parts = [f"{moved} link(s) moved from clipboard.txt to queue.txt"]
                    if expanded:
                        parts.append(
                            f"{expanded} expanded in clipboard.txt for review"
                        )
                    if skipped:
                        parts.append(
                            f"{skipped} not queued "
                            "(duplicate, failed, parked or unsupported; unsupported "
                            "stay in clipboard)"
                        )
                    ui.notify(
                        "; ".join(parts),
                        type="positive" if moved or expanded else "warning",
                    )
                    continue
                result = payload
                done, kind_color = {
                    "queued": ("moved from clipboard.txt to queue.txt", "positive"),
                    "expanded": (
                        "URL expanded in clipboard.txt - review the new rows",
                        "positive",
                    ),
                    "already queued": ("already in queue.txt", "warning"),
                    "already downloaded": ("already in downloads.tsv", "warning"),
                    "known failed": ("not queued: already in fail.txt/offline.txt", "warning"),
                    "parked": ("saved for later: already in later.txt", "warning"),
                    "unsupported": (
                        "filtered: unsupported host (strict mode); left in clipboard",
                        "warning",
                    ),
                }.get(result, ("not in the clipboard any more", "warning"))
                if result == "unsupported":
                    ui.run_javascript(_RESTORE_ROWS_JS)
                ui.notify(done, type=kind_color)

        worker_ref: dict[str, object] = {"task": None}

        def refresh() -> None:
            nonlocal notice_seen
            drain_queue_results()
            snap = model.snapshot(paths)
            if snap.clipboard:
                start_archive_warm(paths)
            status_label.set_text("running" if snap.running else "stopped")
            paused_badge.set_visibility(snap.paused)
            planning_badge.set_visibility(snap.planning)
            stopped_row.set_visibility(not snap.running)
            stopped_label.set_text(
                "Dredge is not running - links wait in the clipboard and nothing downloads. "
                f"Press Resume to start it; queue {len(snap.queue)} + "
                f"clipboard {len(snap.clipboard)} waiting."
            )
            counts_label.set_text(
                f"lanes {sum(1 for lane in snap.lanes if lane.active)}  "
                f"clipboard {len(snap.clipboard)}  queue {len(snap.queue)}  "
                f"failed {len(snap.fail)}  "
                f"saved for later {len(snap.skip)}  offline {len(snap.offline)}"
            )
            wanted_icon = "error" if snap.clipboard else None
            if clipboard_tab.icon != wanted_icon:
                clipboard_tab.icon = wanted_icon
                clipboard_tab.update()
            archive_label.set_text(
                f"archive {snap.archive_rows:,} rows · {_size(snap.archive_bytes / 1e6)} · "
                f"newest {snap.archive_last or '?'} · pending rows {snap.fold_pending}"
            )
            run_button.set_text("Stop")
            run_button.set_icon("stop")
            run_button.set_background_color("#c10015")
            run_button.enabled = snap.running
            resumable = snap.paused or not snap.running
            pause_button.set_text("Resume" if resumable else "Pause")
            pause_button.set_icon("play_arrow" if resumable else "pause")
            pause_button.set_background_color("#1565c0" if resumable else "#f2c037")
            # Stop only applies to a running engine; Resume starts a stopped
            # one, so both header controls stay put instead of becoming Start.
            pause_button.enabled = True
            files = (
                file_signature(paths.sites),
                file_signature(paths.mirrors),
            )
            if files != knowledge_sig[0] and knowledge.reload(paths.config):
                knowledge_sig[0] = files
            current_saved = Settings.load(paths, dest_default=None, dest_flat=None)
            row_key = (files, file_signature(paths.settings))
            lane_count = max(1, min(16, int(current_saved.max_downloads or 1)))
            set_rows(lanes_table, _lane_rows(snap, settings, lane_count))
            active_lanes = any(lane.active for lane in snap.lanes)
            lanes_hint.set_text(
                "planning queue - no lanes started yet"
                if snap.planning and not active_lanes
                else "nothing downloading right now"
            )
            lanes_hint.set_visibility(not active_lanes)
            set_rows(clipboard_table, cached_rows(
                "clipboard", row_key, snap.clipboard,
                lambda: _clipboard_rows(snap.clipboard, knowledge, settings),
            ))
            set_rows(queue_table, cached_rows(
                "queue", row_key, snap.queue,
                lambda: _url_rows(snap.queue, knowledge, settings),
            ))
            set_rows(fail_table, cached_rows(
                "fail", row_key, snap.fail,
                lambda: _url_rows(snap.fail, knowledge, settings),
            ))
            set_rows(skip_table, cached_rows(
                "skip", row_key, snap.skip,
                lambda: _url_rows(snap.skip, knowledge, settings),
            ))
            set_rows(offline_table, cached_rows(
                "offline", row_key, snap.offline,
                lambda: _url_rows(snap.offline, knowledge, settings),
            ))

            live = read_live_options(paths)
            sync_switch(scan_switch, scan_links_on(paths))
            records_on = bool(current_saved.records_check)
            sync_switch(records_switch, records_on)
            sync_switch(records_clipboard_switch, records_on)
            strict_on = saved_flag(current_saved.strict_generic)
            sync_switch(strict_switch, strict_on)
            sync_switch(strict_clipboard_switch, strict_on)
            sync_switch(probe_clipboard_switch, clipboard_probe_on(paths))
            sync_select(when_select, str(live["when_done"]))
            sync_number(lanes_number, int(current_saved.max_downloads))
            sync_number(per_site_number, int(current_saved.max_per_site))
            sync_number(warn_number, int(current_saved.warn_page_listing))
            sync_number(floor_number, int(current_saved.dest_fallback_below_gb))
            sync_number(timeout_number, int(current_saved.timeout_block_minutes))
            sync_text(
                fallback_field, "dest_fallback",
                ",".join(current_saved.dest_fallback),
            )
            default_dest = current_saved.destinations.get(current_saved.default_dest)
            sync_text(
                default_dir_field, "default_dest_dir",
                str(default_dest.path) if default_dest else "",
            )
            sync_switch(
                default_layout_check,
                bool(default_dest and default_dest.layout != "flat"),
            )
            show_custom_destination(current_saved)
            site_options = site_destination_options(current_saved)
            if site_options != site_map_state.get("options"):
                syncing["value"] = True
                try:
                    value = site_add_dest.value
                    if value not in site_options:
                        value = current_saved.default_dest
                    site_add_dest.set_options(
                        {name: name for name in site_options}, value=value
                    )
                finally:
                    syncing["value"] = False
                site_map_state["options"] = site_options
            try:
                stat = paths.sites.stat()
                site_file = (stat.st_mtime_ns, stat.st_size)
            except OSError:
                site_file = None
            dest_legend = tuple(
                (
                    name,
                    str(current_saved.destinations[name].path),
                    current_saved.destinations[name].layout,
                )
                for name in site_options
                if name in current_saved.destinations
            )
            site_sig = (site_file, dest_legend)
            if site_sig != site_map_state.get("sig"):
                site_map_state["sig"] = site_sig
                site_rows_ui.refresh()
            sync_text(
                cookies_field, "cookies_browser",
                str(current_saved.cookies_browser),
            )
            mega_login_on, mega_password_on = read_mega_login(paths.mega_ini)
            sync_text(mega_login_field, "mega_login", mega_login_on)
            sync_text(mega_password_field, "mega_password", mega_password_on)
            sync_select(exhentai_choice, str(current_saved.exhentai_quality))
            sync_select(ugoira_choice, str(current_saved.ugoira_quality))
            sync_switch(
                save_gp_switch,
                str(current_saved.save_gp_peak).strip().lower()
                in ("on", "yes", "true", "1"),
            )
            sync_switch(
                check_update_switch,
                saved_flag(current_saved.check_engine_updates),
            )
            sync_switch(
                clipboard_switch,
                saved_flag(current_saved.clipboard_monitor),
            )
            if when_select.enabled != snap.running:
                when_select.enabled = snap.running
                when_select.update()
            options_hint.set_text(
                "" if snap.running else "Press Resume to start Dredge and change the run-only switches."
            )

            if snap.run:
                counts = "   ".join(
                    f"{name} {value}" for name, value in sorted((snap.run.counts or {}).items())
                )
                run_label.set_text(
                    f"{snap.run.name}   started {snap.run.started}   "
                    f"queued {snap.run.queued}   {counts}"
                    f"{'   finished' if snap.run.finished else '   running'}"
                )
                if snap.run.tail != shown["tail"]:
                    log_box.set_content(_render_log(snap.run.tail))
                    shown["tail"] = snap.run.tail

            notice = read_clipboard_notice(paths)
            if notice != notice_seen:
                notice_seen = notice
                if notice[1]:
                    ui.notify(notice[1], type="warning")

        def refresh_soon() -> None:
            """Let the local row update paint before the full snapshot runs."""
            if refresh_scheduled["value"]:
                return
            refresh_scheduled["value"] = True

            def run() -> None:
                refresh_scheduled["value"] = False
                refresh()

            ui.timer(0.05, run, once=True)

        def release_client_memory(_client=None) -> None:
            """Drop the page's rows now; collect cycles once delete() finishes."""
            flush_pending_queue()
            client_closed["value"] = True
            table_data.clear()
            tab_tables.clear()
            tables.clear()
            row_cache.clear()
            history.clear()
            search_state.clear()
            shown.clear()
            try:
                asyncio.get_running_loop().call_later(0.5, gc.collect)
            except RuntimeError:
                gc.collect()

        ui.context.client.on_delete(release_client_memory)

        worker_ref["task"] = asyncio.create_task(clipboard_queue_worker())
        refresh()
        ui.timer(_REFRESH, refresh)


def main(argv: list[str] | None = None) -> int:
    if ui is None:
        print(
            "the panel needs the optional dependency: pip install 'dredge[ui]' "
            "(or pip install nicegui)",
            file=sys.stderr,
        )
        return 1
    parser = argparse.ArgumentParser(description="Local web panel for Dredge.")
    parser.add_argument("--root", default=".", help="Dredge root (default: .)")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args(argv)

    paths = Paths.from_root(args.root)
    build(paths, port=args.port)
    ui.run(
        host="127.0.0.1",
        port=args.port,
        title="Dredge",
        reload=False,
        show=not args.no_browser,
        # Restart/Shutdown stop the server with browser sockets still open;
        # an unbounded graceful drain leaves the process hung on the port.
        timeout_graceful_shutdown=3,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
