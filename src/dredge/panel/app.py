"""A local web panel for a running Dredge (NiceGUI front-end).

The page is a thin renderer over :mod:`dredge.panel.model` and
:mod:`dredge.panel.actions`; every control writes the same file the console menu
does. It binds 127.0.0.1 only.

Layout: lanes first (each row is the URL a lane took), then the record lists as
tabs. Every URL is a link; every row carries the buttons its list allows.
"""

from __future__ import annotations

import argparse
import html as html_lib
import re
import sys

try:
    from nicegui import run as nicegui_run
    from nicegui import ui
except ImportError:  # pragma: no cover - only when the optional extra is absent
    ui = None  # type: ignore[assignment]
    nicegui_run = None  # type: ignore[assignment]

from ..config import Paths, Settings
from ..sites import MirrorTable, SiteRule, load_rules
from ..urls import Knowledge
from . import actions, model

_REFRESH = 1.0
# The hard stop: pause, give the running extractors five seconds, then kill.
_STOP_TIMEOUT = 5.0

# A clickable URL cell. Vue renders one of these per row, so the href is the
# row's own field; nothing is built (or sent) per row from Python.
_URL_SLOT = """
<q-td :props="props" style="max-width: 760px" :title="props.value">
  <a v-if="props.value" :href="props.value" target="_blank" rel="noopener noreferrer"
     style="text-decoration:none" class="text-blue-4">{{ props.value }}</a>
</q-td>
"""

_PAGE_CSS = """
<style>
  .nicegui-content { padding: 6px; gap: 6px; }
  .q-table tbody td { padding: 1px 8px; font-size: 12px; white-space: nowrap; }
  .q-table thead th { padding: 2px 8px; font-size: 11px; }
  .q-tab { min-height: 34px; }
</style>
"""

_URL_COLUMN = {"name": "url", "label": "URL", "field": "url", "align": "left"}
_FOLDER_COLUMN = {"name": "folder", "label": "folder", "field": "folder", "align": "left"}
_ACTIONS_COLUMN = {"name": "actions", "label": "", "field": "actions", "align": "right"}

_URL_TOKEN = re.compile(r"https?://[^\s<>\"']+")


def _render_log(lines: tuple[str, ...] | list[str],
                warnings: tuple[str, ...] | list[str] = ()) -> str:
    """Run-log lines as escaped HTML with the URLs as real links.

    ``warnings`` (the reconstructed "host: its links wait until HH:MM" lines) are
    rendered first, in amber, because that is the answer to "why is nothing
    downloading while Resume is on?".
    """
    rendered: list[str] = [
        f'<span class="text-amber-3 font-bold">{html_lib.escape(warning)}</span>'
        for warning in warnings
    ]
    for line in lines:
        parts: list[str] = []
        last = 0
        for match in _URL_TOKEN.finditer(line):
            parts.append(html_lib.escape(line[last:match.start()]))
            url = match.group(0)
            parts.append(
                f'<a href="{html_lib.escape(url)}" target="_blank" '
                f'rel="noopener noreferrer" class="text-blue-4">{html_lib.escape(url)}</a>'
            )
            last = match.end()
        parts.append(html_lib.escape(line[last:]))
        rendered.append("".join(parts))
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
            progress = f"{lane.percent:.0f}%  {_size(lane.done / 1e6)} / {_size(lane.total / 1e6)}"
        elif lane.done:
            progress = _size(lane.done / 1e6)
        else:
            progress = ""
        rows.append({
            "slot": lane.slot,
            "url": lane.url,
            "folder": model.destination_name(lane.dest, settings),
            "engine": lane.engine,
            "progress": progress,
            "speed": _speed(lane.speed),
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


def build(paths: Paths) -> None:
    """Define the page; ``ui.run`` is the caller's job (:func:`main`)."""

    settings = Settings.load(paths, dest_default=None, dest_flat=None)
    knowledge = Knowledge(
        rules=load_rules(str(paths.sites)),
        global_rule=SiteRule(host="*"),
        mirrors=MirrorTable(),
    )
    lane_count = max(1, min(16, int(settings.max_downloads or 1)))

    @ui.page("/")
    def index() -> None:
        ui.dark_mode(True)
        ui.add_head_html(_PAGE_CSS)
        shown: dict[str, object] = {"tail": ()}

        def handle_row(tab: str, args, key: str) -> None:
            row = args[0] if isinstance(args, (list, tuple)) else args
            url = (row or {}).get("url") or ""
            line = (row or {}).get("line") or url
            if not url:
                ui.notify("this row has no URL", type="warning")
                return
            try:
                if key == "delete":
                    source = {
                        "lanes": paths.queue, "queue": paths.queue,
                        "fail": paths.fail, "skip": paths.skip,
                    }.get(tab)
                    removed = bool(source) and actions.delete_line(paths, source, line)
                    done, kind = ("removed", "positive") if removed else (
                        "not in that list any more", "warning"
                    )
                elif key == "skip":
                    moved = actions.skip_one(paths, line)
                    done, kind = ("moved to skip", "positive") if moved else ("not found", "warning")
                else:  # retry
                    source = {
                        "fail": paths.fail, "skip": paths.skip, "offline": paths.offline,
                    }.get(tab)
                    moved = bool(source) and actions.retry_line(paths, source, line)
                    done, kind = ("back in the queue", "positive") if moved else (
                        "not found", "warning"
                    )
            except actions.PanelError as exc:
                ui.notify(str(exc), type="negative")
                return
            ui.notify(done, type=kind)
            refresh()

        def table(columns: list[dict], *, key: str, tab: str,
                  buttons: list[tuple[str, str, str]], per_page: int = 50) -> ui.table:
            view = ui.table(
                columns=columns, rows=[], row_key=key,
                pagination={"rowsPerPage": per_page},
            ).props("dense flat").classes("w-full")
            if any(column["name"] == "url" for column in columns):
                view.add_slot("body-cell-url", _URL_SLOT)
            with view.add_slot("body-cell-actions"), view.cell("actions"), ui.row().classes(
                "gap-0 flex-nowrap"
            ):
                for action_key, label, icon in buttons:
                    ui.button(label, icon=icon).props(
                        "dense flat size=sm no-caps"
                    ).on(
                        "click",
                        js_handler="() => emit(props.row)",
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

        with ui.row().classes(
            "w-full items-center gap-2 rounded bg-red-100 px-3 py-1 text-red-900"
        ) as stopped_row:
            ui.icon("warning", size="sm")
            stopped_label = ui.label("").classes("text-xs")
        archive_label = ui.label("").classes("text-[11px] opacity-60")

        with ui.tabs().classes("w-full") as tabs:
            lanes_tab = ui.tab("Lanes")
            queue_tab = ui.tab("Queue")
            fail_tab = ui.tab("Failed")
            skip_tab = ui.tab("Skipped")
            offline_tab = ui.tab("Offline")
            history_tab = ui.tab("History")

        with ui.tab_panels(tabs, value=lanes_tab).classes("w-full"):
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
                fail_table = table(
                    [_URL_COLUMN, _FOLDER_COLUMN, _ACTIONS_COLUMN], key="url", tab="fail",
                    buttons=[("retry", "retry", "refresh"), ("skip", "skip", "block"),
                             ("delete", "delete", "delete")],
                )
            with ui.tab_panel(skip_tab).classes("p-0"):
                skip_table = table(
                    [_URL_COLUMN, _FOLDER_COLUMN, _ACTIONS_COLUMN], key="url", tab="skip",
                    buttons=[("retry", "retry", "refresh"), ("delete", "delete", "delete")],
                )
            with ui.tab_panel(offline_tab).classes("p-0"):
                offline_table = table(
                    [_URL_COLUMN, _FOLDER_COLUMN, _ACTIONS_COLUMN], key="url", tab="offline",
                    buttons=[("retry", "retry", "refresh")],
                )
            with ui.tab_panel(history_tab).classes("p-0"):
                ui.label("The archive view (downloads.tsv) comes later.").classes("text-xs p-3")

        with ui.dialog() as close_dialog, ui.card().classes("bg-grey-9"):
            ui.label("Close Dredge?").classes("text-sm font-bold")
            ui.label(
                "It pauses, waits up to five seconds for the running extractors, then kills "
                "the process. Anything half-downloaded resumes next time."
            ).classes("text-xs max-w-sm")
            with ui.row().classes("w-full justify-end"):
                ui.button("Cancel", on_click=close_dialog.close).props("flat")
                ui.button("Close Dredge", on_click=lambda: close_engine()).props("color=negative")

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
            note.dismiss()
            ui.notify(result, type="positive")
            refresh()

        def set_rows(view: ui.table, rows: list[dict]) -> None:
            if view.rows != rows:
                view.rows = rows
                view.update()

        def refresh() -> None:
            snap = model.snapshot(paths, quota_minutes=settings.quota_block_minutes)
            status_label.set_text("running" if snap.running else "stopped")
            paused_badge.set_visibility(snap.paused)
            stopped_row.set_visibility(not snap.running)
            stopped_label.set_text(
                "Dredge is not running - links wait in the inbox and nothing downloads. "
                f"Start it here; queue {len(snap.queue)} + inbox {len(snap.inbox)} waiting."
            )
            counts_label.set_text(
                f"lanes {sum(1 for lane in snap.lanes if lane.active)}  "
                f"queue {len(snap.queue)}  failed {len(snap.fail)}  "
                f"skipped {len(snap.skip)}  offline {len(snap.offline)}"
            )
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
            set_rows(lanes_table, _lane_rows(snap, settings, lane_count))
            lanes_hint.set_visibility(not any(lane.active for lane in snap.lanes))
            set_rows(queue_table, _url_rows(snap.queue, knowledge, settings))
            set_rows(fail_table, _url_rows(snap.fail, knowledge, settings))
            set_rows(skip_table, _url_rows(snap.skip, knowledge, settings))
            set_rows(offline_table, _url_rows(snap.offline, knowledge, settings))

            if snap.run:
                counts = "   ".join(
                    f"{name} {value}" for name, value in sorted((snap.run.counts or {}).items())
                )
                run_label.set_text(
                    f"{snap.run.name}   started {snap.run.started}   "
                    f"queued {snap.run.queued}   {counts}"
                    f"{'   finished' if snap.run.finished else '   running'}"
                )
                if (snap.run.tail, snap.run.waits) != shown["tail"]:
                    log_box.set_content(_render_log(snap.run.tail, snap.run.waits))
                    shown["tail"] = (snap.run.tail, snap.run.waits)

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
