"""Expand clipboard container URLs into their constituent rows on queueing.

This is the library behind the Clipboard tab's Probe mode toggle. A copied
URL still lands in ``clipboard.txt`` untouched; when it is queued while Probe
mode is on, the panel asks this module for the URLs it contains. A MEGA folder
link is listed with ``megatools dl --list``; other pages are listed with
``gallery-dl -g`` (direct file URLs) or yt-dlp. yt-dlp's default is the item
page URL (a playlist or profile becomes its video links) with the video title
in the referrer column, not signed media URLs. When an expansion is found the
returned lines replace the container line in ``clipboard.txt`` for review.
Nothing here queues or downloads anything.

Result lines keep the panel's three-column clipboard format:

    <url>  <folder>  <referrer>

The folder column keeps any destination already on the copied line (such as a
sidecar's ``Author\\Post``) and appends the server directory. MEGA's server
directory keeps the root folder handle (``MMD_upload [hAs0RTyT]``) and the
subfolder path below it. gallery-dl file rows put only the filename in the
referrer column (the rest is already in the folder column); folder rows have
no referrer. yt-dlp item rows use the video title as referrer.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import unquote, urlsplit

from . import probe, records
from .config import Paths
from .destinations import (
    mega_folder_dir,
    mega_link_parts,
    mega_listing_entries,
)
from .engines import Engines, run
from .sites import SiteRule
from .urls import Knowledge

Runner = Callable[[Sequence[str], str | Path], tuple[int, str]]

_UNSAFE_SEGMENT = re.compile(r'[\\/:*?"<>|]')


def _default_runner(args: Sequence[str], cwd: str | Path) -> tuple[int, str]:
    return run(args, cwd=cwd, timeout=180)


def _url_key(url: str) -> str:
    return (url or "").strip().rstrip("/")


def _safe_segment(value: str) -> str:
    return _UNSAFE_SEGMENT.sub("_", value).strip().rstrip(" .")


def _norm_folder(value: str) -> str:
    return (value or "").strip().strip("\"'").replace("\\", "/").strip("/")


def _join_folder(base: str, relative: str) -> str:
    base_norm = _norm_folder(base)
    relative_norm = (relative or "").strip("/")
    trailing = "/" if (relative or "").endswith("/") else ""
    if not base_norm:
        return relative_norm + trailing if relative_norm else ""
    if not relative_norm:
        return base_norm
    base_parts = [part for part in base_norm.split("/") if part]
    rel_parts = [part for part in relative_norm.split("/") if part]
    overlap = 0
    for size in range(min(len(base_parts), len(rel_parts)), 0, -1):
        if [part.casefold() for part in base_parts[-size:]] == [
            part.casefold() for part in rel_parts[:size]
        ]:
            overlap = size
            break
    merged = base_parts + rel_parts[overlap:]
    return "/".join(merged) + trailing


def _clipboard_line(url: str, folder: str, referrer: str) -> str:
    if referrer:
        return f"{url}\t{folder}\t{referrer}"
    return f"{url}\t{folder}" if folder else url


def _root_folder_url(url: str, root_handle: str, root_key: str) -> str:
    parsed = urlsplit(url)
    scheme = parsed.scheme or "https"
    netloc = parsed.netloc or "mega.nz"
    return f"{scheme}://{netloc}/folder/{root_handle}#{root_key}"


def _mega_listing(
    root_url: str,
    *,
    root_handle: str,
    root_key: str,
    paths: Paths,
    engines: Engines,
    runner: Runner,
    cache: dict | None,
) -> list[tuple[str, str]]:
    key = ("mega", root_handle, root_key)
    if cache is not None and key in cache:
        return cache[key]
    if not engines.megadl:
        rows: list[tuple[str, str]] = []
    else:
        rc, text = runner(
            [engines.megadl, "dl", "--list", "--no-ask-password", root_url],
            paths.root,
        )
        rows = mega_listing_entries(text) if rc == 0 else []
    if cache is not None:
        cache[key] = rows
    return rows


def _expand_mega(
    url: str,
    dest: str,
    *,
    paths: Paths,
    engines: Engines,
    runner: Runner,
    cache: dict | None,
) -> list[str]:
    parts = mega_link_parts(url)
    if not parts:
        return []
    root_handle, root_key, kind, child = parts
    if kind == "file" or not engines.megadl:
        return []
    root_url = _root_folder_url(url, root_handle, root_key)
    rows = _mega_listing(
        root_url,
        root_handle=root_handle,
        root_key=root_key,
        paths=paths,
        engines=engines,
        runner=runner,
        cache=cache,
    )
    if not rows:
        return []

    root_name = ""
    for link, path in rows:
        link_parts = mega_link_parts(link)
        if (
            link_parts
            and link_parts[2] == ""
            and path.endswith("/")
            and "/" not in path.strip("/")
        ):
            root_name = path.strip("/")
            break
    if not root_name:
        return []
    root_label = mega_folder_dir(root_name, root_handle)
    if not root_label:
        return []

    selected_path = ""
    if kind == "folder" and child:
        wanted = child.casefold()
        for link, path in rows:
            link_parts = mega_link_parts(link)
            if (
                link_parts
                and link_parts[2] == "folder"
                and link_parts[3].casefold() == wanted
                and path.endswith("/")
            ):
                selected_path = path
                break
        if not selected_path:
            return []

    input_key = _url_key(url)
    out: list[str] = []
    for link, path in rows:
        if _url_key(link) == input_key:
            continue
        if selected_path:
            if not path.startswith(selected_path):
                continue
            if path.strip("/") == selected_path.strip("/"):
                continue
        trimmed = path.strip("/")
        if not trimmed:
            continue
        path_parts = [part for part in trimmed.split("/") if part]
        if not path_parts:
            continue
        if path_parts[0] == root_name:
            path_parts[0] = root_label
        else:
            path_parts.insert(0, root_label)
        is_folder = path.endswith("/")
        folder_parts = path_parts if is_folder else path_parts[:-1]
        if folder_parts:
            folder_parts = [folder_parts[0]] + [
                _safe_segment(part) or part for part in folder_parts[1:]
            ]
        relative = "/".join(folder_parts)
        if is_folder:
            relative += "/"
        folder = _join_folder(dest, relative)
        if is_folder:
            out.append(_clipboard_line(link, folder, ""))
        else:
            filename = trimmed.rsplit("/", 1)[-1]
            out.append(_clipboard_line(link, folder, filename))
    return out


def _clean_text(value: str) -> str:
    return value.replace("\t", " ").replace("\r", " ").replace("\n", " ").strip()


def _missing_title(title: str) -> bool:
    return not title.strip() or title.strip() == "NA"


def _yt_page_items(
    url: str,
    *,
    paths: Paths,
    engines: Engines,
    runner: Runner,
) -> list[tuple[str, str, str]]:
    """``(url, title, author)`` item page rows from yt-dlp, if any.

    The flat listing is tried first (seconds); a non-flat simulation is only
    used when the flat listing produced no entries. Entries whose title the
    extractor left empty (Iwara profile listings only carry URLs) get their
    title from a per-item yt-dlp metadata call, several at a time.
    """
    template = (
        "%(webpage_url)s\t%(uploader,creator,channel,artist|)s\t"
        "%(title,alt_title|)s"
    )
    base_args = [
        engines.yt or "yt-dlp",
        "--ignore-config",
        "--config-locations", str(paths.ytdlp_conf),
        "--no-download-archive",
        "--simulate",
        "--skip-download",
        "--no-warnings",
        "--print", template,
    ]
    items: list[tuple[str, str, str]] = []
    for flat in (True, False):
        args = list(base_args)
        if flat:
            args.append("--flat-playlist")
        args.append(url)
        _rc, text = runner(args, paths.root)
        items = []
        for line in text.splitlines():
            parts = line.strip().split("\t")
            if not parts or not parts[0].lower().startswith(("http://", "https://")):
                continue
            title = _clean_text(parts[2]) if len(parts) > 2 else ""
            author = _clean_text(parts[1]) if len(parts) > 1 else ""
            items.append((parts[0].strip(), title, author))
        if items:
            break
    return _fill_missing_titles(items, paths=paths, engines=engines, runner=runner)


def _fill_missing_titles(
    items: list[tuple[str, str, str]],
    *,
    paths: Paths,
    engines: Engines,
    runner: Runner,
) -> list[tuple[str, str, str]]:
    missing = [
        index for index, (_, title, _) in enumerate(items) if _missing_title(title)
    ]
    if not missing:
        return items

    def fetch(item_url: str) -> tuple[str, str]:
        args = [
            engines.yt or "yt-dlp",
            "--ignore-config",
            "--config-locations", str(paths.ytdlp_conf),
            "--no-download-archive",
            "--simulate",
            "--skip-download",
            "--no-warnings",
            "--no-playlist",
            "--print", "%(title,alt_title|)s\t%(uploader,creator,channel,artist|)s",
            item_url,
        ]
        try:
            _rc, text = runner(args, paths.root)
        except Exception:  # noqa: BLE001 - one failed title lookup keeps the row
            return "", ""
        for line in text.splitlines():
            parts = line.strip().split("\t")
            title = parts[0].strip() if parts else ""
            author = parts[1].strip() if len(parts) > 1 else ""
            if title and title != "NA":
                return _clean_text(title), _clean_text(author)
        return "", ""

    updated = list(items)
    workers = min(8, len(missing))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(lambda index: fetch(items[index][0]), missing))
    for index, (title, author) in zip(missing, results, strict=True):
        item_url, old_title, old_author = updated[index]
        updated[index] = (item_url, title or old_title, old_author or author)
    return updated


def _direct_referrer(url: str, title: str = "") -> str:
    parsed = urlsplit(url)
    path = unquote(parsed.path).lstrip("/")
    if path and path != "/":
        return path
    if title:
        return title
    return parsed.netloc


def _rows_to_lines(
    input_url: str,
    rows: list[tuple[str, str, str]],
    dest: str,
    *,
    title_referrer: bool,
) -> list[str]:
    if not rows:
        return []
    base = _norm_folder(dest)
    author = next((who.strip() for _, _, who in rows if who.strip()), "")
    if not base and author:
        base = _safe_segment(author)
    out: list[str] = []
    seen: set[str] = set()
    input_key = _url_key(input_url)
    for item_url, title, _who in rows:
        key = _url_key(item_url)
        if not key or key == input_key or key in seen:
            continue
        seen.add(key)
        referrer = _clean_text(title) if title_referrer else ""
        if not referrer or referrer == "NA":
            referrer = _direct_referrer(item_url, title)
        out.append(_clipboard_line(item_url, base, referrer))
    return out


def _expand_engines(
    url: str,
    dest: str,
    *,
    rule: SiteRule | None,
    paths: Paths,
    engines: Engines,
    runner: Runner,
) -> list[str]:
    if not engines.gdl and not engines.yt:
        return []
    if rule and rule.list:
        path = urlsplit(url).path
        try:
            listed = bool(path and re.search(rule.list, path))
        except re.error:
            listed = False
        if not listed:
            # A leaf page on a site whose listing rule is yt-dlp's (a single
            # video): queue the page itself, never its signed media URLs.
            return []
        if not engines.yt:
            return []
        try:
            rows = _yt_page_items(url, paths=paths, engines=engines, runner=runner)
        except Exception:  # noqa: BLE001 - a failed probe falls back to queueing
            return []
        return _rows_to_lines(url, rows, dest, title_referrer=True)
    if engines.gdl:
        try:
            found = probe.gdl_file_urls(
                url, paths=paths, engines=engines, runner=runner
            )
        except Exception:  # noqa: BLE001 - a failed probe falls back to queueing
            found = []
        if found:
            rows = [(item.url, item.title, "") for item in found]
            return _rows_to_lines(url, rows, dest, title_referrer=False)
    if engines.yt:
        try:
            rows = _yt_page_items(url, paths=paths, engines=engines, runner=runner)
        except Exception:  # noqa: BLE001
            rows = []
        if rows:
            return _rows_to_lines(url, rows, dest, title_referrer=True)
    return []


def expand_line(
    paths: Paths,
    knowledge: Knowledge,
    engines: Engines,
    line: str,
    *,
    runner: Runner | None = None,
    cache: dict | None = None,
) -> list[str]:
    """Clipboard lines produced by expanding one clipboard line, or ``[]``.

    The input line itself is never returned; when there is nothing to expand
    the caller queues the original line unchanged.
    """
    url, dest, _referrer = records.split_fields(line)
    if not url:
        return []
    run_fn = runner or _default_runner
    rule = knowledge.rule(url) if knowledge is not None else None
    if rule and rule.engine == "megadl":
        return _expand_mega(
            url, dest, paths=paths, engines=engines, runner=run_fn, cache=cache
        )
    if rule and rule.engine in ("mdrs", "gdown", "onedrive"):
        return []
    return _expand_engines(
        url, dest, rule=rule, paths=paths, engines=engines, runner=run_fn
    )
