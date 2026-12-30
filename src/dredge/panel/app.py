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
from .clipboard_queue import ClipboardQueue
from .history_page import HistorySearchPanel
from .options_page import OptionsPanel, saved_flag
from .render import (
    _ACTIONS_COLUMN,
    _BROOM_SVG,
    _EDIT_TAB_JS,
    _FOLDER_COLUMN,
    _OPEN_TOKEN,
    _PAGE_CSS,
    _REFERRER_COLUMN,
    _RESTORE_ROWS_JS,
    _URL_COLUMN,
    _clipboard_rows,
    _lane_rows,
    _render_log,
    _size,
    _url_rows,
)
from .tables import TableManager

_REFRESH = 1.0
# The hard stop: pause, give the running extractors five seconds, then kill.
_STOP_TIMEOUT = 5.0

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
        clipboard_queue = ClipboardQueue(paths, ui, nicegui_run)
        options = OptionsPanel(paths, refresh=lambda: refresh())
        history_panel = HistorySearchPanel(paths, nicegui_run)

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
                clipboard_queue.queue_line(line)
                return
            drop_row = False
            try:
                if key == "delete":
                    if tab == "clipboard":
                        clipboard_queue.drop_pending(line)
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
                    view = table_mgr.view_for(tab)
                    if view is not None:
                        table_mgr.remove_line(view, line)
                else:
                    ui.run_javascript(_RESTORE_ROWS_JS)
            ui.notify(done, type=kind)
            if tab == "lanes":
                refresh()
            else:
                refresh_soon()

        table_mgr = TableManager(ui, handle_row)

        def clipboard_sort() -> None:
            """Sort clipboard.txt alphabetically (writer lock keeps new adds)."""
            count = actions.sort_clipboard(paths)
            if not count:
                ui.notify("the clipboard is empty", type="warning")
            else:
                ui.notify(f"{count} link(s) sorted in clipboard.txt", type="positive")
            table_mgr.clear_table(clipboard_table)
            refresh_soon()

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
            table_mgr.clear_table(fail_table)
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
            table_mgr.clear_table(skip_table)
            refresh_soon()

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
                        on_click=lambda: clipboard_queue.all_action("queue"),
                    ).props("dense flat size=sm no-caps")
                    ui.button(
                        "delete all", icon="delete_sweep",
                        on_click=lambda: clipboard_queue.all_action("delete"),
                    ).props("dense flat size=sm no-caps").classes("btn-delete")
                clipboard_table = table_mgr.table(
                    [_URL_COLUMN, _FOLDER_COLUMN, _REFERRER_COLUMN, _ACTIONS_COLUMN],
                    key="line", tab="clipboard",
                    buttons=[("edit", "edit", "edit"),
                             ("queue", "queue", "playlist_add"),
                             ("delete", "delete", "delete")],
                )
            with ui.tab_panel(lanes_tab).classes("p-0"):
                lanes_table = table_mgr.table(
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
                queue_table = table_mgr.table(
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
                fail_table = table_mgr.table(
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
                skip_table = table_mgr.table(
                    [_URL_COLUMN, _FOLDER_COLUMN, _ACTIONS_COLUMN], key="line", tab="skip",
                    buttons=[("edit", "edit", "edit"), ("retry", "retry", "refresh"),
                             ("done", "mark as done", "thumb_up"),
                             ("delete", "delete", "delete")],
                )
            with ui.tab_panel(offline_tab).classes("p-0"):
                offline_table = table_mgr.table(
                    [_URL_COLUMN, _FOLDER_COLUMN, _ACTIONS_COLUMN], key="line", tab="offline",
                    buttons=[("retry", "retry", "refresh"),
                             ("done", "mark as done", "thumb_up"),
                             ("delete", "delete", "delete")],
                )
            with ui.tab_panel(history_tab).classes("p-0"):
                history_panel.build_history(ui, table_mgr)
            with ui.tab_panel(search_tab).classes("p-0"):
                history_panel.build_search(ui, table_mgr)
            with ui.tab_panel(options_tab).classes("p-0"):
                options.build(ui, nicegui_run)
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
        history_panel.bind_tabs(tabs, history_tab)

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

        worker_ref: dict[str, object] = {"task": None}

        def refresh() -> None:
            nonlocal notice_seen
            clipboard_queue.drain_results()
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
            table_mgr.set_rows(lanes_table, _lane_rows(snap, settings, lane_count))
            active_lanes = any(lane.active for lane in snap.lanes)
            lanes_hint.set_text(
                "planning queue - no lanes started yet"
                if snap.planning and not active_lanes
                else "nothing downloading right now"
            )
            lanes_hint.set_visibility(not active_lanes)
            table_mgr.set_rows(clipboard_table, table_mgr.cached_rows(
                "clipboard", row_key, snap.clipboard,
                lambda: _clipboard_rows(snap.clipboard, knowledge, settings),
            ))
            table_mgr.set_rows(queue_table, table_mgr.cached_rows(
                "queue", row_key, snap.queue,
                lambda: _url_rows(snap.queue, knowledge, settings),
            ))
            table_mgr.set_rows(fail_table, table_mgr.cached_rows(
                "fail", row_key, snap.fail,
                lambda: _url_rows(snap.fail, knowledge, settings),
            ))
            table_mgr.set_rows(skip_table, table_mgr.cached_rows(
                "skip", row_key, snap.skip,
                lambda: _url_rows(snap.skip, knowledge, settings),
            ))
            table_mgr.set_rows(offline_table, table_mgr.cached_rows(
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
            clipboard_queue.release()
            table_mgr.clear()
            history_panel.clear()
            shown.clear()
            try:
                asyncio.get_running_loop().call_later(0.5, gc.collect)
            except RuntimeError:
                gc.collect()

        ui.context.client.on_delete(release_client_memory)

        worker_ref["task"] = asyncio.create_task(clipboard_queue.worker())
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
