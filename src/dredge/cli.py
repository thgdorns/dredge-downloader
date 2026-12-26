"""Command line entry point and the pass loop.

Flags mirror the legacy PowerShell script, so a shortcut that ran
``dredge.ps1 -Once -DryRun`` runs ``dredge --once --dry-run`` here.

With an empty queue dredge waits instead of exiting: ``queue.txt`` and the
clipboard inbox are polled and the next pass starts by itself. ``--once``
restores the take-the-queue-once-and-leave behaviour.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import tempfile
import time
import urllib.request
import zipfile
from dataclasses import replace
from pathlib import Path

from . import __version__, clipboard, cookies, menu, paint, power, records, state
from .archive import append_pending, merge_pending
from .config import Paths, Runtime, Settings, write_gallery_runtime
from .destinations import apply_fallback, free_gb, load_domains
from .engines import Engines, resolve_engine, run
from .lock import AlreadyRunning, InstanceLock
from .orchestrator import flush_archive, run_pass
from .plan import read_queue, split_line
from .probe import run_mode
from .tui import PAUSED_MESSAGE, show_dredge_menu, toggle_paused
from .urls import Knowledge
from .worker import Worker


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="dredge",
        description=(
            "Queue and archive downloads from yt-dlp, gallery-dl and file hosts. "
            "No site is named in the code: per-site knowledge lives in config/sites.txt."
        ),
    )
    parser.add_argument("--root", default=None, help="folder holding config/, data/, logs/")
    parser.add_argument("--once", action="store_true",
                        help="take the queue once and exit (default: stay and wait for links)")
    parser.add_argument("--dry-run", action="store_true",
                        help="probe only (--simulate); never writes records")
    parser.add_argument("--menu", action="store_true", help="open the console menu at startup")
    parser.add_argument("--retry-failed", action="store_true",
                        help="try URLs already in fail.txt/offline.txt again")
    parser.add_argument("--probe", action="store_true",
                        help="probe mode: list copied creator pages and queue their items")
    parser.add_argument("--probe-files", action="store_true",
                        help="probe mode, file level: queue each picture/attachment URL")
    parser.add_argument("--edit-clipboard", action="store_true",
                        help="open data/clipboard.txt, then offer its links to the queue")
    parser.add_argument("--max-downloads", type=int, default=None, metavar="N",
                        help="concurrent downloads (default: config or 4)")
    parser.add_argument("--idle-seconds", type=int, default=None, metavar="N",
                        help="how often to look for new links while idle (default 3)")
    parser.add_argument("--progress-every", type=int, default=None, metavar="N",
                        help="seconds between lane status lines when output is not a terminal "
                             "(0 = off, default 15)")
    parser.add_argument("--no-capture", action="store_true", help="do not watch the clipboard")
    parser.add_argument("--no-update", action="store_true", help="skip the engine self-update")
    parser.add_argument("--no-cookies", action="store_true", help="skip the cookie refresh")
    parser.add_argument("--no-prompt", action="store_true",
                        help="skip the 'Press Enter to close' prompt (for scripting)")
    parser.add_argument("--strict-generic", action="store_true",
                        help="strict mode: filter unsupported hosts when queueing "
                             "clipboard links, and only count a generic-extractor result "
                             "on hosts in generic-sites.txt")
    parser.add_argument("--ignore-records", action="store_true",
                        help="ignore downloads.tsv, fail/skip lists and the engine archives")
    parser.add_argument("--refresh", action="append", default=[], metavar="URL",
                        help="re-check one post against gallery-dl's position "
                             "archive; archived files stay skipped (use "
                             "--ignore-records to re-fetch an updated post)")
    parser.add_argument("--version", action="version", version=__version__)

    worker = parser.add_argument_group("worker (internal - one URL)")
    worker.add_argument("--worker", action="store_true", help="download one URL and exit")
    worker.add_argument("--url", default="", help="URL for --worker")
    worker.add_argument("--dest", default="", help="destination root for --worker")
    worker.add_argument("--flat", action="store_true",
                        help="--dest uses the flat layout (no per-creator folder)")
    worker.add_argument("--lane-log", default="", help="lane log file")
    worker.add_argument("--result", default="", help="file that receives the verdict")
    worker.add_argument("--archive", default="", help="file that receives the archive rows")
    return parser


def _cli_overrides(args: argparse.Namespace) -> dict[str, object]:
    """The Settings overrides a CLI flag asked for, reused on config reload."""
    overrides: dict[str, object] = {}
    if args.dry_run:
        overrides["dry_run"] = True
    if args.once:
        overrides["once"] = True
    if args.max_downloads is not None:
        overrides["max_downloads"] = args.max_downloads
    if args.idle_seconds is not None:
        overrides["idle_seconds"] = args.idle_seconds
    if args.progress_every is not None:
        overrides["progress_every_seconds"] = args.progress_every
    if args.no_capture:
        overrides["no_capture"] = True
    if args.retry_failed:
        overrides["retry_failed"] = True
    if args.strict_generic:
        overrides["strict_generic"] = True
    if args.ignore_records:
        overrides["ignore_records"] = True
    if args.no_prompt:
        overrides["no_prompt"] = True
    return overrides


def _safe_console() -> None:
    """A filename the console codepage cannot encode must not kill the pass."""
    for stream in (sys.stdout, sys.stderr):
        if stream is None:
            continue
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, OSError, ValueError):
            pass


def main(argv: list[str] | None = None) -> int:
    _safe_console()
    # A mouse click in a QuickEdit console selects text and freezes output, so
    # Dredge looks paused until the selection is cleared. Turn QuickEdit off for
    # this window; it is the console's behaviour, not Dredge's.
    paint.disable_quick_edit()
    args = build_parser().parse_args(argv)
    paths = Paths.from_root(args.root)
    if args.edit_clipboard:
        return state.edit_clipboard(paths)
    settings = Settings.load(paths, **_cli_overrides(args))
    knowledge = Knowledge.load(paths.config)
    engines = Engines.discover(settings)

    if args.worker:
        return run_worker(paths, settings, knowledge, engines, args)

    lock = InstanceLock(paths.lock)
    try:
        lock.acquire()
    except AlreadyRunning as exc:
        pid = f" (pid {exc.pid})" if exc.pid else ""
        print(paint.red(
            f"another dredge is already running{pid} - close it before starting a second one."
        ))
        return 3
    try:
        return _run_instance(paths, settings, knowledge, engines, args)
    finally:
        lock.release()


def _run_instance(
    paths: Paths,
    settings: Settings,
    knowledge: Knowledge,
    engines: Engines,
    args: argparse.Namespace,
) -> int:
    settings = apply_fallback(settings)
    if settings.fallback_note:
        note = (
            f"{settings.fallback_note} "
            f"({settings.destinations[settings.default_dest].path})."
        )
        print(f"{_ts()} {paint.yellow(note)}")

    runtime = Runtime(paths, settings)
    runtime.load_overrides = _cli_overrides(args)
    # Publish the run-only switches before prepare: the panel sees the lock as
    # soon as this instance starts, and a toggle made during the engine update
    # or cookie refresh must not be overwritten by the initial values later.
    live = not settings.dry_run and not (
        args.refresh or args.probe or args.probe_files
    )
    if live:
        state.init_live_options(runtime)

    try:
        engines = prepare(paths, settings, knowledge, engines, args)
    except SystemExit as exc:
        if live:
            state.clear_live_options(paths)
        return int(exc.code or 0)

    if args.refresh:
        return run_refresh(runtime, knowledge, engines, args.refresh)

    if args.probe or args.probe_files:
        return run_probe(runtime, knowledge, engines, files=args.probe_files)

    if args.menu:
        show_dredge_menu(
            runtime, knowledge,
            probe_files=lambda: run_probe(runtime, knowledge, engines, files=True),
        )
        if not (settings.once or settings.dry_run):
            state.clear_live_options(paths)
            return 0

    try:
        return run_loop(runtime, knowledge, engines)
    except KeyboardInterrupt:
        raise
    except Exception:  # noqa: BLE001 - a crash must leave a trace, not just vanish
        # The window closes with the process, so an uncaught error used to leave
        # nothing behind: the run log simply stopped. Keep the traceback.
        import traceback

        crash = paths.logs / time.strftime("crash-%Y%m%d-%H%M%S.txt")
        try:
            paths.logs.mkdir(parents=True, exist_ok=True)
            crash.write_text(traceback.format_exc(), encoding="utf-8")
        except OSError:
            crash = None  # type: ignore[assignment]
        traceback.print_exc()
        if crash:
            print(f"traceback written to {crash}")
        return 1
    finally:
        if live:
            state.clear_live_options(paths)


def prepare(
    paths: Paths,
    settings: Settings,
    knowledge: Knowledge,
    engines: Engines,
    args: argparse.Namespace,
) -> Engines:
    """Startup: folders, generated config, dependency check, engines, cookies."""
    paths.ensure()
    write_gallery_runtime(paths, settings)
    for path in (paths.queue, paths.fail, paths.offline, paths.skip):
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
    sort_records(paths)

    fatal: list[str] = []
    warn: list[str] = []
    if not engines.yt:
        fatal.append("yt-dlp not found. Install it with: winget install yt-dlp.yt-dlp")
    if not engines.gdl:
        warn.append("gallery-dl not found (tier 1 skipped). Install: winget install mikf.gallery-dl")
    if not engines.megadl:
        warn.append("megatools not found (MEGA links, engine=megadl, will fail)")
    if not engines.mdrs:
        warn.append("mediafire_rs not found (MediaFire links, engine=mdrs, will fail)")
    for conf in (paths.ytdlp_conf, paths.ytdlp_generic_conf):
        if not conf.exists():
            fatal.append(f"config not found: {conf}")
    if not paths.gallery_conf.exists():
        warn.append(f"gallery-dl.conf not found: {paths.gallery_conf}")
    if not paths.cookies.exists():
        warn.append(f"cookies.txt not found: {paths.cookies} (some sites may fail)")
    for dest in settings.destinations.values():
        anchor = Path(dest.path).anchor
        if anchor and not Path(anchor).exists():
            fatal.append(f"destination drive not found: {dest.path} ({dest.name})")

    for dest in settings.destinations.values():
        try:
            Path(dest.path).mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
    for dest in settings.destinations.values():
        clean_staging(dest.path)

    if fatal:
        print(paint.yellow("\nCannot start - the following are missing. Edit config/dredge.conf."))
        for line in fatal:
            print(paint.red(f"  - {line}"))
        raise SystemExit(1)
    for line in warn:
        print(paint.yellow(f"WARNING: {line}"))

    if not args.no_update and not settings.dry_run and _switch_on(settings.check_engine_updates):
        print(paint.darkgray("Updating engines..."))
        engines = update_engines(paths, engines, settings)

    if not args.no_cookies and not settings.dry_run:
        message = cookies.refresh(paths, knowledge, engines.gdl, settings.cookies_browser)
        print(paint.darkgray(message))
    return engines


MEGATOOLS_LATEST = "https://xff.cz/megatools/builds/LATEST"
MEGATOOLS_BUILD = "https://xff.cz/megatools/builds/builds/{release}-win64.zip"
MDRS_RELEASE_API = (
    "https://api.github.com/repos/NicKoehler/mediafire_rs/releases/latest"
)
GDOWN_PYPI_API = "https://pypi.org/pypi/gdown/json"
WINGET_TOOLS = (
    (
        "ffmpeg", "Gyan.FFmpeg", "ffmpeg.exe", ("-version",),
        r"ffmpeg version\s+(\d+(?:\.\d+)+)",
    ),
    (
        "Node.js", "OpenJS.NodeJS", "node.exe", ("--version",),
        r"v?(\d+(?:\.\d+)+)",
    ),
)


def update_engines(
    paths: Paths, engines: Engines, settings: Settings | None = None
) -> Engines:
    """Update every engine; print a clickable changelog link on a version change.

    yt-dlp and gallery-dl have their own -U switches. megatools, mediafire_rs
    and gdown need a direct download / pip because they have no self-update
    flag; ffmpeg and Node.js come from winget. A failed update is reported and
    never stops the start, and an unchanged engine prints nothing.
    """
    targets = (
        ("yt-dlp", engines.yt, ["--ignore-config", "-U"]),
        ("gallery-dl", engines.gdl, ["--config-ignore", "-U"]),
    )
    for name, exe, update_args in targets:
        if not exe:
            continue
        before = _engine_version(exe, paths)
        run([exe, *update_args], cwd=paths.root)
        after = _engine_version(exe, paths)
        _announce_update(name, before, after)

    if engines.megadl:
        engines = _update_megatools(paths, engines, settings)
    if engines.mdrs:
        engines = _update_mediafire(paths, engines, settings)
    if engines.gdown:
        _update_gdown(paths, engines.gdown)
    if settings is not None:
        _update_winget_tools(paths)
    return engines


def _announce_update(name: str, before: str, after: str) -> None:
    if not before or not after or before == after:
        return
    url = ENGINE_CHANGELOG.get(name)
    print(paint.green(f"{name} {before} -> {after}"))
    if url:
        print(paint.darkgray("  changelog: ") + paint.link(url, url))


def _engine_version(exe: str, paths: Paths) -> str:
    rc, text = run([exe, "--version"], cwd=paths.root)
    if rc != 0:
        return ""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return lines[-1] if lines else ""


def _tool_version(
    exe: str,
    paths: Paths,
    *,
    args: tuple[str, ...] = ("--version",),
    pattern: str,
) -> str:
    rc, text = run([exe, *args], cwd=paths.root)
    if rc != 0:
        return ""
    found = re.search(pattern, text, re.IGNORECASE)
    return found.group(1) if found else ""


def _http_get(
    url: str, *, timeout: float = 30.0, headers: dict[str, str] | None = None
) -> bytes:
    request = urllib.request.Request(
        url,
        headers={"User-Agent": f"dredge/{__version__}", **(headers or {})},
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read()


def _version_key(text: str) -> tuple[int, ...]:
    return tuple(int(number) for number in re.findall(r"\d+", text))


def _same_version(left: str, right: str) -> bool:
    return _version_key(left) == _version_key(right)


def _tool_root(config_value: str | Path | None, exe: str) -> Path:
    if config_value:
        configured = Path(config_value)
        if configured.is_dir():
            return configured
        if configured.is_file():
            return configured.parent
    exe_path = Path(exe)
    return exe_path.parent.parent if exe_path.parent.name else exe_path.parent


def _install_zip_tool(
    payload: bytes,
    install_root: Path,
    exe_name: str,
    paths: Paths,
    *,
    version_args: tuple[str, ...],
    version_pattern: str,
    expected: str,
) -> str:
    """Unpack a release zip, verify its exe, and swap it into ``install_root``.

    The new copy is validated in a temp folder first; the previous version
    folder is only removed after the new exe starts and answers with the
    wanted version. Returns the installed exe path.
    """
    staging = Path(tempfile.mkdtemp(prefix="dredge-update-"))
    try:
        unpacked = staging / "unpacked"
        (staging / "update.zip").write_bytes(payload)
        with zipfile.ZipFile(staging / "update.zip") as archive:
            archive.extractall(unpacked)
        exes = sorted(p for p in unpacked.rglob(exe_name) if p.is_file())
        if not exes:
            raise ValueError(f"{exe_name} is not in the update archive")
        new_exe = exes[0]
        got = _tool_version(
            str(new_exe), paths, args=version_args, pattern=version_pattern
        )
        if not got or not _same_version(got, expected):
            raise ValueError(
                f"downloaded {exe_name} reports {got or 'no version'}, "
                f"expected {expected}"
            )
        top = next(
            (p for p in unpacked.iterdir() if p.is_dir()), unpacked
        )
        install_root.mkdir(parents=True, exist_ok=True)
        target = install_root / top.name
        old_exes = [p for p in install_root.rglob(exe_name) if p.is_file()]
        backup = None
        if target.exists():
            backup = install_root / (target.name + ".old")
            if backup.exists():
                shutil.rmtree(backup)
            target.rename(backup)
        try:
            shutil.move(str(top), str(target))
        except Exception:
            if backup is not None and backup.exists() and not target.exists():
                backup.rename(target)
            raise
        for old in old_exes:
            folder = old.parent
            if folder == target or target in folder.parents:
                continue
            try:
                if folder == install_root:
                    old.unlink()
                else:
                    shutil.rmtree(folder)
            except OSError:
                pass
        if backup is not None:
            shutil.rmtree(backup, ignore_errors=True)
        final = next(
            (p for p in target.rglob(exe_name) if p.is_file()), target / exe_name
        )
        return str(final)
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def _update_megatools(
    paths: Paths, engines: Engines, settings: Settings | None
) -> Engines:
    exe = engines.megadl
    if not exe or sys.platform != "win32":
        return engines
    pattern = r"megatools\s+(\d+(?:\.\d+)+)"
    before = _tool_version(
        exe, paths, args=("dl", "--version"), pattern=pattern
    )
    try:
        release = _http_get(MEGATOOLS_LATEST).decode("utf-8", "replace").strip()
        match = re.match(r"megatools-(\d+\.\d+\.\d+)", release)
        if not release or not match:
            return engines
        latest = match.group(1)
        if before and _version_key(before) >= _version_key(latest):
            return engines
        payload = _http_get(
            MEGATOOLS_BUILD.format(release=release), timeout=120.0
        )
        root = _tool_root(settings.megatools if settings else None, exe)
        new_exe = _install_zip_tool(
            payload, root, "megatools.exe", paths,
            version_args=("dl", "--version"), version_pattern=pattern,
            expected=latest,
        )
    except Exception as exc:  # noqa: BLE001 - an offline start must still work
        print(paint.yellow(f"  megatools update skipped: {exc}"))
        return engines
    after = _tool_version(
        new_exe, paths, args=("dl", "--version"), pattern=pattern
    )
    _announce_update("megatools", before, after or latest)
    return replace(engines, megadl=new_exe)


def _update_mediafire(
    paths: Paths, engines: Engines, settings: Settings | None
) -> Engines:
    exe = engines.mdrs
    if not exe or sys.platform != "win32":
        return engines
    pattern = r"mediafire_rs\s+(\d+(?:\.\d+)+)"
    before = _tool_version(exe, paths, pattern=pattern)
    try:
        data = json.loads(
            _http_get(
                MDRS_RELEASE_API,
                headers={"Accept": "application/vnd.github+json"},
            ).decode("utf-8", "replace")
        )
        latest = str(data.get("tag_name") or "").lstrip("v")
        if not latest:
            return engines
        if before and _version_key(before) >= _version_key(latest):
            return engines
        asset = next(
            (
                str(item.get("browser_download_url") or "")
                for item in data.get("assets", [])
                if item.get("name") == "mdrs-windows-x64.zip"
            ),
            "",
        )
        if not asset:
            return engines
        payload = _http_get(asset, timeout=120.0)
        root = _tool_root(settings.mediafire if settings else None, exe)
        new_exe = _install_zip_tool(
            payload, root, "mdrs.exe", paths,
            version_args=("--version",), version_pattern=pattern,
            expected=latest,
        )
    except Exception as exc:  # noqa: BLE001 - an offline start must still work
        print(paint.yellow(f"  mediafire_rs update skipped: {exc}"))
        return engines
    after = _tool_version(new_exe, paths, pattern=pattern)
    _announce_update("mediafire_rs", before, after or latest)
    return replace(engines, mdrs=new_exe)


def _update_gdown(paths: Paths, exe: str) -> None:
    pattern = r"gdown\s+(\d+(?:\.\d+)+)"
    before = _tool_version(exe, paths, pattern=pattern)
    try:
        data = json.loads(
            _http_get(GDOWN_PYPI_API).decode("utf-8", "replace")
        )
        latest = str(data.get("info", {}).get("version") or "")
        if not latest or (before and _version_key(before) >= _version_key(latest)):
            return
        run(
            [
                sys.executable, "-m", "pip", "install", "--upgrade",
                "--disable-pip-version-check", "--quiet", "gdown",
            ],
            cwd=paths.root,
            timeout=300.0,
        )
    except Exception as exc:  # noqa: BLE001 - an offline start must still work
        print(paint.yellow(f"  gdown update skipped: {exc}"))
        return
    after = _tool_version(exe, paths, pattern=pattern)
    _announce_update("gdown", before, after or latest)


def _is_admin() -> bool:
    if sys.platform != "win32":
        return False
    try:
        import ctypes

        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:  # noqa: BLE001
        return False


def _needs_elevation(exe: str) -> bool:
    """True when the exe sits in Program Files/Windows and needs UAC."""
    resolved = Path(exe)
    try:
        resolved = resolved.resolve()
    except OSError:
        pass
    path = str(resolved).lower()
    bases = (
        os.environ.get("ProgramFiles", r"C:\Program Files"),
        os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"),
        os.environ.get("SystemRoot", r"C:\Windows"),
    )
    return any(path.startswith(base.lower()) for base in bases if base)


def _update_winget_tools(paths: Paths) -> None:
    if sys.platform != "win32":
        return
    winget = shutil.which("winget")
    if not winget:
        return
    admin = _is_admin()
    for name, package_id, exe_name, version_args, pattern in WINGET_TOOLS:
        exe = resolve_engine(exe_name, "")
        if not exe:
            continue
        # A machine-scope package (Node.js in Program Files) would raise a UAC
        # prompt from the silent installer; skip it unless Dredge is elevated.
        if not admin and _needs_elevation(exe):
            continue
        before = _tool_version(
            exe, paths, args=version_args, pattern=pattern
        )
        try:
            run(
                [
                    winget, "upgrade", "--id", package_id, "--exact",
                    "--silent", "--accept-package-agreements",
                    "--accept-source-agreements", "--disable-interactivity",
                ],
                cwd=paths.root,
                timeout=300.0,
            )
        except Exception as exc:  # noqa: BLE001 - an offline start must still work
            print(paint.yellow(f"  {name} update skipped: {exc}"))
            continue
        after = _tool_version(
            exe, paths, args=version_args, pattern=pattern
        )
        _announce_update(name, before, after)


# Release pages rather than Changelog.md: they show the newest notes first and
# work whatever the tag format is (yt-dlp tags by date, gallery-dl by version).
ENGINE_CHANGELOG = {
    "yt-dlp": "https://github.com/yt-dlp/yt-dlp/releases",
    "gallery-dl": "https://github.com/mikf/gallery-dl/releases",
    "megatools": "https://xff.cz/megatools/builds/NEWS",
    "mediafire_rs": "https://github.com/NicKoehler/mediafire_rs/releases",
    "gdown": "https://github.com/wkentaro/gdown/releases",
    "ffmpeg": "https://www.gyan.dev/ffmpeg/builds/#release-builds",
    "Node.js": "https://nodejs.org/en/blog/release",
}


def sort_records(paths: Paths) -> None:
    """Put queue/fail/offline/skip in alphabetical order at startup.

    Only the URL lines are sorted, case-insensitively; comments stay at the
    top and blank lines are dropped.
    """
    for path in (paths.queue, paths.fail, paths.offline, paths.skip):
        try:
            raw = path.read_text(encoding="utf-8-sig", errors="replace").splitlines()
        except OSError:
            continue
        urls = [
            line.strip() for line in raw
            if line.strip() and not line.strip().startswith("#")
        ]
        if not urls:
            continue
        def _sort_key(line: str) -> tuple[str, int, str]:
            url, _, spec = line.partition("\t")
            # The same URL can be queued plain and with an author folder; the
            # line with the folder must sort first or the plan drops it as a
            # duplicate and the download lands under the site's default name.
            return (url.casefold(), 0 if spec else 1, line.casefold())

        ordered = sorted(urls, key=_sort_key)
        comments = [line for line in raw if line.strip().startswith("#")]
        if ordered == urls and not comments:
            continue
        text = "".join(line + "\r\n" for line in comments + ordered)
        try:
            path.write_text(text, encoding="utf-8", newline="")
        except OSError:
            pass


def clean_staging(dest: Path) -> None:
    """Remove ``~dl-laneN`` / ``~fh-laneN`` folders left by a killed worker.

    File-host downloads now write into the destination itself, so these are
    only the in-destination staging folders from older versions.
    """
    folder = Path(dest)
    if not folder.is_dir():
        return
    for stale in folder.glob("~*lane*"):
        if not stale.is_dir() or not (stale.name.startswith("~dl-lane")
                                      or stale.name.startswith("~fh-lane")):
            continue
        try:
            size = sum(f.stat().st_size for f in stale.rglob("*") if f.is_file())
            print(paint.darkgray(
                f"    clearing leftover staging folder {stale.name} ({size / 1024**2:.1f} MB)"
            ))
        except OSError:
            pass
        shutil.rmtree(stale, ignore_errors=True)


def run_probe(
    runtime: Runtime, knowledge: Knowledge, engines: Engines, *, files: bool
) -> int:
    """``--probe`` / menu 1 -> 5: list pages, queue new items, keep downloads paused."""
    return run_mode(runtime, knowledge, engines, files=files)


def run_worker(
    paths: Paths,
    settings: Settings,
    knowledge: Knowledge,
    engines: Engines,
    args: argparse.Namespace,
) -> int:
    """``--worker``: one URL, the whole tier chain, one verdict file."""
    if not args.url:
        print("--worker needs --url")
        return 2
    paths.ensure()
    worker = Worker(
        paths,
        settings,
        engines,
        knowledge,
        filehosts=load_domains(paths.filehosts),
        shorteners=load_domains(paths.shorteners),
    )
    verdict = worker.download(
        args.url,
        dest=Path(args.dest) if args.dest else None,
        flat=args.flat,
        ignore_records=args.ignore_records,
        refresh=bool(args.refresh),
        lane_log=args.lane_log or None,
        result=args.result or None,
        archive=args.archive or None,
    )
    print(verdict)
    return 0


def run_refresh(
    runtime: Runtime,
    knowledge: Knowledge,
    engines: Engines,
    urls: list[str],
    *,
    merge: bool = True,
) -> int:
    """``--refresh``: re-check a post against gallery-dl's archive.

    The TSV is not consulted, but gallery-dl's archive is. With the default
    position key (``{service}_{user}_{id}_{num}``), files already archived are
    skipped and new positions download; a file replaced at the same position is
    not detected. Local files and sidecars are never read, so a deleted file
    does not come back.
    """
    paths = runtime.paths
    settings = runtime.settings
    if not settings.dry_run:
        state.update_archive_sets(runtime, knowledge)
    worker = Worker(
        paths, settings, engines, knowledge,
        filehosts=load_domains(paths.filehosts),
        shorteners=load_domains(paths.shorteners),
    )
    lane_log = paths.logs / "refresh.log"
    result = paths.logs / "refresh.result"
    lane_archive = paths.logs / "refresh.archive"
    ok = 0
    for url in urls:
        for stale in (result, lane_archive):
            try:
                stale.unlink()
            except OSError:
                pass
        print(f"{_ts()} {paint.darkgray(f'refresh: {url}')}")
        verdict = worker.download(
            url, refresh=True, lane_log=lane_log, result=result,
            archive=lane_archive,
        )
        try:
            rows = [
                line.strip() for line in lane_archive.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
        except OSError:
            rows = []
        if rows and not settings.dry_run:
            append_pending(paths.fold_pending, rows)
            if merge:
                merge_pending(
                    paths.fold_pending, paths.archive,
                    runtime.seen, runtime.archived, knowledge,
                )
        if verdict.startswith("OK|"):
            ok += 1
            _clear_failure(paths, knowledge, url)
        url_text = (
            paint.lightgreen(url) if verdict.startswith("OK|") else paint.lightred(url)
        )
        print(f"{_ts()} {verdict}  {url_text}")
    if ok:
        state.update_failed_set(runtime, knowledge)
    return 0 if ok == len(urls) else 1


def _clear_failure(paths: Paths, knowledge: Knowledge, url: str) -> None:
    """A successful refresh resolves a previous failure record."""
    key = knowledge.canon(url)
    for path in (paths.fail, paths.offline):
        lines = records.read_lines(path)
        kept = [
            line for line in lines
            if knowledge.canon(split_line(line)[0]) != key
        ]
        if len(kept) != len(lines):
            records.write_lines(path, kept)


def _space_available(settings: Settings) -> bool:
    """True when some destination drive has ``dest_fallback_below_gb`` free."""
    roots = {
        str(Path(dest.path).anchor or dest.path)
        for dest in settings.destinations.values()
    }
    roots.update(f"{drive}\\" for drive in settings.dest_fallback)
    return any(free_gb(root) >= settings.dest_fallback_below_gb for root in roots)


def _finish_when_done(runtime: Runtime, reason: str) -> bool:
    """Do the run-only "when done" choice; ``True`` when the run must end.

    Fires when the queue is empty or no destination drive has room. ``off``
    returns ``False`` so the caller keeps waiting, exactly as before the choice
    existed. A sleep is one per run: the choice turns itself off before the
    machine suspends, so a wake that still finds the queue empty goes back to
    waiting instead of sleeping again.
    """
    action = runtime.when_done
    if action == "off":
        return False
    if action == "close":
        print(f"{_ts()} {paint.yellow(f'{reason} - closing Dredge and the web interface.')}")
        state.request_panel_stop(runtime.paths)
        return True
    if action == "sleep":
        runtime.when_done = "off"
        state.write_runtime_options(runtime)
        print(f"{_ts()} {paint.yellow(f'{reason} - putting the computer to sleep.')}")
        if power.sleep_now():
            print(f"{_ts()} {paint.darkgray('awake again.')}")
        else:
            print(f"{_ts()} {paint.red('could not suspend this machine.')}")
        return False
    if action == "shutdown":
        print(f"{_ts()} {paint.yellow(f'{reason} - shutting the computer down.')}")
        if power.shutdown_now():
            return True
        print(f"{_ts()} {paint.red('could not shut this machine down.')}")
        return False
    return False


def run_loop(runtime: Runtime, knowledge: Knowledge, engines: Engines) -> int:
    """The pass loop: one pass, then wait for the next queue line."""
    paths = runtime.paths
    settings = runtime.settings
    opened: list[bool] = []

    def open_menu() -> None:
        if opened:
            return
        opened.append(True)
        state.reload_knowledge(runtime, knowledge)
        was_paused = paths.paused.exists()
        try:
            show_dredge_menu(
                runtime, knowledge,
                probe_files=lambda: run_probe(runtime, knowledge, engines, files=True),
            )
        finally:
            opened.clear()
            # The menu clears the screen: say where the run stands again, so
            # coming back to a paused queue is not a blank prompt.
            if was_paused and paths.paused.exists():
                print(f"{_ts()} {paint.yellow(PAUSED_MESSAGE)}")

    def toggle() -> None:
        try:
            paused, message = toggle_paused(runtime, knowledge)
        except OSError as exc:
            print(f"{_ts()} {paint.red(f'pause failed: {exc}')}")
            return
        color = paint.yellow if paused else paint.green
        print(f"{_ts()} {color(message)}")

    def pause(seconds: float) -> None:
        menu.wait(seconds, open_menu, on_pause=toggle)
        # The panel writes its switches while the engine may be idle or
        # paused; pick them up on every tick, not only when the next pass
        # happens to start.
        state.refresh_live_options(runtime)

    def wait_for_space() -> None:
        """Pause the run until a drive has room again - no exit, no new pass."""
        threshold = settings.dest_fallback_below_gb
        message = f"paused - no drive has {threshold:.0f}+ GB free; checking every 60 s."
        print(f"{_ts()} {paint.yellow(message)}")
        while True:
            if not read_queue(paths.queue):
                return              # nothing left to download
            if _space_available(settings):
                print(f"{_ts()} {paint.green('space available - resuming.')}")
                return
            if paths.paused.exists():
                return              # a manual pause takes over from here
            pause(60.0)

    if not settings.dry_run:
        state.update_archive_sets(runtime, knowledge)
    state.update_failed_set(runtime, knowledge)

    state.migrate_clipboard(paths)
    capture = _start_capture(runtime)
    # "Close Dredge and the web interface" (and a successful shutdown) must end
    # the process, not leave the console sitting at the prompt below.
    closed = False

    while True:
        state.refresh_live_options(runtime)
        if paths.paused.exists():
            if not runtime.pause_shown:
                print(f"{_ts()} {paint.yellow(PAUSED_MESSAGE)}")
                runtime.pause_shown = True
                # A pause can last hours: the rows of the downloads that just
                # finished belong in downloads.tsv before the files are edited.
                flush_archive(runtime, knowledge)
            if settings.once:
                break
            pause(1.0)
            continue
        runtime.pause_shown = False
        # Re-read dredge.conf at the pass boundary (this is also the moment a
        # resume from pause lands): saved panel settings apply without a restart,
        # while CLI flags and live run-only switches stay as they are.
        state.reload_settings(runtime)
        state.reload_knowledge(runtime, knowledge)
        settings = runtime.settings
        state.refresh_live_options(runtime)

        stats = run_pass(runtime, knowledge, engines)
        if stats is None:
            if settings.once or settings.dry_run:
                print(paint.darkgray("Queue is empty."))
                break
            if _finish_when_done(runtime, "the queue is empty"):
                closed = True
                break
            # Queue is done: pause instead of polling queue.txt for changes.
            # Adding links to the queue does not auto-resume - press P or use
            # the panel's Resume, which restarts the loop from the new queue.
            paths.paused.parent.mkdir(parents=True, exist_ok=True)
            paths.paused.touch()
            runtime.pause_shown = True
            print(
                f"{_ts()} {paint.darkgray('queue is empty - paused. Add links, then resume (P).')}"
            )
            continue
        if settings.once or settings.dry_run:
            break
        if stats.stopped_for_space:
            # No drive has room. Hold the queue here instead of ending the run
            # or starting a pass that cannot write anything: the check repeats
            # until a drive has room again, and Dredge resumes by itself.
            # Read the choice from ``runtime`` and not from the ``settings``
            # captured above: the menu and the panel can change it while the
            # run is going, and ``_fallback`` may have replaced the object
            # since.
            state.refresh_live_options(runtime)
            if _finish_when_done(runtime, "no drive has room"):
                closed = True
                break
            wait_for_space()

    if capture:
        capture.stop()

    if closed:
        return 0
    if not settings.no_prompt and sys.stdin is not None and sys.stdin.isatty():
        try:
            input("Press Enter to close")
        except EOFError:
            pass
    return 0


def _stage_message(urls: list[str]) -> str:
    """The console line for a copy that landed in clipboard.txt."""
    if len(urls) == 1:
        url = urls[0].split("\t")[0]
        return f"{url} added to clipboard.txt."
    return f"{len(urls)} URL(s) added to clipboard.txt."


def _switch_on(value: object) -> bool:
    """A config on/off string; missing/off-like values are off."""
    return str(value or "").strip().lower() not in ("", "off", "no", "false", "0")


def _start_capture(runtime: Runtime) -> clipboard.Capture | None:
    """Start the clipboard watcher that feeds data/clipboard.txt, when enabled."""
    settings = runtime.settings
    if settings.dry_run or settings.no_capture:
        return None
    if not clipboard.available():
        message = (
            "clipboard capture off: pyperclip is not installed "
            "(pip install pyperclip, or queue links by hand)."
        )
        print(f"{_ts()} {paint.yellow(message)}")
        return None

    def _staged(urls: list[str]) -> None:
        """Say it as it happens: a copy lands in clipboard.txt, not in the queue."""
        print(f"{_ts()} {paint.cyan(_stage_message(urls))}", flush=True)

    def _duplicates(urls: list[str]) -> None:
        """A copy the file already has is dropped; say so instead of silence."""
        if len(urls) == 1:
            url = urls[0].split("\t")[0]
            message = (
                f"clipboard: skipped the duplicate copy of {url} "
                "(already staged in clipboard.txt)."
            )
        else:
            message = (
                f"clipboard: skipped {len(urls)} duplicate URL(s) "
                "(already staged in clipboard.txt)."
            )
        print(f"{_ts()} {paint.yellow(message)}", flush=True)
        state.write_clipboard_notice(runtime.paths, message)

    capture = clipboard.Capture(
        runtime.paths.clipboard, on_added=_staged, on_duplicate=_duplicates,
        enabled=lambda: not runtime.settings.no_capture
        and _switch_on(runtime.settings.clipboard_monitor),
    )
    capture.start()
    if _switch_on(settings.clipboard_monitor):
        message = (
            "clipboard capture on: a copied URL waits in clipboard.txt until you "
            "queue it (panel)."
        )
        print(f"{_ts()} {paint.darkgray(message)}")
    else:
        message = (
            "clipboard monitoring off: turn it on in the panel's Options tab "
            "(applies immediately)."
        )
        print(f"{_ts()} {paint.darkgray(message)}")
    return capture


def _ts() -> str:
    """The ``[HH:MM:SS]`` terminal prefix, blue."""
    return paint.blue(f"[{_clock()}]")


def _clock() -> str:
    return time.strftime("%H:%M:%S")


if __name__ == "__main__":
    raise SystemExit(main())
