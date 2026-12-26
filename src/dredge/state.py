"""Record sets and the small file operations the menu and the pass share.

The legacy script kept these as script-scope hashtables (``$seen``, ``$failed``,
``$skipAlways``). Here they live on :class:`~dredge.config.Runtime`, rebuilt by
:func:`update_archive_sets` / :func:`update_failed_set`.
"""

from __future__ import annotations

import contextlib
import dataclasses
import json
import os
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

from . import records
from .archive import load_sets
from .config import (
    WHEN_DONE_ACTIONS,
    Paths,
    Runtime,
    Settings,
    save_setting,
    write_gallery_runtime,
)
from .support import KnownLinks, Support
from .urls import Knowledge


def save_lanes(paths: Paths, value: int) -> None:
    """Write the menu's lane count back to config/dredge.conf."""
    save_setting(paths.settings, "max_downloads", str(value))


def archive_signature(path: str | Path) -> str:
    p = Path(path)
    try:
        stat = p.stat()
    except OSError:
        return ""
    return f"{stat.st_size}|{stat.st_mtime_ns}"


def update_archive_sets(runtime: Runtime, knowledge: Knowledge) -> None:
    runtime.seen, runtime.archived = load_sets(runtime.paths.archive, knowledge)
    runtime.arc_sig = archive_signature(runtime.paths.archive)
    runtime.arc_loaded = True


def update_failed_set(runtime: Runtime, knowledge: Knowledge) -> None:
    """Rebuild the known-bad sets from later.txt, offline.txt and fail.txt."""
    paths = runtime.paths
    runtime.skip_always = records.keyed_set(records.read_lines(paths.skip), knowledge)
    failed: set[str] = set()
    specs: dict[str, str] = {}
    # fail last: a retry's current folder wins over an older offline line
    for path in (paths.offline, paths.fail):
        lines = records.read_lines(path)
        failed |= records.keyed_set(lines, knowledge)
        for line in lines:
            url, spec, _ = records.split_fields(line)
            if not url or not spec:
                continue
            for key in records.line_keys(url, knowledge):
                specs[key] = spec
    runtime.failed = failed
    runtime.failed_specs = specs


# The run-only switches the console menu and the web panel share. The engine
# writes them at start, so a restart resets them; scan_links, clipboard_monitor,
# strict_generic and records_check are persistent and live in config/dredge.conf
# instead. Values are bool or one of WHEN_DONE_ACTIONS.
_LIVE_DEFAULTS: dict[str, bool | str] = {
    "when_done": "off",
}


def _live_value(value: object, default: bool | str) -> bool | str:
    """One stored value, coerced to its default's type; unknown -> default."""
    if isinstance(default, bool):
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            return value.strip().lower() not in (
                "", "off", "no", "false", "0",
            )
        return default
    if isinstance(value, str) and value.strip().lower() in WHEN_DONE_ACTIONS:
        return value.strip().lower()
    return default


def read_live_options(
    paths: Paths, defaults: dict[str, bool | str] | None = None
) -> dict[str, bool | str]:
    """The run-only switches, with ``defaults`` for a missing or broken file."""
    values: dict[str, bool | str] = dict(_LIVE_DEFAULTS)
    for key, value in (defaults or {}).items():
        if key in values:
            values[key] = _live_value(value, _LIVE_DEFAULTS[key])
    try:
        data = json.loads(paths.live_options.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return values
    if not isinstance(data, dict):
        return values
    for key, current in values.items():
        value = data.get(key)
        if isinstance(value, (bool, str)):
            values[key] = _live_value(value, current)
    return values


def write_live_options(paths: Paths, values: dict[str, bool | str]) -> None:
    """Publish the run-only switches for the panel, atomically when possible."""
    target = paths.live_options
    tmp = target.with_name(target.name + ".tmp")
    body = json.dumps(
        {
            key: values.get(key, default)
            for key, default in _LIVE_DEFAULTS.items()
        },
        indent=2,
    ) + "\n"
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(body, encoding="utf-8", newline="")
        os.replace(tmp, target)
    except OSError:
        with contextlib.suppress(OSError):
            tmp.unlink()
        # The panel may be reading; a plain write is better than no file.
        with contextlib.suppress(OSError):
            target.write_text(body, encoding="utf-8", newline="")


def write_runtime_options(runtime: Runtime) -> None:
    """Mirror the console menu's run-only switches for the panel."""
    if runtime.settings.dry_run:
        return
    write_live_options(runtime.paths, {
        "when_done": runtime.when_done,
    })


def set_live_option(paths: Paths, key: str, value: bool | str) -> None:
    """Change one run-only switch (the panel's checkbox or dropdown handler)."""
    if key not in _LIVE_DEFAULTS:
        raise KeyError(key)
    values = read_live_options(paths)
    values[key] = _live_value(value, _LIVE_DEFAULTS[key])
    write_live_options(paths, values)


def config_value(paths: Paths, key: str, fallback: str = "") -> str:
    """One top-level ``key = value`` from dredge.conf, without loading it all."""
    try:
        text = paths.settings.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return fallback
    found = fallback
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        name, separator, value = stripped.partition("=")
        if not separator:
            continue
        if name.strip().lower().replace("-", "_") == key:
            # _read_conf lets the last duplicate win; mirror that here.
            found = value.strip().strip('"').strip("'").strip()
    return found


def scan_links_on(paths: Paths, fallback: str = "off") -> bool:
    value = config_value(paths, "scan_links", fallback).strip().lower()
    return value not in ("", "off", "no", "false", "0")


def strict_generic_on(paths: Paths, fallback: bool = False) -> bool:
    value = config_value(paths, "strict_generic", "").strip().lower()
    if not value:
        return fallback
    return value not in ("", "off", "no", "false", "0")


def records_check_on(paths: Paths, fallback: bool = True) -> bool:
    """Whether duplicate checks against the records are enabled (saved)."""
    value = config_value(paths, "records_check", "").strip().lower()
    if not value:
        return fallback
    return value not in ("off", "no", "false", "0")


def clipboard_probe_on(paths: Paths, fallback: bool = False) -> bool:
    """Whether the Clipboard tab's Probe mode toggle is on (saved)."""
    value = config_value(paths, "clipboard_probe", "").strip().lower()
    if not value:
        return fallback
    return value not in ("off", "no", "false", "0")


def init_live_options(runtime: Runtime) -> None:
    """Start a run from its effective switches, not the previous run's file."""
    if runtime.settings.dry_run:
        return
    runtime.archive_check = records_check_on(
        runtime.paths, runtime.settings.records_check
    )
    runtime.settings.records_check = runtime.archive_check
    runtime.strict_generic = runtime.settings.strict_generic
    runtime.when_done = "off"
    write_runtime_options(runtime)


def refresh_live_options(runtime: Runtime) -> None:
    """Read the panel's switches and the saved settings into the run."""
    if runtime.settings.dry_run:
        return
    values = read_live_options(runtime.paths, defaults={
        "when_done": runtime.when_done,
    })
    runtime.archive_check = records_check_on(
        runtime.paths, runtime.settings.records_check
    )
    runtime.settings.records_check = runtime.archive_check
    runtime.when_done = str(values["when_done"])
    if runtime.load_overrides.get("strict_generic"):
        runtime.strict_generic = True
    else:
        runtime.strict_generic = strict_generic_on(
            runtime.paths, runtime.settings.strict_generic
        )
    runtime.settings.strict_generic = runtime.strict_generic
    runtime.settings.scan_links = config_value(
        runtime.paths, "scan_links", runtime.settings.scan_links
    )
    runtime.settings.clipboard_monitor = config_value(
        runtime.paths, "clipboard_monitor", runtime.settings.clipboard_monitor
    )
    runtime.settings.clipboard_probe = config_value(
        runtime.paths, "clipboard_probe", runtime.settings.clipboard_probe
    )


def reload_settings(runtime: Runtime) -> None:
    """Re-read config/dredge.conf before a pass (on resume), keeping the CLI
    overrides and runtime-only switch (when_done). Mutates the Settings object
    in place so references held by the loop, watcher and future workers see the
    new values."""
    try:
        fresh = Settings.load(runtime.paths, **runtime.load_overrides)
    except Exception:  # noqa: BLE001 - a bad edit must not end the run
        return
    for info in dataclasses.fields(Settings):
        setattr(runtime.settings, info.name, getattr(fresh, info.name))
    runtime.max_downloads = max(1, int(fresh.max_downloads))
    runtime.archive_check = bool(fresh.records_check)
    # gallery-dl.runtime.json carries gdl_dir from these settings; keep it
    # current with the resumed config instead of only at startup.
    write_gallery_runtime(runtime.paths, runtime.settings)


def reload_knowledge(runtime: Runtime, knowledge: Knowledge) -> None:
    """Re-read config/sites.txt and config/mirrors.txt before a pass (on resume).

    Mutates the Knowledge object in place so the loop, menu, probe and panel
    keep seeing the same instance, as reload_settings does for Settings.
    """
    knowledge.reload(runtime.paths.config)


def clear_live_options(paths: Paths) -> None:
    with contextlib.suppress(OSError):
        paths.live_options.unlink()


def request_panel_stop(paths: Paths) -> None:
    """Ask a running web panel to shut down; it polls ``state/panel-stop``."""
    with contextlib.suppress(OSError):
        paths.state.mkdir(parents=True, exist_ok=True)
        paths.panel_stop.touch()


def add_queue_lines(path: str | Path, urls: list[str]) -> int:
    return records.append_lines(path, urls)


def migrate_clipboard(paths: Paths) -> None:
    """Move a pre-2026-12-11 ``clip-inbox.txt`` into ``data/clipboard.txt``."""
    old = paths.state / "clip-inbox.txt"
    if not old.exists():
        return
    lines = records.read_lines(old)
    if lines:
        records.append_lines(paths.clipboard, lines)
    try:
        old.unlink()
    except OSError:
        pass


def open_in_editor(path: Path) -> None:
    """Open a file in the user's editor and wait until the editor closes.

    Notepad on Windows always exists and blocks until its window closes, which
    is exactly the "done editing" signal this flow needs; ``$EDITOR`` wins when
    it is set.
    """
    editor = os.environ.get("EDITOR")
    if sys.platform == "win32":
        argv = [editor] if editor else ["notepad.exe"]
    else:
        argv = [editor or "nano"]
    try:
        subprocess.run([*argv, str(path)], check=False)
    except OSError:
        if sys.platform == "win32":
            os.startfile(str(path))  # last resort: the association, no wait


def _ask(prompt: str) -> str:
    """``input()`` that returns "" on EOF, so a redirected run cannot crash."""
    try:
        return input(prompt)
    except EOFError:
        return ""


def edit_clipboard(
    paths: Paths,
    *,
    opener: Callable[[Path], None] | None = None,
    ask: Callable[[str], str] | None = None,
    out: Callable[[str], None] = print,
) -> int:
    """Open ``data/clipboard.txt``, then offer what it holds to the queue.

    Copied links are staged, not queued: editing the file is how a URL gets its
    subfolder (``URL<TAB>folder``), and answering "y" at the prompt is the only
    thing that moves the lines into ``queue.txt``. A scanned line's third
    column (the referrer) is dropped on the way, exactly as the panel does it.
    Returns how many queue lines were added (canonical duplicates are one
    queue line). Strict-mode unsupported lines stay in clipboard.txt.
    """
    migrate_clipboard(paths)
    paths.clipboard.parent.mkdir(parents=True, exist_ok=True)
    paths.clipboard.touch(exist_ok=True)
    opener = opener or open_in_editor
    ask = ask or _ask
    out(f"opening {paths.clipboard} - edit, save and close the editor to continue.")
    opener(paths.clipboard)
    lines = records.read_lines(paths.clipboard)
    if not lines:
        out("clipboard.txt is empty - nothing queued.")
        return 0
    answer = ask(f"Add {len(lines)} link(s) from clipboard.txt to queue.txt? [y/N] ")
    if answer.strip().lower() not in ("y", "yes"):
        out("left in clipboard.txt.")
        return 0
    knowledge = Knowledge.load(paths.config)
    check_records = records_check_on(paths)
    known = (
        KnownLinks.load(paths, knowledge, include_archive=True)
        if check_records else None
    )
    support = Support.load(paths, knowledge) if strict_generic_on(paths) else None
    queued: list[str] = []
    kept: list[str] = []
    filtered = 0
    skipped = 0
    batch_keys: set[str] = set()
    for line in lines:
        url = records.line_url(line)
        keys = records.line_keys(url, knowledge)
        if keys & batch_keys:
            skipped += 1
            continue
        if known is not None and known.status(url):
            skipped += 1
            continue
        if support is not None and not support.supports(url):
            filtered += 1
            kept.append(line)
            continue
        batch_keys.update(keys)
        queued.append(records.clipboard_queue_line(line))
    records.append_lines(paths.queue, queued)
    records.write_lines(paths.clipboard, kept)
    if skipped:
        out(f"{skipped} duplicate/failed/parked link(s) skipped.")
    if filtered:
        out(f"{filtered} unsupported link(s) filtered out (strict mode).")
    out(f"{len(queued)} link(s) moved to queue.txt.")
    return len(queued)


def write_clipboard_notice(paths: Paths, text: str) -> None:
    """Record the last ignored copy so the panel can show it (one short line)."""
    target = paths.clipboard_notice
    tmp = target.with_name(target.name + ".tmp")
    body = text.strip() + "\n"
    try:
        tmp.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(body, encoding="utf-8")
        os.replace(tmp, target)
    except OSError:
        # The panel was reading the notice; replace can lose that race. A plain
        # write is not atomic, but a short line is better than no message.
        with contextlib.suppress(OSError):
            tmp.unlink()
        with contextlib.suppress(OSError):
            target.write_text(body, encoding="utf-8")


def read_clipboard_notice(paths: Paths) -> tuple[int, str]:
    """The last notice and its mtime; ``(0, "")`` when there is none."""
    try:
        stamp = paths.clipboard_notice.stat().st_mtime_ns
        text = paths.clipboard_notice.read_text(encoding="utf-8").strip()
    except OSError:
        return 0, ""
    return stamp, text


def take_clipboard(path: str | Path) -> list[str]:
    """Take the clipboard file atomically (probe mode's explicit drain)."""
    p = Path(path)
    if not p.exists():
        return []
    taken = p.with_suffix(p.suffix + ".taken")
    try:
        p.replace(taken)
    except OSError:
        return []
    try:
        return records.read_lines(taken)
    finally:
        try:
            taken.unlink()
        except OSError:
            pass


def wait_for_change(
    queue: Path,
    inbox: Path | None,
    seconds: float = 0.25,
    sleep=None,
) -> None:
    """Idle wait: return only when the queue changes or a capture is waiting.

    There is no timeout: the caller prints its "waiting" line once and this
    sleeps (``seconds`` per tick) until there is something to do, so an idle
    dredge does not repeat the message every few seconds. ``sleep`` is a
    callable that waits one tick (the menu-aware sleeper in the CLI), so the
    menu key still works.
    """
    sleeper = sleep or time.sleep
    try:
        signature = queue.stat().st_mtime_ns
    except OSError:
        signature = 0
    while True:
        if inbox is not None and inbox.exists():
            return
        try:
            if queue.stat().st_mtime_ns != signature:
                return
        except OSError:
            pass
        sleeper(seconds)
