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
import hmac
import html as html_lib
import os
import re
import secrets
import subprocess
import sys
import threading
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

from ..config import WHEN_DONE_ACTIONS, WHEN_DONE_LABELS, Paths, Settings, save_setting
from ..engines import Engines
from ..sites import MirrorTable, SiteRule, load_rules
from ..state import (
    clear_live_options,
    migrate_clipboard,
    read_clipboard_notice,
    read_live_options,
    scan_links_on,
    set_live_option,
)
from ..urls import Knowledge
from . import actions, model

_REFRESH = 1.0
# The selected "records per page" is a preference for this panel session, not a
# saved setting: every table starts from the last value chosen anywhere.
_ROWS_PER_PAGE = {"value": 30}
# The hard stop: pause, give the running extractors five seconds, then kill.
_STOP_TIMEOUT = 5.0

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

# The scanned-link referrer is always a full URL, so no scheme repair is
# needed here; it is only a convenience link to the post the link came from.
_REFERRER_SLOT = """
<q-td :props="props" :title="props.value">
  <a v-if="props.value"
     :href="props.value"
     target="_blank" rel="noopener noreferrer"
     style="text-decoration:none" class="text-blue-4">{{ props.value }}</a>
</q-td>
"""

_PAGE_CSS = """
<style>
  .nicegui-content {
    max-width: 1500px; width: 100%; margin: 0 auto; padding: 6px 32px; gap: 6px;
  }
  .nicegui-header {
    max-width: 1500px; margin: 0 auto;
    padding-left: 32px !important; padding-right: 32px !important;
  }
  /* Fixed layout so the percentages below are honoured and the table always
     fits the page; long URLs and file names wrap instead of scrolling. */
  .q-table { table-layout: fixed; width: 100%; }
  .q-table--dense .q-table tbody tr { height: 20px !important; }
  .q-table tbody td {
    height: 20px !important; padding: 0 6px; font-size: 11px;
    line-height: 1.1; white-space: normal; overflow-wrap: anywhere;
    border-bottom: 0;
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
  .q-table thead th { padding: 2px 8px; font-size: 11px; }
  .q-tab { min-height: 34px; }
  .clipboard-alert .q-icon { color: #ff5252 !important; }
  .q-btn.btn-delete,
  .q-btn.btn-delete .q-btn__content,
  .q-btn.btn-delete .q-icon { color: #ff5252 !important; }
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
  .tbl-skip th:nth-child(1), .tbl-offline th:nth-child(1) { width: 64%; }
  .tbl-queue th:nth-child(2), .tbl-fail th:nth-child(2),
  .tbl-skip th:nth-child(2), .tbl-offline th:nth-child(2) { width: 14%; }
  .tbl-queue th:nth-child(3), .tbl-fail th:nth-child(3),
  .tbl-skip th:nth-child(3), .tbl-offline th:nth-child(3) { width: 22%; }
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
  .tbl-history th:nth-child(1) { width: 11%; }
  .tbl-history th:nth-child(2) { width: 48%; }
  .tbl-history th:nth-child(3) { width: 32%; }
  .tbl-history th:nth-child(4) { width: 9%; }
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


def _lane_rows(snap: model.Snapshot, settings: Settings, lane_count: int) -> list[dict]:
    """One row per configured lane; an idle lane is an empty row, not hidden."""
    by_slot = {lane.slot: lane for lane in snap.lanes}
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


def build(paths: Paths) -> None:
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
    knowledge = Knowledge(
        rules=load_rules(str(paths.sites)),
        global_rule=SiteRule(host="*"),
        mirrors=MirrorTable(),
    )
    lane_count = max(1, min(16, int(settings.max_downloads or 1)))
    engines = Engines.discover(settings)

    @ui.page("/")
    def index() -> None:
        ui.dark_mode(True)
        ui.add_head_html(_PAGE_CSS)
        shown: dict[str, object] = {"tail": ()}
        notice_seen = read_clipboard_notice(paths)
        refresh_scheduled = {"value": False}

        async def edit_records(action):
            """Run a queue removal without making the user pause Dredge.

            The pass notices ``state/paused`` within one loop tick, writes the
            queue once and then leaves the record files alone for the rest of
            the pass. Wait for that freeze, apply the edit, and resume only when
            this helper was the one that paused. Record-file edits (fail, skip,
            offline) do not come here: they use the writer lock and are safe
            live.
            """
            if not model.running(paths) or paths.paused.exists():
                return action()
            actions.set_paused(paths, True)
            try:
                await asyncio.sleep(1.5)
                return action()
            finally:
                actions.set_paused(paths, False)

        async def handle_row(tab: str, args, key: str) -> None:
            row = args[0] if isinstance(args, (list, tuple)) else args
            url = (row or {}).get("url") or ""
            line = (row or {}).get("line") or url
            if not url:
                ui.notify("this row has no URL", type="warning")
                return
            drop_row = False
            try:
                if tab == "clipboard" and key == "queue":
                    result = actions.queue_clipboard(paths, line)
                    drop_row = result == "queued"
                    done, kind = {
                        "queued": ("moved from clipboard.txt to queue.txt", "positive"),
                        "already queued": ("already in queue.txt", "warning"),
                    }.get(result, ("not in the clipboard any more", "warning"))
                elif key == "delete":
                    if tab == "clipboard":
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
                    done, kind = ("moved to skip", "positive") if moved else ("not found", "warning")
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
                ui.notify(str(exc), type="negative")
                return
            # Lanes are live rows, not queue records: deleting the queued line
            # does not stop the running lane, so leave its row alone until the
            # lane ends. Every list tab removes the row locally.
            if drop_row and tab != "lanes":
                view = tab_tables.get(tab)
                if view is not None:
                    remove_table_line(view, line)
            ui.notify(done, type=kind)
            if tab == "lanes":
                refresh()
            else:
                refresh_soon()

        def clipboard_all(key: str) -> None:
            """Queue or drop every staged line (the Clipboard tab's all buttons)."""
            if key == "queue":
                moved, skipped = actions.queue_all_clipboard(paths)
                if not moved and not skipped:
                    ui.notify("the clipboard is empty", type="warning")
                    refresh_soon()
                    return
                text = f"{moved} link(s) moved from clipboard.txt to queue.txt"
                if skipped:
                    text += f"; {skipped} duplicate(s) skipped"
                ui.notify(text, type="positive" if moved else "warning")
            else:
                moved = actions.delete_all_clipboard(paths)
                if not moved:
                    ui.notify("the clipboard is empty", type="warning")
                else:
                    ui.notify(
                        f"{moved} link(s) removed from clipboard.txt", type="positive"
                    )
            clear_table(clipboard_table)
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
            total = len(data)
            size = max(1, int(rows_per_page or _ROWS_PER_PAGE["value"]))
            pages = max(1, (total + size - 1) // size)
            page = max(1, min(int(page or 1), pages))
            start = (page - 1) * size
            chunk = data[start:start + size]
            wanted = {
                **(view.pagination or {}),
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
            if buttons:
                with view.add_slot("body-cell-actions"), view.cell("actions"), ui.row().classes(
                    "gap-0 flex-nowrap"
                ):
                    for action_key, label, icon in buttons:
                        # Clipboard edits get a browser-side optimistic hide:
                        # the server round-trip can take a tick, and the row
                        # should leave the list at once. A failed action is
                        # restored by the deferred refresh.
                        js = "() => emit(props.row)"
                        if tab != "lanes":
                            # Every list-tab action removes or moves this row.
                            # Paint that at once; the deferred refresh confirms
                            # (or restores it if the action changed nothing).
                            js = (
                                "(e) => { emit(props.row);"
                                " const tr = e?.target?.closest('tr');"
                                " if (tr) tr.style.display = 'none'; }"
                            )
                        button = ui.button(label, icon=icon).props(
                            "dense flat size=sm no-caps"
                        )
                        if action_key == "delete":
                            button.classes("btn-delete")
                        button.on(
                            "click",
                            js_handler=js,
                            handler=lambda event, k=action_key: handle_row(tab, event.args, k),
                        )
            return view

        with ui.header().classes("items-center gap-3 px-3 py-1"):
            ui.label("Dredge").classes("text-base font-bold")
            status_label = ui.label("").classes("text-xs")
            paused_badge = ui.label("PAUSED").classes("text-xs font-bold text-amber-300")
            pause_button = ui.button("Pause", icon="pause", on_click=lambda: pause_or_resume())
            ui.space()
            counts_label = ui.label("").classes("text-xs opacity-70")
            run_button = ui.button("Start", icon="play_arrow", on_click=lambda: run_click())
            ui.button(
                "Shutdown", icon="power_off",
                on_click=lambda: shutdown_dialog.open(),
            ).props("color=black text-color=white no-caps")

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
            skip_tab = ui.tab("Skipped")
            offline_tab = ui.tab("Offline")
            history_tab = ui.tab("History")
            options_tab = ui.tab("Options")

        with ui.tab_panels(tabs, value=clipboard_tab).classes("w-full"):
            with ui.tab_panel(clipboard_tab).classes("p-0"):
                with ui.row().classes("w-full justify-end items-center gap-2 px-2 py-1"):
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
                    buttons=[("queue", "queue", "playlist_add"),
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
                    buttons=[("delete", "delete", "delete"), ("skip", "skip", "block")],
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
                queue_table = table(
                    [_URL_COLUMN, _FOLDER_COLUMN, _ACTIONS_COLUMN], key="url", tab="queue",
                    buttons=[("skip", "skip", "block"), ("delete", "delete", "delete")],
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
                        "skip all", icon="block",
                        on_click=lambda: fail_all("skip"),
                    ).props("dense flat size=sm no-caps")
                    ui.button(
                        "delete all", icon="delete_sweep",
                        on_click=lambda: fail_all("delete"),
                    ).props("dense flat size=sm no-caps").classes("btn-delete")
                fail_table = table(
                    [_URL_COLUMN, _FOLDER_COLUMN, _ACTIONS_COLUMN], key="url", tab="fail",
                    buttons=[("retry", "retry", "refresh"), ("skip", "skip", "block"),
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
                    [_URL_COLUMN, _FOLDER_COLUMN, _ACTIONS_COLUMN], key="url", tab="skip",
                    buttons=[("retry", "retry", "refresh"), ("delete", "delete", "delete")],
                )
            with ui.tab_panel(offline_tab).classes("p-0"):
                offline_table = table(
                    [_URL_COLUMN, _FOLDER_COLUMN, _ACTIONS_COLUMN], key="url", tab="offline",
                    buttons=[("retry", "retry", "refresh"),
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
                        {"name": "names", "label": "files", "field": "names", "align": "left"},
                        {"name": "folder", "label": "folder", "field": "folder", "align": "left"},
                    ],
                    key="url", tab="history", buttons=[], per_page=0, pager=False,
                )
            with ui.tab_panel(options_tab).classes("p-0"):
                live = read_live_options(paths)
                syncing = {"value": False}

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

                with ui.column().classes("w-full gap-1 p-4"):
                    ui.label("Options").classes("text-base font-bold")
                    ui.label(
                        "Scanning is saved. The run-only switches apply to the running "
                        "Dredge and reset when it restarts."
                    ).classes("text-xs opacity-60 pb-2")
                    records_switch = add_option(
                        "Records check",
                        "Skip anything already downloaded, failed or skipped. "
                        "Applies to the next pass.",
                        bool(live["records_check"]), "records_check",
                    )
                    scan_switch = add_option(
                        "Scan downloaded URL for more links",
                        "Reads the .description/JSON sidecars every download writes, "
                        "stages their links in clipboard.txt, then recycles them.",
                        scan_links_on(paths), "scan_links",
                    )
                    strict_switch = add_option(
                        "Strict mode",
                        "The generic yt-dlp tier only runs on hosts in "
                        "generic-sites.txt. Applies to the next pass.",
                        bool(live["strict_mode"]), "strict_mode",
                    )
                    when_select = add_choice(
                        "When done:",
                        "What this run does when the queue is empty or no destination "
                        "drive has room: nothing, close Dredge and this panel, sleep, "
                        "or shut the PC down. This run only.",
                        str(live["when_done"]), "when_done",
                    )
                    options_hint = ui.label("").classes(
                        "text-xs text-amber-3 pt-2"
                    )

        history: dict[str, object] = {"rows": [], "page": 0, "ready": False, "shown": False}

        def load_history() -> None:
            history["rows"] = model.load_archive(paths)
            history["ready"] = True

        threading.Thread(target=load_history, daemon=True).start()

        def history_page(step: int) -> None:
            history["page"] = int(history["page"]) + step
            history_slice()

        def history_search_changed(_event=None) -> None:
            history["page"] = 0
            history_slice()

        def history_slice() -> None:
            rows = history["rows"] or []
            query = (history_search.value or "").strip().lower()
            if query:
                filtered = [line for line in rows if query in line.lower()]
            else:
                filtered = rows
            per_page = 30
            pages = max(1, (len(filtered) + per_page - 1) // per_page)
            page = max(0, min(int(history["page"]), pages - 1))
            history["page"] = page
            chunk = filtered[page * per_page:(page + 1) * per_page]
            history_table.rows = []
            for line in chunk:
                row = model.archive_fields(line)
                history_table.rows.append(
                    {"time": row[0], "url": row[1], "names": row[2], "folder": row[4]}
                )
            history_table.update()
            history_status.set_text(
                f"{len(filtered):,} of {len(rows):,} rows · page {page + 1}/{pages}"
            )
            history_prev.enabled = page > 0
            history_next.enabled = page + 1 < pages

        with ui.dialog() as close_dialog, ui.card().classes("bg-grey-9"):
            ui.label("Close Dredge?").classes("text-sm font-bold")
            ui.label(
                "It pauses, waits up to five seconds for the running extractors, then kills "
                "the process. Anything half-downloaded resumes next time."
            ).classes("text-xs max-w-sm")
            with ui.row().classes("w-full justify-end"):
                ui.button("Cancel", on_click=close_dialog.close).props("flat")
                ui.button("Close Dredge", on_click=lambda: close_engine()).props("color=negative")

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

        with ui.dialog() as shutdown_dialog, ui.card().classes("bg-grey-9"):
            ui.label("Shut down the web interface?").classes(
                "text-sm font-bold text-white"
            )
            ui.label(
                "The web interface will shut down. Dredge keeps running; "
                "restart the interface by running start-panel.py again."
            ).classes("text-xs max-w-sm text-grey-3")
            with ui.row().classes("w-full justify-end"):
                ui.button("Cancel", on_click=shutdown_dialog.close).props("flat")
                ui.button("Shutdown", on_click=shutdown_panel).props("color=negative")

        def toggle_pause() -> None:
            actions.set_paused(paths, not paths.paused.exists())
            ui.notify("paused" if paths.paused.exists() else "resumed")
            refresh()

        async def pause_or_resume() -> None:
            """Resume also brings the engine up when it is not running."""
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

        async def run_click() -> None:
            if model.running(paths):
                close_dialog.open()
                return
            await start()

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

        def refresh() -> None:
            nonlocal notice_seen
            snap = model.snapshot(paths)
            status_label.set_text("running" if snap.running else "stopped")
            paused_badge.set_visibility(snap.paused)
            stopped_row.set_visibility(not snap.running)
            stopped_label.set_text(
                "Dredge is not running - links wait in the clipboard and nothing downloads. "
                f"Start it here; queue {len(snap.queue)} + clipboard {len(snap.clipboard)} waiting."
            )
            counts_label.set_text(
                f"lanes {sum(1 for lane in snap.lanes if lane.active)}  "
                f"clipboard {len(snap.clipboard)}  queue {len(snap.queue)}  "
                f"failed {len(snap.fail)}  "
                f"skipped {len(snap.skip)}  offline {len(snap.offline)}"
            )
            wanted_icon = "error" if snap.clipboard else None
            if clipboard_tab.icon != wanted_icon:
                clipboard_tab.icon = wanted_icon
                clipboard_tab.update()
            archive_label.set_text(
                f"archive {snap.archive_rows:,} rows · {_size(snap.archive_bytes / 1e6)} · "
                f"newest {snap.archive_last or '?'} · pending rows {snap.fold_pending}"
            )
            if snap.running:
                run_button.set_text("Close")
                run_button.set_icon("power_settings_new")
                run_button.set_background_color("#c10015")
            else:
                run_button.set_text("Start")
                run_button.set_icon("power_settings_new")
                run_button.set_background_color("#21ba45")
            run_button.enabled = True
            pause_button.set_text("Resume" if snap.paused else "Pause")
            pause_button.set_icon("play_arrow" if snap.paused else "pause")
            pause_button.set_background_color("#1565c0" if snap.paused else "#f2c037")
            # Pausing a stopped engine means nothing; the Start button owns that.
            pause_button.enabled = snap.running
            set_rows(lanes_table, _lane_rows(snap, settings, lane_count))
            lanes_hint.set_visibility(not any(lane.active for lane in snap.lanes))
            set_rows(clipboard_table, _clipboard_rows(snap.clipboard, knowledge, settings))
            set_rows(queue_table, _url_rows(snap.queue, knowledge, settings))
            set_rows(fail_table, _url_rows(snap.fail, knowledge, settings))
            set_rows(skip_table, _url_rows(snap.skip, knowledge, settings))
            set_rows(offline_table, _url_rows(snap.offline, knowledge, settings))

            live = read_live_options(paths)
            sync_switch(scan_switch, scan_links_on(paths))
            sync_switch(records_switch, bool(live["records_check"]))
            sync_switch(strict_switch, bool(live["strict_mode"]))
            sync_select(when_select, str(live["when_done"]))
            for switch in (records_switch, strict_switch):
                if switch.enabled != snap.running:
                    switch.enabled = snap.running
                    switch.update()
            if when_select.enabled != snap.running:
                when_select.enabled = snap.running
                when_select.update()
            options_hint.set_text(
                "" if snap.running else "Start Dredge to change the run-only switches."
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

            if history["ready"] and not history["shown"]:
                history_slice()
                history["shown"] = True

        def refresh_soon() -> None:
            """Let the local row update paint before the full snapshot runs."""
            if refresh_scheduled["value"]:
                return
            refresh_scheduled["value"] = True

            def run() -> None:
                refresh_scheduled["value"] = False
                refresh()

            ui.timer(0.05, run, once=True)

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
    build(paths)
    ui.run(
        host="127.0.0.1",
        port=args.port,
        title="Dredge",
        reload=False,
        show=not args.no_browser,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
