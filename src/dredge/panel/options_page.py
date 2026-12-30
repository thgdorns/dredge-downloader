"""The Options tab of the web panel.

Extracted from ``app.py`` so the options widgets, save callbacks and the
periodic widget sync live together instead of inside the page closure.
"""

from __future__ import annotations

import re
from pathlib import Path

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
from ..sites import load_rules, save_site_destination
from ..state import read_live_options, scan_links_on, set_live_option
from .render import _choose_directory


def saved_flag(raw: object) -> bool:
    return str(raw or "").strip().lower() not in ("", "off", "no", "false", "0")


class OptionsPanel:
    """Builds the Options tab and syncs its widgets from the saved settings."""

    def __init__(self, paths: Paths, refresh) -> None:
        self.paths = paths
        self.refresh = refresh

    def sync_switch(self, switch, value: bool) -> None:
        """Sync a switch owned by another tab without firing its callback."""
        self._sync_switch(switch, value)

    def build(self, ui, nicegui_run) -> None:
        paths = self.paths
        refresh = self.refresh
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
                        counts = dict.fromkeys(options, 0)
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


        def sync(current_saved: Settings, snap) -> None:
            live = read_live_options(paths)
            sync_switch(scan_switch, scan_links_on(paths))
            records_on = bool(current_saved.records_check)
            sync_switch(records_switch, records_on)
            strict_on = saved_flag(current_saved.strict_generic)
            sync_switch(strict_switch, strict_on)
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


        self.sync = sync
        self.saved_bool_changed = saved_bool_changed
        self._sync_switch = sync_switch
