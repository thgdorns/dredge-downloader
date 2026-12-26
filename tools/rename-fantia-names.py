#!/usr/bin/env python3
"""Rename existing Fantia downloads to names from the Fantia post API.

gallery-dl's Fantia default filename template was
``{post_id}_{file_id}.{extension}``. The active config now uses
``{post_id}_{filename}.{extension}``, where ``filename`` comes from the content
filename Fantia gives for attachments or from the file URL (photos and thumbs).

This tool walks the Fantia author/post folders under the default destination,
reads the same metadata gallery-dl uses from ``/api/v1/posts/<id>`` with the
configured cookies, and renames old files in place. A compact metadata cache in
``data/state/fantia-rename-cache.jsonl`` lets an interrupted run resume.

Dry run by default. ``--apply`` renames files, appends each move to the undo
log (``data/rename-fantia-undo.tsv`` by default), and updates downloads.tsv.

    py tools\\rename-fantia-names.py --root D:\\Warez\\dredge
    py tools\\rename-fantia-names.py --root D:\\Warez\\dredge --apply
"""

from __future__ import annotations

import argparse
import concurrent.futures
import html
import http.cookiejar
import json
import os
import re
import shutil
import sys
import threading
import time
from collections import Counter
from pathlib import Path
from urllib.parse import unquote

import requests

ROOT = "https://fantia.jp"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)
EXTENSION_MAP = {
    "jpeg": "jpg",
    "jpe": "jpg",
    "jfif": "jpg",
    "jif": "jpg",
    "jfi": "jpg",
}
_INVALID = re.compile(r'[\\|/<>:"?*]')
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_OLD = re.compile(
    r"^(?P<pid>\d+)_(?P<fid>thumb|\d+)\.(?P<ext>[A-Za-z0-9]+)"
    r"(?P<part>\.part)?$"
)
_SKIP_DIRS = {"$RECYCLE.BIN", "System Volume Information"}


def _safe_console() -> None:
    for stream in (sys.stdout, sys.stderr):
        if stream is None:
            continue
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, OSError, ValueError):
            pass


def _destination(root: Path) -> Path:
    """The default destination from the live dredge.conf."""
    from dredge.config import Paths, Settings

    paths = Paths.from_root(root)
    settings = Settings.load(paths)
    destination = settings.destinations.get(settings.default_dest)
    if destination is not None:
        return Path(destination.path)
    return Path(settings.dest_default)


def _creators(root: Path) -> set[str]:
    """Author folder names used by Fantia rows in downloads.tsv."""
    records = root / "data" / "downloads.tsv"
    authors: set[str] = set()
    if not records.is_file():
        return authors
    for line in records.read_text(encoding="utf-8", errors="replace").splitlines():
        if "\tfantia.jp/posts/" not in line:
            continue
        fields = line.split("\t")
        if len(fields) >= 5 and fields[4].strip():
            authors.add(fields[4].strip())
    return authors


def _nameext_from_url(source: str) -> tuple[str, str]:
    """Same split as gallery-dl's text.nameext_from_url."""
    filename = unquote(source.partition("?")[0].rpartition("/")[2])
    name, _, ext = filename.rpartition(".")
    if name and len(ext) <= 16:
        return name, ext.lower()
    return filename, ""


def _content_files(content: dict) -> list[tuple[str, str]]:
    """(file_id, url_or_content_filename_source) for one post content."""
    files: list[tuple[str, str]] = []
    photos = content.get("post_content_photos")
    if isinstance(photos, list):
        for photo in photos:
            if not isinstance(photo, dict):
                continue
            url = (photo.get("url") or {}).get("original") or ""
            if url:
                files.append((str(photo.get("id", "")), url))
    download_uri = content.get("download_uri")
    if download_uri:
        url = str(download_uri)
        if url.startswith("/"):
            url = ROOT + url
        files.append((str(content.get("id", "")), url))
    if content.get("category") == "blog" and "comment" in content:
        comment = content.get("comment")
        if isinstance(comment, str):
            try:
                comment = json.loads(comment)
            except ValueError:
                comment = {}
        if isinstance(comment, dict):
            for op in comment.get("ops") or ():
                if not isinstance(op, dict):
                    continue
                insert = op.get("insert")
                if isinstance(insert, dict) and "fantiaImage" in insert:
                    img = insert["fantiaImage"]
                    if not isinstance(img, dict):
                        continue
                    url = ROOT + str(img.get("original_url", ""))
                    files.append((str(img.get("id", "")), url))
    return files


def _extract_metadata(payload: dict) -> dict[str, dict[str, str]]:
    """file_id -> {filename, extension} exactly as FantiaExtractor yields."""
    post = payload.get("post")
    if not isinstance(post, dict):
        raise TypeError("response has no post")
    contents = list(post.get("post_contents") or [])
    thumb = post.get("thumb") or {}
    try:
        thumb_url = thumb["original"]
    except (KeyError, TypeError):
        pass
    else:
        if thumb_url:
            contents.insert(0, {
                "id": "thumb",
                "category": "thumb",
                "download_uri": thumb_url,
            })
    out: dict[str, dict[str, str]] = {}
    for content in contents:
        if not isinstance(content, dict):
            continue
        content_filename = content.get("filename") or ""
        files = _content_files(content)
        if content.get("category") == "thumb":
            files = [(str(content.get("id", "")), str(content.get("download_uri", "")))]
        for file_id, source in files:
            if not file_id:
                continue
            name_source = content_filename or source
            if not name_source:
                continue
            filename, extension = _nameext_from_url(str(name_source))
            out.setdefault(file_id, {
                "filename": filename,
                "extension": extension,
            })
    return out


def _read_sidecar(
    path: Path, pid: str, fid: str,
) -> dict[str, str] | None:
    """filename/extension from a gallery-dl Fantia JSON sidecar."""
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig", errors="replace"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    if str(data.get("post_id", "")) != pid:
        return None
    if data.get("file_id") is not None and str(data.get("file_id")) != fid:
        return None
    filename = data.get("filename")
    extension = data.get("extension")
    if not isinstance(filename, str) or not filename:
        source = data.get("content_filename") or data.get("file_url") or ""
        if not source:
            return None
        filename, extension = _nameext_from_url(str(source))
    if not isinstance(extension, str):
        extension = str(extension or "")
    return {"filename": filename, "extension": extension}


def _parse_recycle_path(raw: bytes) -> str:
    """Original path from a Windows $I recycle-bin metadata file."""
    for offset in (28, 24):
        if len(raw) <= offset:
            continue
        text = raw[offset:].decode("utf-16le", errors="replace")
        text = text.split("\x00", 1)[0]
        if re.match(r"^[A-Za-z]:\\", text):
            return text
        index = text.find(":\\")
        if index > 0 and text[index - 1].isalpha():
            return text[index - 1:]
    return ""


def _recycle_sidecars(
    dest: Path,
    expected: dict[str, tuple[str, str]],
) -> tuple[dict[str, dict[str, dict[str, str]]], Counter]:
    """Read recycled gallery-dl JSON sidecars matching existing old files.

    Dredge's sidecar scan sends downloaded metadata sidecars to the recycle
    bin. They keep the metadata that named them, including ``filename`` and
    ``extension`` from the Fantia extractor, so no API calls are needed.
    """
    stats: Counter = Counter()
    result: dict[str, dict[str, dict[str, str]]] = {}
    if os.name != "nt" or not expected:
        return result, stats
    drive = Path(dest.anchor)
    bin_root = drive / "$Recycle.Bin"
    if not bin_root.is_dir():
        return result, stats
    candidates: list[tuple[str, str]] = []
    for sid in bin_root.iterdir():
        if not sid.is_dir():
            continue
        sid_path = str(sid)
        try:
            entries = os.scandir(sid)
        except OSError:
            continue
        with entries:
            for entry in entries:
                name = entry.name
                if not name.startswith("$I") or not name.lower().endswith(".json"):
                    continue
                try:
                    if not entry.is_file(follow_symlinks=False):
                        continue
                except OSError:
                    continue
                candidates.append((entry.path, sid_path))

    def read_item(item: tuple[str, str]):
        ipath, sid_path = item
        try:
            with open(ipath, "rb") as handle:
                raw = handle.read()
        except OSError:
            return None
        original = _parse_recycle_path(raw)
        if not original:
            return None
        key = os.path.normcase(original)
        pair = expected.get(key)
        if pair is None:
            return None
        timestamp = int.from_bytes(raw[16:24], "little") if len(raw) >= 24 else 0
        name = os.path.basename(ipath)
        return (
            key, timestamp, sid_path, "$R" + name[2:], pair[0], pair[1],
        )

    newest: dict[str, tuple[int, str, str, str, str]] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=16) as pool:
        for found in pool.map(read_item, candidates, chunksize=64):
            if found is None:
                continue
            key, timestamp, sid_path, r_name, pid, fid = found
            previous = newest.get(key)
            if previous is not None and previous[0] >= timestamp:
                continue
            newest[key] = (timestamp, sid_path, r_name, pid, fid)

    def read_sidecar(item):
        _key, (_ts, sid_path, r_name, pid, fid) = item
        info = _read_sidecar(Path(sid_path) / r_name, pid, fid)
        return pid, fid, info

    # Second pass: read only the matched sidecar contents.
    with concurrent.futures.ThreadPoolExecutor(max_workers=16) as pool:
        for pid, fid, info in pool.map(read_sidecar, newest.items()):
            if info is None:
                stats["unreadable R"] += 1
                continue
            result.setdefault(pid, {})[fid] = info
            stats["matched"] += 1
    return result, stats


def _load_cache(path: Path) -> tuple[dict[str, dict], set[str]]:
    data: dict[str, dict] = {}
    permanent: set[str] = set()
    if not path.is_file():
        return data, permanent
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            item = json.loads(line)
        except ValueError:
            continue
        post = str(item.get("post", ""))
        if not post:
            continue
        if item.get("error"):
            if str(item["error"]) in ("404", "410"):
                permanent.add(post)
            continue
        files = item.get("files")
        if isinstance(files, dict):
            data.setdefault(post, {}).update(files)
    return data, permanent


def _load_cookie_jar(cookies: Path) -> http.cookiejar.MozillaCookieJar:
    jar = http.cookiejar.MozillaCookieJar(str(cookies))
    jar.load(ignore_discard=True, ignore_expires=True)
    return jar


def _fetch_token(session: requests.Session) -> str:
    response = session.get(ROOT + "/", headers={"User-Agent": UA}, timeout=30)
    response.raise_for_status()
    match = re.search(r'name="csrf-token" content="([^"]+)"', response.text)
    if not match:
        raise RuntimeError("no csrf token on Fantia home page")
    return match.group(1)


def _fetch_metadata(
    posts: list[str],
    *,
    cache_path: Path,
    cookies: Path,
    workers: int,
    timeout: float,
    refresh: set[str] | None = None,
    rate: float = 1.5,
) -> tuple[dict[str, dict], Counter]:
    cache, permanent = _load_cache(cache_path)
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    refresh = refresh or set()
    todo = [
        p for p in posts
        if p not in permanent and (p not in cache or p in refresh)
    ]
    gate = _Gate(rate)
    stop = threading.Event()
    print(
        f"metadata: {len(cache)} cached, {len(todo)} to fetch"
        + (f", {len(permanent)} gone" if permanent else ""),
        flush=True,
    )
    results = Counter()
    if not todo:
        return cache, results

    jar = _load_cookie_jar(cookies)
    bootstrap = requests.Session()
    bootstrap.cookies.update(jar)
    token = _fetch_token(bootstrap)
    bootstrap.close()
    token_lock = threading.Lock()
    thread = threading.local()

    def session() -> requests.Session:
        sess = getattr(thread, "session", None)
        if sess is None:
            sess = requests.Session()
            sess.cookies.update(jar)
            sess.headers.update({"User-Agent": UA})
            thread.session = sess
        return sess

    def fetch_one(post: str) -> tuple[str, object]:
        nonlocal token
        sess = session()
        attempt = 0
        while attempt < 4:
            attempt += 1
            if not gate.acquire(stop):
                return post, ("error", "stopped")
            try:
                with token_lock:
                    current_token = token
                response = sess.get(
                    f"{ROOT}/api/v1/posts/{post}",
                    headers={
                        "Accept": "application/json, text/plain, */*",
                        "X-Requested-With": "XMLHttpRequest",
                        "X-CSRF-Token": current_token,
                    },
                    timeout=timeout,
                )
            except requests.RequestException as exc:
                if attempt == 4:
                    return post, ("error", f"network: {exc}")
                time.sleep(1.0 * attempt)
                continue
            if response.status_code == 200:
                try:
                    mapping = _extract_metadata(response.json())
                except (ValueError, KeyError, TypeError) as exc:
                    if attempt == 4:
                        return post, ("error", f"parse: {exc}")
                    time.sleep(1.0 * attempt)
                    continue
                return post, ("ok", mapping)
            if response.status_code in (429, 500, 502, 503, 504):
                if attempt == 4:
                    return post, ("error", str(response.status_code))
                try:
                    delay = float(response.headers.get("retry-after", ""))
                except ValueError:
                    delay = 2.0 * attempt
                time.sleep(max(1.0, delay))
                if response.status_code == 429 and attempt >= 4:
                    return post, ("error", str(response.status_code))
                continue
            if response.status_code in (403, 419, 422):
                # CSRF token may have been rotated on this session; try once
                # with a fresh token before giving up.
                try:
                    fresh = _fetch_token(sess)
                except (requests.RequestException, RuntimeError):
                    fresh = ""
                if fresh:
                    with token_lock:
                        token = fresh
                if attempt < 4:
                    time.sleep(0.5)
                    continue
            if response.status_code in (404, 410):
                return post, ("gone", str(response.status_code))
            return post, ("error", str(response.status_code))
        return post, ("error", "retries exhausted")

    started = time.time()
    done = 0
    total = len(todo)
    with cache_path.open("a", encoding="utf-8", newline="\n") as cache_file:  # noqa: SIM117 - pool lifetime is explicit
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {pool.submit(fetch_one, post): post for post in todo}
            for future in concurrent.futures.as_completed(futures):
                post, result = future.result()
                done += 1
                if isinstance(result, tuple) and result[0] == "ok":
                    mapping = result[1]
                    cache[post] = mapping
                    cache_file.write(json.dumps(
                        {"post": post, "files": mapping},
                        ensure_ascii=False, separators=(",", ":"),
                    ) + "\n")
                    results["ok"] += 1
                elif isinstance(result, tuple) and result[0] == "gone":
                    permanent.add(post)
                    results["gone"] += 1
                    cache_file.write(json.dumps(
                        {"post": post, "error": result[1]},
                        separators=(",", ":"),
                    ) + "\n")
                else:
                    results["error"] += 1
                    err = result[1] if isinstance(result, tuple) else result
                    print(f"  post {post}: metadata failed: {err}", flush=True)
                if done % 100 == 0 or done == total:
                    cache_file.flush()
                    elapsed = max(0.001, time.time() - started)
                    rate = done / elapsed
                    left = (total - done) / rate if rate else 0
                    print(
                        f"  {done}/{total} fetched "
                        f"({rate:.1f}/s, ~{left / 60:.1f} min left)",
                        flush=True,
                    )
                if done % 50 == 0:
                    cache_file.flush()
    return cache, results


class _Gate:
    """Space out HTTP requests globally and stop promptly on a 429."""

    def __init__(self, rate: float) -> None:
        self.interval = 1.0 / rate if rate and rate > 0 else 0.0
        self.lock = threading.Lock()
        self.next_at = 0.0

    def acquire(self, stop: threading.Event) -> bool:
        while True:
            with self.lock:
                if stop.is_set():
                    return False
                now = time.monotonic()
                if now >= self.next_at:
                    self.next_at = now + self.interval
                    return True
                wait = min(self.next_at - now, 0.25)
            if stop.wait(wait):
                return False


class _Sessions:
    """One requests.Session per thread, all sharing the configured cookies."""

    def __init__(self, cookies: Path) -> None:
        self.jar = _load_cookie_jar(cookies)
        self.local = threading.local()

    def get(self) -> requests.Session:
        sess = getattr(self.local, "session", None)
        if sess is None:
            sess = requests.Session()
            sess.cookies.update(self.jar)
            sess.headers.update({"User-Agent": UA})
            self.local.session = sess
        return sess


def _parse_thumb_page(page: str) -> dict[str, dict[str, str]]:
    """post id -> thumb metadata from a fanclub post listing page."""
    found: dict[str, dict[str, str]] = {}
    for match in re.finditer(
        r'uploads/post/file/(\d+)/medium_(?!webp_)([^"\'<>\s]+)', page
    ):
        pid = match.group(1)
        name = html.unescape(match.group(2))
        filename, extension = _nameext_from_url(name)
        if filename and pid not in found:
            found[pid] = {"filename": filename, "extension": extension}
    return found


_IMAGE_EXTS = {"jpg", "jpeg", "png", "gif", "webp", "bmp"}


def _web_recover(
    missing: set[tuple[str, str]],
    metadata: dict[str, dict],
    post_creator: dict[str, str],
    needed_ext: dict[tuple[str, str], str],
    cache_path: Path,
    *,
    cookies: Path,
    workers: int,
    rate: float,
    timeout: float,
    limit: int,
    skip_thumbs: bool,
    photos_only: bool,
    quiet: bool,
) -> bool:
    """Recover filename/extension without the API; returns True on a 429."""
    if not missing:
        return False
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    gate = _Gate(rate)
    stop = threading.Event()
    sessions = _Sessions(cookies)

    def request(url: str, *, method: str = "GET", stream: bool = False,
                allow_redirects: bool = True):
        for attempt in range(3):
            if not gate.acquire(stop):
                return None
            try:
                response = sessions.get().request(
                    method, url, timeout=timeout, stream=stream,
                    allow_redirects=allow_redirects,
                )
            except requests.RequestException:
                if stop.wait(0.5):
                    return None
                continue
            if response.status_code == 429:
                stop.set()
                return response
            if response.status_code in (500, 502, 503, 504) and attempt < 2:
                response.close()
                if stop.wait(0.5 * (attempt + 1)):
                    return None
                continue
            return response
        return None

    def write_file(handle, pid: str, fid: str, info: dict[str, str]) -> None:
        metadata.setdefault(pid, {})[fid] = info
        handle.write(json.dumps(
            {"post": pid, "files": {fid: info}},
            ensure_ascii=False, separators=(",", ":"),
        ) + "\n")

    with cache_path.open("a", encoding="utf-8", newline="\n") as cache_file:
        thumb_pids = sorted(
            pid for pid, fid in missing
            if fid == "thumb" and pid in post_creator
        )
        if thumb_pids and not skip_thumbs:
            by_creator: dict[str, list[str]] = {}
            for pid in thumb_pids:
                by_creator.setdefault(post_creator[pid], []).append(pid)
            print(
                f"thumb pages: {len(thumb_pids)} post(s) across "
                f"{len(by_creator)} creator(s)",
                flush=True,
            )

            def find_fanclub(creator: str):
                pid = by_creator[creator][0]
                response = request(f"{ROOT}/posts/{pid}")
                if response is None:
                    return creator, None
                if response.status_code == 429:
                    return creator, "rate"
                if response.status_code != 200:
                    response.close()
                    return creator, None
                match = re.search(r"/fanclubs/(\d+)", response.text)
                response.close()
                return creator, match.group(1) if match else None

            fanclubs: dict[str, str] = {}
            with concurrent.futures.ThreadPoolExecutor(
                max_workers=min(8, workers)
            ) as pool:
                for creator, fid in pool.map(find_fanclub, sorted(by_creator)):
                    if fid == "rate":
                        stop.set()
                    elif fid:
                        fanclubs[creator] = fid
            if stop.is_set():
                return True

            def first_page(item):
                creator, fid = item
                url = f"{ROOT}/fanclubs/{fid}/posts?page=1"
                response = request(url)
                if response is None:
                    return creator, fid, None, {}
                if response.status_code == 429:
                    return creator, fid, "rate", {}
                if response.status_code != 200:
                    response.close()
                    return creator, fid, None, {}
                text = response.text
                response.close()
                pages = [
                    int(n) for n in re.findall(r"posts\?page=(\d+)", text)
                ]
                max_page = max(pages) if pages else 1
                return creator, fid, max_page, _parse_thumb_page(text)

            page_tasks: list[tuple[str, str, int]] = []
            page_results: list[dict[str, dict[str, str]]] = []
            with concurrent.futures.ThreadPoolExecutor(
                max_workers=min(8, workers)
            ) as pool:
                for creator, fid, max_page, mapping in pool.map(
                    first_page, sorted(fanclubs.items())
                ):
                    if max_page == "rate":
                        stop.set()
                        continue
                    if mapping:
                        page_results.append(mapping)
                    if isinstance(max_page, int):
                        for page in range(2, max_page + 1):
                            page_tasks.append((creator, fid, page))
            if stop.is_set():
                return True

            def later_page(task):
                _creator, fid, page = task
                if stop.is_set():
                    return {}
                url = f"{ROOT}/fanclubs/{fid}/posts?page={page}"
                response = request(url)
                if response is None:
                    return {}
                if response.status_code == 429:
                    return "rate"
                if response.status_code != 200:
                    response.close()
                    return {}
                text = response.text
                response.close()
                return _parse_thumb_page(text)

            if page_tasks:
                print(f"thumb pages: fetching {len(page_tasks)} more page(s)...",
                      flush=True)
            done = 0
            with concurrent.futures.ThreadPoolExecutor(
                max_workers=workers
            ) as pool:
                for result in pool.map(later_page, page_tasks):
                    done += 1
                    if result == "rate":
                        stop.set()
                        continue
                    if result:
                        page_results.append(result)
                    if not quiet and done % 100 == 0:
                        print(f"  {done}/{len(page_tasks)} page(s)", flush=True)
            if stop.is_set():
                return True
            thumb_set = set(thumb_pids)
            resolved = 0
            for mapping in page_results:
                for pid in thumb_set:
                    info = mapping.get(pid)
                    if info is not None and "thumb" not in metadata.get(pid, {}):
                        write_file(cache_file, pid, "thumb", info)
                        resolved += 1
            cache_file.flush()
            print(f"thumb pages: recovered {resolved}/{len(thumb_pids)}",
                  flush=True)

        content_pairs = sorted(
            (
                (pid, fid, needed_ext.get((pid, fid), ""))
                for pid, fid in missing if fid != "thumb"
            ),
            key=lambda item: (item[0], item[1]),
        )
        if photos_only:
            content_pairs = [
                item for item in content_pairs if item[2] in _IMAGE_EXTS
            ]
        if limit > 0:
            content_pairs = content_pairs[:limit]
        if content_pairs:
            print(
                f"file lookups: {len(content_pairs)} file(s)",
                flush=True,
            )

            def lookup_content(item: tuple[str, str, str]):
                pid, fid, old_ext = item
                if stop.is_set():
                    return pid, fid, "skip", None

                def lookup_download():
                    response = request(
                        f"{ROOT}/posts/{pid}/download/{fid}",
                        method="HEAD", allow_redirects=False,
                    )
                    if response is None:
                        return None, None
                    if response.status_code == 429:
                        return "rate", None
                    locations: list[str] = []
                    if response.status_code in (301, 302, 303, 307, 308):
                        locations.append(response.headers.get("location", ""))
                    elif response.status_code in (405, 501):
                        response.close()
                        response = request(
                            f"{ROOT}/posts/{pid}/download/{fid}",
                            allow_redirects=False, stream=True,
                        )
                        if response is None:
                            return None, None
                        if response.status_code == 429:
                            return "rate", None
                        if response.status_code in (301, 302, 303, 307, 308):
                            locations.append(
                                response.headers.get("location", "")
                            )
                    response.close()
                    for location in locations:
                        if not location:
                            continue
                        filename, extension = _nameext_from_url(location)
                        filename = re.sub(
                            r"^[0-9a-fA-F]{8}_", "", filename
                        )
                        if filename:
                            return "ok", {
                                "filename": filename, "extension": extension,
                            }
                    return "miss", None

                def lookup_photo():
                    response = request(
                        f"{ROOT}/posts/{pid}/post_content_photo/{fid}",
                    )
                    if response is None:
                        return "skip", None
                    if response.status_code == 429:
                        return "rate", None
                    if response.status_code == 200:
                        match = re.search(
                            r'<img[^>]+src="([^"]+)"', response.text
                        )
                        response.close()
                        if match:
                            url = html.unescape(match.group(1))
                            filename, extension = _nameext_from_url(url)
                            if filename:
                                return "ok", {
                                    "filename": filename,
                                    "extension": extension,
                                }
                    else:
                        response.close()
                    return "miss", None

                image_first = old_ext in _IMAGE_EXTS
                first = lookup_photo if image_first else lookup_download
                second = lookup_download if image_first else lookup_photo
                state, info = first()
                if state in ("rate", "skip") or state == "ok":
                    return pid, fid, state, info
                if photos_only:
                    return pid, fid, "miss", None
                if stop.is_set():
                    return pid, fid, "skip", None
                state2, info2 = second()
                if state2 == "rate":
                    return pid, fid, "rate", None
                if state2 == "ok":
                    return pid, fid, "ok", info2
                return pid, fid, "miss", None

            stats: Counter = Counter()
            started = time.time()
            done = 0
            total = len(content_pairs)
            executor = concurrent.futures.ThreadPoolExecutor(
                max_workers=workers
            )
            try:
                for pid, fid, state, info in executor.map(
                    lookup_content, content_pairs
                ):
                    done += 1
                    stats[state] += 1
                    if state == "ok":
                        write_file(cache_file, pid, fid, info)
                    if done % 50 == 0:
                        cache_file.flush()
                    if not quiet and (done % 250 == 0 or done == total):
                        elapsed = max(0.1, time.time() - started)
                        rate_now = done / elapsed
                        print(
                            f"  {done}/{total} looked up "
                            f"({rate_now:.1f}/s, ok={stats['ok']}, "
                            f"miss={stats['miss']})",
                            flush=True,
                        )
                    if state == "rate":
                        stop.set()
                        break
            finally:
                executor.shutdown(
                    wait=True, cancel_futures=bool(stats["rate"])
                )
            cache_file.flush()
            print(
                f"file lookups: ok={stats['ok']} miss={stats['miss']} "
                f"errors={stats['skip']} in {time.time() - started:.1f}s",
                flush=True,
            )
            if stats["rate"]:
                return True
    return False


def _clean_filename(pid: str, info: dict[str, str], old_ext: str,
                    *, part: bool = False) -> str:
    filename = str(info.get("filename", ""))
    extension = str(info.get("extension", "")) or old_ext
    extension = EXTENSION_MAP.get(extension.lower(), extension.lower())
    if extension:
        target = f"{pid}_{filename}.{extension}"
    else:
        target = f"{pid}_{filename}"
    target = _CONTROL.sub("", _INVALID.sub("_", target))
    target = target.removesuffix(".")
    return target + (".part" if part else "")


def _scan(
    dest: Path,
    creators: set[str],
    metadata: dict[str, dict],
) -> tuple[list[tuple[Path, str, str, bool]], Counter]:
    """Find old-style Fantia files and compute in-folder rename moves.

    Returns ``(moves, reasons)`` where each move is
    ``(folder, old_name, new_name, is_sidecar)``.
    """
    reasons: Counter = Counter()
    moves: list[tuple[Path, str, str, bool]] = []
    for creator in sorted(creators):
        author_dir = dest / creator
        if not author_dir.is_dir():
            continue
        try:
            post_dirs = [
                entry for entry in os.scandir(author_dir)
                if entry.is_dir(follow_symlinks=False) and entry.name.isdigit()
            ]
        except OSError:
            continue
        for entry in post_dirs:
            folder = Path(entry.path)
            pid = entry.name
            try:
                names = [
                    f.name for f in os.scandir(folder)
                    if f.is_file(follow_symlinks=False)
                ]
            except OSError:
                continue
            by_name = {name.casefold(): name for name in names}
            old = []
            for name in names:
                match = _OLD.match(name)
                if not match or match.group("pid") != pid:
                    continue
                # Skip sidecars and unrelated temporary files.
                if name.lower().endswith(".json"):
                    continue
                old.append((name, match))
            if not old:
                continue
            post_meta = metadata.get(pid)
            if post_meta is None:
                reasons["post metadata missing"] += len(old)
                continue
            planned: list[tuple[str, str, str | None]] = []
            # (old_name, target_name, old_sidecar_or_None)
            for name, match in old:
                fid = match.group("fid")
                is_part = bool(match.group("part"))
                info = post_meta.get(fid)
                if not isinstance(info, dict):
                    old_json = name + ".json"
                    if old_json in names:
                        info = _read_sidecar(folder / old_json, pid, fid)
                if not isinstance(info, dict):
                    reasons["file id not in post metadata"] += 1
                    continue
                target = _clean_filename(
                    pid, info, match.group("ext"), part=is_part
                )
                if target == name:
                    reasons["already named"] += 1
                    continue
                old_json = name + ".json"
                sidecar = old_json if old_json in names else None
                planned.append((name, target, sidecar))

            # Count target collisions (case-insensitive, same folder).
            target_counts = Counter(target.casefold() for _, target, _ in planned)
            accepted: list[tuple[str, str, str | None]] = []
            for source, target, sidecar in planned:
                key = target.casefold()
                if target_counts[key] > 1:
                    reasons["two files map to the same target"] += 1
                    continue
                existing = by_name.get(key)
                if existing is not None and existing != source:
                    reasons["target already exists"] += 1
                    continue
                if sidecar is not None:
                    side_target = target + ".json"
                    side_existing = by_name.get(side_target.casefold())
                    if side_existing is not None and side_existing != sidecar:
                        reasons["sidecar target already exists"] += 1
                        continue
                accepted.append((source, target, sidecar))
            for source, target, sidecar in accepted:
                moves.append((folder, source, target, False))
                if sidecar is not None:
                    moves.append((folder, sidecar, target + ".json", True))
    return moves, reasons


def update_records(records: Path, undo: Path) -> tuple[int, Path]:
    """Rewrite download filenames using the undo log mapping."""
    mapping: dict[str, str] = {}
    if not undo.is_file():
        return 0, records
    for line in undo.read_text(encoding="utf-8", errors="replace").splitlines():
        parts = line.split("\t")
        if len(parts) != 3:
            continue
        _folder, old, new = parts
        mapping[old] = new
    # Sidecars removed by the scan may only remain in the archive row.
    side_mapping: dict[str, str] = {}
    for old, new in mapping.items():
        if old.endswith(".json"):
            continue
        side_mapping[old + ".json"] = new + ".json"
    for old_json, new_json in side_mapping.items():
        mapping.setdefault(old_json, new_json)

    stamp = time.strftime("%Y%m%d-%H%M%S")
    backup = records.with_name(f"{records.name}.bak-{stamp}")
    from dredge.records import _locked

    with _locked(records):
        shutil.copy2(records, backup)
        changed = 0
        lines = records.read_text(encoding="utf-8-sig").splitlines()
        for index, line in enumerate(lines):
            fields = line.split("\t")
            if len(fields) < 3:
                continue
            names = fields[2].split(";")
            renamed = [mapping.get(name, name) for name in names]
            if renamed != names:
                fields[2] = ";".join(renamed)
                lines[index] = "\t".join(fields)
                changed += 1
        temp = records.with_suffix(records.suffix + ".tmp")
        temp.write_text(
            "".join(line + "\r\n" for line in lines),
            encoding="utf-8", newline="",
        )
        os.replace(temp, records)
    return changed, backup


def main(argv: list[str] | None = None) -> int:
    _safe_console()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True,
                        help="Dredge root, e.g. D:\\Warez\\dredge")
    parser.add_argument("--dest", default="",
                        help="download root (default from live dredge.conf)")
    parser.add_argument("--records", default="",
                        help="downloads.tsv (default <root>/data/downloads.tsv)")
    parser.add_argument("--undo", default="",
                        help="undo log (default <root>/data/rename-fantia-undo.tsv)")
    parser.add_argument("--cache", default="",
                        help="metadata cache (default <root>/data/state/fantia-rename-cache.jsonl)")
    parser.add_argument("--workers", type=int, default=32)
    parser.add_argument("--timeout", type=float, default=30.0)
    parser.add_argument("--no-api", action="store_true",
                        help="do not call the Fantia API")
    parser.add_argument("--web", action="store_true",
                        help="recover missing names from web pages and download links")
    parser.add_argument("--skip-thumbs", action="store_true",
                        help="skip the fanclub-listing thumbnail recovery")
    parser.add_argument("--photos-only", action="store_true",
                        help="only look up image files via the photo endpoint")
    parser.add_argument("--rate", type=float, default=8.0,
                        help="max web requests per second (default 8)")
    parser.add_argument("--api-rate", type=float, default=1.5,
                        help="max API requests per second (default 1.5)")
    parser.add_argument("--limit", type=int, default=0,
                        help="only resolve this many non-thumb files (0 = all)")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--quiet", action="store_true")
    args = parser.parse_args(argv)

    root = Path(args.root)
    dest = Path(args.dest) if args.dest else _destination(root)
    records = Path(args.records) if args.records else root / "data" / "downloads.tsv"
    undo = Path(args.undo) if args.undo else root / "data" / "rename-fantia-undo.tsv"
    cache = Path(args.cache) if args.cache else (
        root / "data" / "state" / "fantia-rename-cache.jsonl"
    )

    creators = _creators(root)
    print(f"destination: {dest}")
    print(f"creators: {len(creators)}")
    # Find posts and every old file first, so only needed metadata is read.
    posts: set[str] = set()
    expected_sidecars: dict[str, tuple[str, str]] = {}
    needed: dict[str, set[str]] = {}
    needed_ext: dict[tuple[str, str], str] = {}
    post_creator: dict[str, str] = {}
    post_entries = 0
    for creator in creators:
        author_dir = dest / creator
        if not author_dir.is_dir():
            continue
        try:
            for entry in os.scandir(author_dir):
                if not (entry.is_dir(follow_symlinks=False) and entry.name.isdigit()):
                    continue
                post_entries += 1
                try:
                    with os.scandir(entry.path) as files:
                        for f in files:
                            if not f.is_file(follow_symlinks=False):
                                continue
                            m = _OLD.match(f.name)
                            if not m or m.group("pid") != entry.name:
                                continue
                            posts.add(entry.name)
                            post_creator[entry.name] = creator
                            fid = m.group("fid")
                            needed.setdefault(entry.name, set()).add(fid)
                            needed_ext[(entry.name, fid)] = (
                                m.group("ext").lower()
                            )
                            if not m.group("part"):
                                key = os.path.normcase(os.path.join(
                                    entry.path, f.name + ".json"
                                ))
                                expected_sidecars[key] = (entry.name, fid)
                except OSError:
                    pass
        except OSError:
            continue
    print(f"post folders: {post_entries}, with old names: {len(posts)}")

    metadata, _permanent = _load_cache(cache)

    def missing_files() -> set[tuple[str, str]]:
        return {
            (pid, fid)
            for pid, fids in needed.items()
            for fid in fids
            if not isinstance(metadata.get(pid, {}).get(fid), dict)
        }

    missing = missing_files()
    if missing and expected_sidecars:
        print("reading recycled JSON sidecars...", flush=True)
        started = time.time()
        side_meta, stats = _recycle_sidecars(dest, expected_sidecars)
        print(
            f"recycle sidecars: {dict(stats)}, {time.time() - started:.1f}s",
            flush=True,
        )
        touched: dict[str, dict] = {}
        for pid, files in side_meta.items():
            merged = dict(metadata.get(pid, {}))
            merged.update(files)
            touched[pid] = merged
            metadata[pid] = merged
        if touched:
            cache.parent.mkdir(parents=True, exist_ok=True)
            with cache.open("a", encoding="utf-8", newline="\n") as cache_file:
                for pid in sorted(touched):
                    cache_file.write(json.dumps(
                        {"post": pid, "files": touched[pid]},
                        ensure_ascii=False, separators=(",", ":"),
                    ) + "\n")
        missing = missing_files()
        print(f"files still without metadata: {len(missing)}", flush=True)

    if missing and args.web:
        rate_limited = _web_recover(
            missing, metadata, post_creator, needed_ext, cache,
            cookies=root / "config" / "cookies.txt",
            workers=max(1, args.workers), rate=args.rate,
            timeout=args.timeout, limit=args.limit,
            skip_thumbs=args.skip_thumbs, photos_only=args.photos_only,
            quiet=args.quiet,
        )
        if rate_limited:
            print("Fantia returned 429; recovered metadata is cached. "
                  "Stop here and rerun later at a lower --rate.", flush=True)
            return 2
        missing = missing_files()
        print(f"files still without metadata: {len(missing)}", flush=True)

    if missing and not args.no_api and not args.web:
        missing_posts = sorted({pid for pid, _fid in missing})
        print("fetching missing metadata from the Fantia API...", flush=True)
        metadata, results = _fetch_metadata(
            missing_posts,
            cache_path=cache,
            cookies=root / "config" / "cookies.txt",
            workers=max(1, args.workers),
            timeout=args.timeout,
            refresh=set(missing_posts),
            rate=args.api_rate,
        )
        if results:
            print("metadata fetch:", dict(results))

    moves, reasons = _scan(dest, creators, metadata)
    media_moves = [m for m in moves if not m[3]]
    side_moves = [m for m in moves if m[3]]
    print(f"planned renames: {len(media_moves)} file(s), {len(side_moves)} sidecar(s)")
    for reason, count in reasons.most_common():
        print(f"  left alone: {count} ({reason})")
    if not args.quiet:
        for folder, source, target, _ in moves[:15]:
            print(f"  {folder.name}\\{source}")
            print(f"    -> {target}")

    if not args.apply:
        if moves:
            print("dry run - pass --apply to rename")
        return 0

    undone = 0
    failures = 0
    undo.parent.mkdir(parents=True, exist_ok=True)
    with undo.open("a", encoding="utf-8", newline="") as log:
        for folder, source, target, _ in moves:
            source_path = folder / source
            target_path = folder / target
            try:
                os.rename(source_path, target_path)
            except OSError as exc:
                failures += 1
                print(f"failed: {source_path} -> {target}: {exc}")
                continue
            log.write(f"{folder}\t{source}\t{target}\r\n")
            log.flush()
            undone += 1
    print(f"renamed {undone} file(s); undo log: {undo}")
    if failures:
        print(f"{failures} rename(s) failed")

    if records.is_file():
        changed, backup = update_records(records, undo)
        print(f"updated {changed} row(s) in {records} (backup: {backup})")
    return 0 if not failures else 1


if __name__ == "__main__":
    raise SystemExit(main())
