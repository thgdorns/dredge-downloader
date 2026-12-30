"""Server-side pagination and row-action tables for the web panel.

The browser receives only the visible page; the full rows stay in
``table_data`` on the server. NiceGUI 4.x forwards Quasar's
``update:pagination`` / ``request`` events here.
"""

from __future__ import annotations

from typing import Any

from .render import (
    _REFERRER_SLOT,
    _TEXT_SLOT,
    _URL_SLOT,
)

# Session-wide "records per page" preference shared by every table built.
_ROWS_PER_PAGE = {"value": 30}


class TableManager:
    """Build tables and page only the visible rows to the browser."""

    def __init__(self, ui, on_row_action) -> None:
        self.ui = ui
        self.on_row_action = on_row_action
        self.tables: list[Any] = []
        self.tab_tables: dict[str, Any] = {}
        # The full rows stay here; only one page is serialized to the browser.
        self.table_data: dict[Any, list[dict]] = {}
        self.row_cache: dict[str, tuple[object, tuple[str, ...], list[dict]]] = {}

    def clear(self) -> None:
        """Drop all page-side table state when the client goes away."""
        self.table_data.clear()
        self.tab_tables.clear()
        self.tables.clear()
        self.row_cache.clear()

    def view_for(self, tab: str) -> Any | None:
        return self.tab_tables.get(tab)

    def show_page(self, view, page: int, rows_per_page: int) -> None:
        """Serialize only the visible page; total stays in ``rowsNumber``."""
        data = self.table_data.get(view, [])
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
                self.ui.run_javascript(
                    "setTimeout(() => {"
                    f" const el = document.querySelector('#{view.html_id} .q-table__middle');"
                    " if (el) el.scrollTop = 0;"
                    " }, 0);"
                )

    def remove_line(self, view, line: str) -> None:
        """Drop a row locally so the click feels instant; refresh confirms."""
        data = self.table_data.get(view, [])
        kept = [row for row in data if row.get("line") != line]
        if len(kept) == len(data):
            return
        self.table_data[view] = kept
        current = view.pagination or {}
        self.show_page(
            view,
            current.get("page") or 1,
            current.get("rowsPerPage") or _ROWS_PER_PAGE["value"],
        )

    def clear_table(self, view) -> None:
        self.table_data[view] = []
        current = view.pagination or {}
        self.show_page(
            view,
            current.get("page") or 1,
            current.get("rowsPerPage") or _ROWS_PER_PAGE["value"],
        )

    def request_page(self, view, event) -> None:
        """Quasar's ``@request`` for server-side pagination."""
        payload = event.args if isinstance(event.args, dict) else {}
        page_info = payload.get("pagination") or payload
        page = page_info.get("page") or 1
        size = page_info.get("rowsPerPage") or _ROWS_PER_PAGE["value"]
        if isinstance(size, int) and size > 0 and size != _ROWS_PER_PAGE["value"]:
            _ROWS_PER_PAGE["value"] = size
            for other in self.tables:
                if other is not view:
                    self.show_page(other, 1, size)
        self.show_page(view, page, size)

    def pagination_changed(self, event) -> None:
        """Keep one records-per-page value for the session; jump to the top.

        A real size change has ``rowsPerPage`` different from ``previous_value``;
        a mount repeats the table's initial value (possibly stale), so it adopts
        the session value instead of overwriting it.
        """
        value = event.value or {}
        previous = event.previous_value or {}
        rows = value.get("rowsPerPage")
        previous_rows = previous.get("rowsPerPage")
        page = value.get("page") or 1
        prev_page = previous.get("page") or 1
        if isinstance(rows, int) and rows != previous_rows:
            _ROWS_PER_PAGE["value"] = rows
            for other in self.tables:
                self.show_page(other, 1 if other is not event.sender else page, rows)
        elif isinstance(rows, int) and rows != _ROWS_PER_PAGE["value"]:
            # Mounted from a stale prop (its tab was not shown yet): catch up.
            self.show_page(event.sender, 1, _ROWS_PER_PAGE["value"])
        else:
            self.show_page(event.sender, page, rows or _ROWS_PER_PAGE["value"])
        if previous and (page != prev_page or rows != previous_rows):
            self.ui.run_javascript("window.scrollTo({top: 0, behavior: 'smooth'})")

    def table(
        self,
        columns: list[dict],
        *,
        key: str,
        tab: str,
        buttons: list[tuple[str, str, str]],
        per_page: int | None = None,
        pager: bool = True,
    ):
        ui = self.ui
        size = _ROWS_PER_PAGE["value"] if per_page is None else per_page
        view = ui.table(
            columns=columns,
            rows=[],
            row_key=key,
            pagination={"rowsPerPage": size},
            on_pagination_change=self.pagination_changed if pager else None,
        ).props(
            'dense flat :rows-per-page-options="[10,20,30,50,100]"'
        ).classes(f"w-full tbl-{tab}")
        self.table_data[view] = []
        self.tab_tables[tab] = view
        if pager:
            self.tables.append(view)
            view.on("request", lambda event, v=view: self.request_page(v, event))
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
                    # Every list-tab action removes or moves this row. Paint
                    # that at once; the deferred refresh confirms (or restores
                    # it if the action changed nothing). Editing leaves the
                    # row visible behind the dialog.
                    js = "() => emit(props.row)"
                    if tab != "lanes" and action_key not in ("edit", "redownload"):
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
                        handler=lambda event, t=tab, k=action_key:
                            self.on_row_action(t, event.args, k),
                    )
        return view

    def set_rows(self, view, rows: list[dict]) -> None:
        """Replace the full data; the browser receives only the current page."""
        self.table_data[view] = rows
        current = view.pagination or {}
        self.show_page(
            view,
            current.get("page") or 1,
            current.get("rowsPerPage") or _ROWS_PER_PAGE["value"],
        )

    def cached_rows(self, name: str, key: object, lines: tuple[str, ...], builder):
        """Reuse a record table's row dicts while its lines and config last."""
        cached = self.row_cache.get(name)
        if cached is not None and cached[0] == key and cached[1] == lines:
            return cached[2]
        rows = builder()
        self.row_cache[name] = (key, lines, rows)
        return rows
