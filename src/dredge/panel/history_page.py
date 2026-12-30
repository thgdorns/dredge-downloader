"""History and Search tabs for the web panel.

Both tabs stream large records in a worker thread and keep only the visible
page in the UI table, so the archive and logs never stay in memory.
"""

from __future__ import annotations

from . import model
from .render import _ACTIONS_COLUMN, _FOLDER_COLUMN, _URL_COLUMN


class HistorySearchPanel:
    """Builds and drives the History and Search tabs."""

    def __init__(self, paths, nicegui_run) -> None:
        self.paths = paths
        self.nicegui_run = nicegui_run
        self.history: dict[str, object] = {
            "page": 0, "seq": 0, "sig": None, "shown": False,
        }
        self.search_state: dict[str, object] = {
            "matches": [], "counts": {}, "page": 0, "seq": 0, "query": "",
        }

    def clear(self) -> None:
        self.history.clear()
        self.search_state.clear()

    # -- History ------------------------------------------------------------
    def build_history(self, ui, table_mgr) -> None:
        with ui.row().classes("w-full items-center gap-2 p-2"):
            self.history_search = ui.input(
                placeholder="filter URL, file, folder or date",
                on_change=lambda _: self.history_search_changed(),
            ).props("dense outlined clearable").classes("w-96")
            self.history_status = ui.label("loading archive...").classes(
                "text-xs opacity-70"
            )
            self.history_prev = ui.button(
                "prev", on_click=lambda: self.history_page(-1)
            ).props("dense flat size=sm")
            self.history_next = ui.button(
                "next", on_click=lambda: self.history_page(1)
            ).props("dense flat size=sm")
        self.history_table = table_mgr.table(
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

    def archive_signature(self) -> tuple[int, int] | None:
        """Archive identity so tab selection can skip an unchanged reload."""
        try:
            stat = self.paths.archive.stat()
        except OSError:
            return None
        return stat.st_mtime_ns, stat.st_size

    async def history_slice(self) -> None:
        """Stream the requested History page from downloads.tsv.

        The archive is never kept in memory: each page/filter request scans
        the file in a worker thread and returns only the visible 30 rows.
        """
        history = self.history
        paths = self.paths
        history["seq"] = int(history["seq"]) + 1
        seq = int(history["seq"])
        query = (self.history_search.value or "").strip()
        page = max(0, int(history["page"]))
        per_page = 30
        self.history_status.set_text("loading archive...")
        while True:
            total, matched, chunk = await self.nicegui_run.io_bound(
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
        history["sig"] = self.archive_signature()
        history["shown"] = True
        self.history_table.rows = []
        for line in chunk:
            row = model.archive_fields(line)
            self.history_table.rows.append(
                {"time": row[0], "url": row[1], "names": row[2], "folder": row[4]}
            )
        self.history_table.update()
        self.history_status.set_text(
            f"{matched:,} of {total:,} rows \u00b7 page {page + 1}/{pages}"
        )
        self.history_prev.enabled = page > 0
        self.history_next.enabled = page + 1 < pages

    async def history_tab_selected(self, event) -> None:
        """Load downloads.tsv when the History tab is picked and it changed."""
        if event.value != self.history_tab._props.get("name"):
            return
        sig = self.archive_signature()
        if self.history["shown"] and sig == self.history["sig"]:
            return
        await self.history_slice()

    def bind_tabs(self, tabs, history_tab) -> None:
        self.history_tab = history_tab
        tabs.on_value_change(self.history_tab_selected)

    async def history_page(self, step: int) -> None:
        self.history["page"] = max(0, int(self.history["page"]) + step)
        await self.history_slice()

    async def history_search_changed(self, _event=None) -> None:
        self.history["page"] = 0
        await self.history_slice()

    # -- Search -------------------------------------------------------------
    def build_search(self, ui, table_mgr) -> None:
        with ui.row().classes("w-full items-center gap-2 p-2"):
            self.search_input = ui.input(
                placeholder="search all records and logs",
            ).props("dense outlined clearable").classes("w-96")
            self.search_input.on("keydown.enter", lambda _event: self.search_now())
            self.search_button = ui.button(
                "search", icon="search",
                on_click=lambda: self.search_now(),
            ).props("dense flat size=sm no-caps")
            self.search_status = ui.label(
                "searches downloads.tsv, fail.txt, later.txt, offline.txt, "
                "queue.txt and every log"
            ).classes("text-xs opacity-70")
            self.search_prev = ui.button(
                "prev", on_click=lambda: self.search_page(-1)
            ).props("dense flat size=sm")
            self.search_next = ui.button(
                "next", on_click=lambda: self.search_page(1)
            ).props("dense flat size=sm")
            self.search_prev.enabled = False
            self.search_next.enabled = False
        self.search_table = table_mgr.table(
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

    def search_slice(self) -> None:
        matches = self.search_state["matches"] or []
        per_page = 50
        pages = max(1, (len(matches) + per_page - 1) // per_page)
        page = max(0, min(int(self.search_state["page"]), pages - 1))
        self.search_state["page"] = page
        start = page * per_page
        chunk = matches[start:start + per_page]
        self.search_table.rows = [
            {
                "id": start + offset,
                "source": match.source,
                "line": match.line,
                "text": match.text,
            }
            for offset, match in enumerate(chunk)
        ]
        self.search_table.update()
        counts = self.search_state["counts"] or {}
        breakdown = " \u00b7 ".join(
            f"{name} {counts.get(name, 0):,}"
            for name in (
                "downloads.tsv", "fail.txt", "later.txt",
                "offline.txt", "queue.txt", "logs",
            )
        )
        query = str(self.search_state["query"])
        self.search_status.set_text(
            f"{len(matches):,} match(es) for {query!r} \u00b7 page {page + 1}/{pages} \u00b7 "
            f"{breakdown}"
        )
        self.search_prev.enabled = page > 0
        self.search_next.enabled = page + 1 < pages

    async def search_now(self) -> None:
        query = (self.search_input.value or "").strip()
        self.search_state["seq"] = int(self.search_state["seq"]) + 1
        seq = self.search_state["seq"]
        if not query:
            self.search_state["matches"] = []
            self.search_state["counts"] = {}
            self.search_state["query"] = ""
            self.search_state["page"] = 0
            self.search_table.rows = []
            self.search_table.update()
            self.search_status.set_text("type a string to search the records and logs")
            self.search_prev.enabled = False
            self.search_next.enabled = False
            self.search_button.enabled = True
            return
        self.search_state["query"] = query
        self.search_status.set_text(
            f"searching every record file and log for {query!r}..."
        )
        self.search_button.enabled = False
        try:
            matches, counts = await self.nicegui_run.io_bound(
                model.search_all, self.paths, query
            )
        finally:
            if seq == self.search_state["seq"]:
                self.search_button.enabled = True
        if seq != self.search_state["seq"]:
            return
        self.search_state["matches"] = matches
        self.search_state["counts"] = counts
        self.search_state["page"] = 0
        self.search_slice()

    def search_page(self, step: int) -> None:
        self.search_state["page"] = int(self.search_state["page"]) + step
        self.search_slice()
