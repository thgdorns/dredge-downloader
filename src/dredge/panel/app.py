"""A local web panel for a running Dredge (NiceGUI front-end).

The page is a thin renderer over :mod:`dredge.panel.model` and
:mod:`dredge.panel.actions`; every control writes the same file the console menu
does. It binds 127.0.0.1 only and never starts a second Dredge: the engine keeps
the lock and the panel just watches its files.
"""

from __future__ import annotations

import argparse
import json
import sys

try:
    from nicegui import ui
except ImportError:  # pragma: no cover - only when the optional extra is absent
    ui = None  # type: ignore[assignment]

from ..config import Paths
from . import actions, model

_REFRESH = 1.0


def _size(mb: float) -> str:
    if mb >= 1024:
        return f"{mb / 1024:.2f} GB"
    return f"{mb:.1f} MB"


def _speed(bytes_per_second: float) -> str:
    if bytes_per_second <= 0:
        return ""
    value = bytes_per_second / 1024 / 1024
    return f"{value:.2f} MB/s" if value >= 1 else f"{bytes_per_second / 1024:.0f} KB/s"


def _lanes_rows(snap: model.Snapshot) -> list[dict]:
    rows = []
    for lane in snap.lanes:
        parts: list[str] = []
        if lane.total:
            parts.append(
                f"{lane.percent:.0f}%  {_size(lane.done / 1e6)} / {_size(lane.total / 1e6)}"
            )
        elif lane.done:
            parts.append(_size(lane.done / 1e6))
        speed = _speed(lane.speed)
        if speed:
            parts.append(speed)
        rows.append({
            "slot": lane.slot,
            "engine": lane.engine,
            "progress": "  ".join(parts),
            "target": lane.target,
            "verdict": lane.verdict,
        })
    return rows


def build(paths: Paths) -> None:
    """Define the page; ``ui.run`` is the caller's job (:func:`main`)."""

    @ui.page("/")
    def index() -> None:
        shown: dict[str, object] = {"tail": ()}

        with ui.header().classes("items-center gap-4"):
            ui.label("Dredge").classes("text-lg font-bold")
            status = ui.label("").classes("text-sm")
            paused_badge = ui.label("").classes("text-sm font-bold text-amber-300")
            ui.space()
            totals = ui.label("").classes("text-sm")
        with ui.row().classes(
            "w-full items-center gap-2 rounded bg-red-100 px-3 py-2 text-red-900"
        ) as stopped_row:
            ui.icon("warning")
            stopped_label = ui.label("").classes("text-sm")
        archive_label = ui.label("").classes("text-xs text-gray-500")

        with ui.row().classes("w-full items-start gap-4"):
            with ui.card().classes("flex-1"):
                ui.label("Add links").classes("font-bold")
                inbox = ui.textarea(
                    placeholder="one URL per line - they enter through the clipboard inbox"
                ).classes("w-full font-mono").props("rows=4")

                def submit() -> None:
                    added = actions.add_links(paths, inbox.value or "")
                    if added:
                        inbox.value = ""
                        ui.notify(f"{added} link(s) queued", type="positive")
                        refresh()
                    else:
                        ui.notify("no http(s) URL in the box", type="warning")

                with ui.row().classes("gap-2"):
                    ui.button("Queue", on_click=submit).props("unelevated")
                    pause_button = ui.button("Pause", on_click=lambda: toggle_pause())

                def toggle_pause() -> None:
                    actions.set_paused(paths, not paths.paused.exists())
                    ui.notify("paused" if paths.paused.exists() else "resumed")
                    refresh()

            with ui.card().classes("flex-1"):
                ui.label("Records").classes("font-bold")

                def do_retry(action) -> None:
                    try:
                        moved = action(paths)
                    except actions.PanelError as exc:
                        ui.notify(str(exc), type="negative")
                        return
                    ui.notify(f"{moved} link(s) moved back to the queue", type="positive")
                    refresh()

                retry_failed = ui.button("", on_click=lambda: do_retry(actions.retry_failed))
                retry_skipped = ui.button("", on_click=lambda: do_retry(actions.retry_skipped))

                def open_report() -> None:
                    page = actions.reports_page(paths)
                    if page is None:
                        ui.notify("reports/downloads.html does not exist yet", type="warning")
                        return
                    ui.run_javascript(f"window.open({json.dumps(page.as_uri())}, '_blank')")

                open_button = ui.button("Open downloads report", on_click=open_report)

        ui.label("Lanes").classes("font-bold")
        lanes_table = ui.table(
            columns=[
                {"name": "slot", "label": "#", "field": "slot", "align": "left"},
                {"name": "engine", "label": "engine", "field": "engine", "align": "left"},
                {"name": "progress", "label": "progress", "field": "progress", "align": "left"},
                {"name": "target", "label": "file", "field": "target", "align": "left"},
                {"name": "verdict", "label": "last", "field": "verdict", "align": "left"},
            ],
            rows=[], row_key="slot",
        ).classes("w-full")

        ui.label("Last run").classes("font-bold")
        run_label = ui.label("").classes("text-sm text-gray-500")
        log = ui.log(max_lines=14).classes("w-full h-48 font-mono text-xs")

        with ui.row().classes("w-full items-start gap-4"):
            with ui.card().classes("flex-1"):
                ui.label("Queue").classes("font-bold")
                queue_table = ui.table(
                    columns=[{"name": "url", "label": "URL", "field": "url", "align": "left"}],
                    rows=[], row_key="url",
                ).classes("w-full")
            with ui.card().classes("flex-1"):
                ui.label("Failed").classes("font-bold")
                fail_table = ui.table(
                    columns=[{"name": "url", "label": "URL", "field": "url", "align": "left"}],
                    rows=[], row_key="url",
                ).classes("w-full")

        def refresh() -> None:
            snap = model.snapshot(paths)
            status.set_text("running" if snap.running else "stopped")
            stopped_row.set_visibility(not snap.running)
            pending = len(snap.queue) + len(snap.inbox)
            stopped_label.set_text(
                "Dredge is not running - links wait in the inbox and nothing downloads. "
                f"Start it (start-dredge.cmd); {pending} link(s) are waiting."
            )
            paused_badge.set_text("PAUSED" if snap.paused else "")
            totals.set_text(
                f"queue {len(snap.queue)}   failed {len(snap.fail)}   "
                f"skipped {len(snap.skip)}   offline {len(snap.offline)}"
            )
            archive_label.set_text(
                f"archive {snap.archive_rows:,} rows · {_size(snap.archive_bytes / 1e6)} · "
                f"newest {snap.archive_last or '?'} · pending rows {snap.fold_pending}"
            )
            pause_button.set_text("Resume" if snap.paused else "Pause")
            retry_failed.set_text(f"Retry failed ({len(snap.fail)})")
            retry_skipped.set_text(f"Retry skipped ({len(snap.skip)})")
            open_button.enabled = actions.reports_page(paths) is not None

            lanes_table.rows = _lanes_rows(snap)
            lanes_table.update()
            queue_table.rows = [{"url": url} for url in snap.queue]
            queue_table.update()
            fail_table.rows = [{"url": url} for url in snap.fail]
            fail_table.update()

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
                    log.push("\n".join(snap.run.tail))
                    shown["tail"] = snap.run.tail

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
