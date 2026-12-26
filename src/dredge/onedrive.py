#!/usr/bin/env python3
"""Download public OneDrive folder/file shares without a Microsoft account.

OneDrive's web page for a migrated personal share no longer carries the
SharePoint JSON fields HTML scrapers look for, and the anonymous personal
content API answers 401. The public share still works through the same
"Badger" token the OneDrive web app requests: a temporary token allows
`shares/u!<base64url(link)>/driveitem` and its children to be listed and each
file's `@content.downloadUrl` to be fetched. No login, cookies or OAuth.

Dredge invokes this module as a file-host engine subprocess:
    python onedrive.py --url <share-url> --dest <destination>

Output follows the `To: <path>` / `dredge-od <done> <total> <bytes/s>` progress
markers the worker and panel already parse.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

API_BASE = "https://my.microsoftpersonalcontent.com/_api/v2.0"
TOKEN_URL = "https://api-badgerp.svc.ms/v1.0/token"
APP_ID = "5cbed6ac-a083-4e14-b191-b4ba07653de2"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)
RETRYABLE = {429, 500, 502, 503, 504}
TIMEOUT = 90
CHUNK = 1024 * 1024
_PRINT_LOCK = threading.Lock()


class OneDriveError(RuntimeError):
    """A share could not be listed or a file could not be downloaded."""


def _say(line: str) -> None:
    with _PRINT_LOCK:
        print(line, flush=True)


def _open(request: urllib.request.Request, timeout: float = TIMEOUT):
    for attempt in range(4):
        try:
            return urllib.request.urlopen(request, timeout=timeout)
        except urllib.error.HTTPError as exc:
            if exc.code not in RETRYABLE or attempt == 3:
                raise
        except urllib.error.URLError:
            if attempt == 3:
                raise
        time.sleep(2 ** attempt)
    raise AssertionError("unreachable")


def _json(request: urllib.request.Request) -> dict[str, Any]:
    with _open(request) as response:
        payload = json.loads(response.read().decode("utf-8", "replace"))
    if not isinstance(payload, dict):
        raise OneDriveError("OneDrive returned an unexpected response")
    return payload


def encode_share_url(url: str) -> str:
    """Base64url without padding, the share token the API expects."""
    return base64.urlsafe_b64encode(url.encode("utf-8")).decode("ascii").rstrip("=")


def _headers(token: str) -> dict[str, str]:
    return {
        "User-Agent": USER_AGENT,
        "Accept": "application/json",
        "Prefer": "autoredeem",
        "Authorization": f"Badger {token}",
    }


def _token() -> str:
    request = urllib.request.Request(
        TOKEN_URL,
        data=json.dumps({"appId": APP_ID}).encode("utf-8"),
        method="POST",
        headers={"User-Agent": USER_AGENT, "Content-Type": "application/json"},
    )
    payload = _json(request)
    token = payload.get("token")
    if not token:
        raise OneDriveError("OneDrive did not issue an anonymous token")
    return str(token)


def resolve_share(token: str, share_url: str) -> tuple[str, dict[str, Any]]:
    encoded = encode_share_url(share_url)
    url = (
        f"{API_BASE}/shares/u!{encoded}/driveitem"
        "?select=@content.downloadUrl,id,name,folder,size"
    )
    request = urllib.request.Request(
        url, data=b"", method="POST", headers=_headers(token)
    )
    return encoded, _json(request)


def _children(
    token: str,
    share_encoded: str,
    drive_id: str,
    item_id: str | None = None,
) -> list[dict[str, Any]]:
    fields = "name,size,@content.downloadUrl,id,folder"
    if item_id is None:
        url = (
            f"{API_BASE}/shares/u!{share_encoded}/driveitem/children"
            f"?select={fields}"
        )
    else:
        url = (
            f"{API_BASE}/drives/{drive_id}/items/{item_id}/children"
            f"?select={fields}"
        )
    items: list[dict[str, Any]] = []
    while url:
        request = urllib.request.Request(url, headers=_headers(token))
        page = _json(request)
        items.extend(item for item in page.get("value", []) if isinstance(item, dict))
        next_link = page.get("@odata.nextLink")
        url = str(next_link) if next_link else ""
    return items


def safe_component(name: str) -> str:
    """A Windows-safe single path component (no separators or control chars)."""
    cleaned = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", str(name))
    cleaned = cleaned.strip().rstrip(". ")
    return cleaned or "unnamed"


def _target(base: Path, relative: str) -> Path:
    parts = [safe_component(part) for part in relative.split("/") if part]
    if not parts:
        raise OneDriveError(f"empty relative path: {relative!r}")
    root = base.resolve()
    target = (root.joinpath(*parts)).resolve()
    if root not in target.parents:
        raise OneDriveError(f"unsafe path returned by OneDrive: {relative!r}")
    return target


def list_folder(
    token: str, share_encoded: str, root: dict[str, Any]
) -> list[tuple[str, dict[str, Any]]]:
    """Every ``(relative_path, item)`` under a shared folder."""
    drive_id = str(root.get("id", "")).split("!", 1)[0]
    files: list[tuple[str, dict[str, Any]]] = []
    pending: list[tuple[str, str | None]] = [("", None)]
    while pending:
        prefix, item_id = pending.pop()
        try:
            children = _children(token, share_encoded, drive_id, item_id)
        except Exception as exc:
            where = prefix or str(root.get("name") or "share")
            raise OneDriveError(f"could not list {where}: {exc}") from exc
        for item in children:
            name = safe_component(str(item.get("name") or ""))
            relative = f"{prefix}/{name}" if prefix else name
            if "folder" in item and item.get("id"):
                pending.append((relative, str(item["id"])))
            elif item.get("@content.downloadUrl") or "file" in item:
                files.append((relative, item))
    files.sort(key=lambda pair: pair[0].lower())
    return files


def _download_url(token: str, drive_id: str, item: dict[str, Any]) -> str:
    url = item.get("@content.downloadUrl")
    if url:
        return str(url)
    item_id = item.get("id")
    if not item_id:
        return ""
    request = urllib.request.Request(
        f"{API_BASE}/drives/{drive_id}/items/{item_id}"
        "?select=@content.downloadUrl",
        headers=_headers(token),
    )
    return str(_json(request).get("@content.downloadUrl") or "")


def _download_file(
    token: str, drive_id: str, item: dict[str, Any], target: Path, *,
    announce: bool = True,
) -> bool:
    """Download one file; ``False`` when an identical-size copy already exists."""
    size = int(item.get("size") or 0)
    if target.is_file():
        try:
            if size and target.stat().st_size == size:
                _say(f"[onedrive] unchanged {target}")
                return False
        except OSError:
            pass
    url = _download_url(token, drive_id, item)
    if not url:
        raise OneDriveError("OneDrive returned no download URL")
    target.parent.mkdir(parents=True, exist_ok=True)
    if announce:
        _say(f"To: {target}")
    fd, temp_name = tempfile.mkstemp(
        prefix=".megatmp.odl-", dir=str(target.parent)
    )
    os.close(fd)
    temp = Path(temp_name)
    try:
        for attempt in range(4):
            try:
                request = urllib.request.Request(
                    url, headers={"User-Agent": USER_AGENT}
                )
                with _open(request) as response, temp.open("wb") as handle:
                    done = 0
                    last = 0.0
                    started = time.monotonic()
                    while True:
                        chunk = response.read(CHUNK)
                        if not chunk:
                            break
                        handle.write(chunk)
                        done += len(chunk)
                        now = time.monotonic()
                        if now - last >= 1.0:
                            last = now
                            elapsed = max(0.001, now - started)
                            _say(
                                f"dredge-od {done} {size or done} "
                                f"{int(done / elapsed)}"
                            )
                temp.replace(target)
                return True
            except urllib.error.HTTPError as exc:
                if exc.code not in RETRYABLE or attempt == 3:
                    raise
            except (OSError, urllib.error.URLError):
                if attempt == 3:
                    raise
            time.sleep(2 ** attempt)
        raise AssertionError("unreachable")
    finally:
        if temp.exists():
            try:
                temp.unlink()
            except OSError:
                pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", required=True, help="public OneDrive share URL")
    parser.add_argument("--dest", required=True, help="destination root")
    parser.add_argument(
        "--threads", type=int, default=4, help="parallel downloads (default 4)"
    )
    parser.add_argument(
        "--list-only", action="store_true",
        help="list the share's files without downloading",
    )
    args = parser.parse_args(argv)
    destination = Path(args.dest).expanduser()
    try:
        token = _token()
        encoded, root = resolve_share(token, args.url)
        is_folder = "folder" in root and root.get("folder") is not None
        if is_folder:
            root_name = safe_component(str(root.get("name") or "OneDrive"))
            base = destination / root_name
            files = list_folder(token, encoded, root)
            if args.list_only:
                _say(f"[onedrive] {root_name}: {len(files)} file(s)")
                for relative, item in files:
                    _say(f"[onedrive] file {relative} {item.get('size', 0)}")
                return 0
            if not files:
                raise OneDriveError(f"folder {root_name} has no files")
            _say(f"To: {base}{os.sep}")
            # Let the worker snapshot the folder before the first byte lands.
            time.sleep(0.25)
        else:
            name = safe_component(str(root.get("name") or "download"))
            base = destination
            files = [(name, root)]
            if args.list_only:
                _say(f"[onedrive] file {name} {root.get('size', 0)}")
                return 0
            _say(f"To: {base / name}")
            time.sleep(0.1)

        drive_id = str(root.get("id", "")).split("!", 1)[0]

        def task(relative: str, item: dict[str, Any], announce: bool) -> bool:
            target = _target(base, relative)
            return _download_file(
                token, drive_id, item, target, announce=announce
            )

        downloaded = failed = 0
        workers = max(1, min(16, int(args.threads or 4)))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {
                pool.submit(task, rel, item, is_folder): (rel, item)
                for rel, item in files
            }
            for future in as_completed(futures):
                relative, _item = futures[future]
                try:
                    if future.result():
                        downloaded += 1
                        _say(f"[onedrive] saved {relative}")
                except Exception as exc:  # noqa: BLE001 - report failed file
                    failed += 1
                    _say(f"[onedrive] failed {relative}: {exc}")
        _say(
            f"[onedrive] {downloaded} downloaded, {failed} failed"
        )
        return 0 if downloaded else 1
    except Exception as exc:  # noqa: BLE001 - engine reports failure via rc
        _say(f"[onedrive] error: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
