"""Background clipboard duplicate checks and their FIFO job worker.

Rapid row-queue clicks are debounced into one batch; one worker drains the
queue so duplicate checks (which may load downloads.tsv) run one at a time and
every UI handler returns immediately. Delete-all is queued behind pending
checks so a hidden in-flight row is never removed before it is queued.
"""

from __future__ import annotations

import asyncio
import contextlib
from typing import Any

from ..state import records_check_on
from . import actions
from .render import _RESTORE_ROWS_JS

# Clipboard rows clicked one after another join one batch; the check starts
# after this quiet window with no new queued row.
QUEUE_DEBOUNCE_SECONDS = 20.0


class ClipboardQueue:
    """One background clipboard-check worker per panel page."""

    def __init__(
        self,
        paths,
        ui,
        nicegui_run,
        *,
        debounce: float = QUEUE_DEBOUNCE_SECONDS,
    ) -> None:
        self.paths = paths
        self.ui = ui
        self.nicegui_run = nicegui_run
        self.debounce = debounce
        self.jobs: asyncio.Queue[tuple[str, object]] = asyncio.Queue()
        self.results: list[tuple[str, object]] = []
        self._closed = False
        self._pending: list[str] = []
        self._timer: Any = None
        self._toast: Any = None

    # -- checking toast / pending debounce ---------------------------------
    def show_toast(self) -> None:
        if self._toast is None:
            self._toast = self.ui.notification(
                "checking records...", spinner=True, timeout=None
            )

    def dismiss_toast(self) -> None:
        toast = self._toast
        self._toast = None
        if toast is not None:
            with contextlib.suppress(Exception):
                toast.dismiss()  # type: ignore[union-attr]

    def clear_pending(self) -> None:
        handle = self._timer
        if handle is not None:
            handle.cancel()  # type: ignore[union-attr]
            self._timer = None
        self._pending.clear()
        self.dismiss_toast()

    def flush_pending(self) -> None:
        handle = self._timer
        if handle is not None:
            handle.cancel()  # type: ignore[union-attr]
            self._timer = None
        if not self._pending:
            self.dismiss_toast()
            return
        lines = self._pending[:]
        self._pending.clear()
        if len(lines) == 1:
            self.jobs.put_nowait(("pending_line", lines[0]))
        else:
            self.jobs.put_nowait(("lines", lines))

    def schedule(self, line: str) -> None:
        if line not in self._pending:
            self._pending.append(line)
        handle = self._timer
        if handle is not None:
            handle.cancel()  # type: ignore[union-attr]
        self.show_toast()
        self._timer = asyncio.get_running_loop().call_later(
            self.debounce, self.flush_pending
        )

    def drop_pending(self, line: str) -> None:
        """Remove one pending row; clear the debounce if nothing is left."""
        if line in self._pending:
            self._pending.remove(line)
            if not self._pending:
                self.clear_pending()

    def queue_line(self, line: str) -> None:
        if records_check_on(self.paths):
            self.schedule(line)
        else:
            self.jobs.put_nowait(("line", line))

    async def all_action(self, key: str) -> None:
        """Queue or drop every staged line (the Clipboard tab's all buttons)."""
        if key == "queue":
            self.clear_pending()
            self.jobs.put_nowait(("all", ""))
            return
        # A row clicked for queueing is hidden in the webview while its
        # duplicate check runs, but it is still in clipboard.txt until the
        # check finishes. Flush those queued rows to the same FIFO worker
        # first, then let delete-all run after them under the check lock;
        # clearing the file directly here deleted the in-flight rows too.
        self.flush_pending()
        self.show_toast()
        self.jobs.put_nowait(("delete_all", ""))

    # -- worker and results -------------------------------------------------
    async def worker(self) -> None:
        paths = self.paths
        while True:
            if self._closed and self.jobs.empty():
                return
            try:
                kind, line = await asyncio.wait_for(self.jobs.get(), timeout=0.5)
            except TimeoutError:
                continue
            try:
                if kind in ("line", "pending_line"):
                    result = await self.nicegui_run.io_bound(
                        actions.queue_clipboard, paths, line
                    )
                elif kind == "lines":
                    result = await self.nicegui_run.io_bound(
                        actions.queue_clipboard_batch, paths, line
                    )
                elif kind == "delete_all":
                    result = await self.nicegui_run.io_bound(
                        actions.delete_all_clipboard, paths
                    )
                else:
                    result = await self.nicegui_run.io_bound(
                        actions.queue_all_clipboard, paths
                    )
            except Exception as exc:  # noqa: BLE001 - report, keep worker alive
                result = exc
            if not self._closed:
                self.results.append((kind, result))
            self.jobs.task_done()

    def release(self) -> None:
        """Flush pending rows and stop the worker once the queue drains."""
        self.flush_pending()
        self._closed = True

    def drain_results(self) -> None:
        """Show the outcome of finished background clipboard checks."""
        ui = self.ui
        while self.results:
            kind, payload = self.results.pop(0)
            if kind in ("pending_line", "lines", "delete_all"):
                self.dismiss_toast()
            if isinstance(payload, Exception):
                self.dismiss_toast()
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
                    parts.append(f"{expanded} expanded in clipboard.txt for review")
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
