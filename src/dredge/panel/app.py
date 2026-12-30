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
import inspect
import os
import secrets
import subprocess
import sys
import time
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

from ..config import Paths, Settings
from ..engines import Engines
from ..state import (
    archive_signature as file_signature,
)
from ..state import (
    clear_live_options,
    clipboard_probe_on,
    migrate_clipboard,
    read_clipboard_notice,
    records_check_on,
)
from ..support import start_archive_warm
from ..urls import Knowledge
from . import actions, model
from .options_page import OptionsPanel, saved_flag
from .render import (
    _ACTIONS_COLUMN,
    _BROOM_SVG,
    _EDIT_TAB_JS,
    _FOLDER_COLUMN,
    _OPEN_TOKEN,
    _PAGE_CSS,
    _REFERRER_COLUMN,
    _REFERRER_SLOT,
    _RESTORE_ROWS_JS,
    _TEXT_SLOT,
    _URL_COLUMN,
    _URL_SLOT,
    _clipboard_rows,
    _lane_rows,
    _render_log,
    _size,
    _url_rows,
)

_REFRESH = 1.0
# The selected "records per page" is a preference for this panel session, not a
# saved setting: every table starts from the last value chosen anywhere.
_ROWS_PER_PAGE = {"value": 30}
# The hard stop: pause, give the running extractors five seconds, then kill.
_STOP_TIMEOUT = 5.0
# Clipboard rows clicked one after another join one batch; the check starts
# after this quiet window with no new queued row.
_QUEUE_DEBOUNCE_SECONDS = 20.0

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
        options = OptionsPanel(paths, refresh=lambda: refresh())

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
                        on_change=lambda event: options.saved_bool_changed(
                            "records_check", event.value, restart=False
                        ),
                    ).props("dense").classes("text-xs").tooltip(
                        "Check clipboard links for duplicates in queue.txt, "
                        "fail/offline/later and downloads.tsv when queueing them; "
                        "persists across restarts."
                    )
                    strict_clipboard_switch = ui.switch(
                        "strict mode", value=bool(settings.strict_generic),
                        on_change=lambda event: options.saved_bool_changed(
                            "strict_generic", event.value, restart=False
                        ),
                    ).props("dense").classes("text-xs").tooltip(
                        "Filter unsupported hosts when queueing clipboard links; "
                        "the generic yt-dlp tier only runs on generic-sites.txt hosts."
                    )
                    probe_clipboard_switch = ui.switch(
                        "Probe mode",
                        value=clipboard_probe_on(paths),
                        on_change=lambda event: options.saved_bool_changed(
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
                options.build(ui, nicegui_run)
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

            options.sync(current_saved, snap)
            records_on = bool(current_saved.records_check)
            strict_on = saved_flag(current_saved.strict_generic)
            options.sync_switch(records_clipboard_switch, records_on)
            options.sync_switch(strict_clipboard_switch, strict_on)
            options.sync_switch(probe_clipboard_switch, clipboard_probe_on(paths))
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
