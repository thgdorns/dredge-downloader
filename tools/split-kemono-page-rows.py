#!/usr/bin/env python3
"""Split merged kemono page rows in downloads.tsv into one row per page.

Before 2026-12-08 a page URL (``?page=9``) canonicalized to the post, so the fold
merged every page into the row that came first: one line with a page URL and all
the post's filenames. This rewrites those rows using the site's own post API: the
extractor yields ``attachments``, then ``file``, then ``inline``, and ``num`` is
the 1-based position, so a filename maps back to the page it came from.

    python tools/split-kemono-page-rows.py --records data/downloads.tsv
    python tools/split-kemono-page-rows.py --records ... --apply

Dry run by default. Rows whose names cannot be mapped (an API failure, a post
not imported) are left exactly as they are and counted. ``--limit N`` stops after
N posts, for a trial run.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import socket
import sys
import time
import urllib.request
from pathlib import Path

_URL = re.compile(
    r"^(?P<host>[^/]+)/(?P<service>[^/]+)/user/(?P<user>[^/]+)"
    r"/post/(?P<id>\d+)\?page=(?P<page>\d+)$"
)
_COPY = re.compile(r"\.\d+(?=\.[^.]+$)")


def _safe_console() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass


def _get_json(url: str) -> dict | None:
    """GET a JSON object over IPv4: pawchive's AAAA records black-hole."""
    original = socket.getaddrinfo

    def ipv4(*args, **kwargs):
        rows = original(*args, **kwargs)
        v4 = [row for row in rows if row[0] == socket.AF_INET]
        return v4 or rows

    socket.getaddrinfo = ipv4
    try:
        request = urllib.request.Request(
            url, headers={"User-Agent": "dredge", "Accept": "application/json"}
        )
        with urllib.request.urlopen(request, timeout=30) as response:
            data = json.loads(response.read().decode("utf-8", "replace"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None
    finally:
        socket.getaddrinfo = original


def ordered_files(post: dict) -> list[str]:
    """The names in the order gallery-dl numbers them (attachments, file, inline)."""
    names: list[str] = []
    for item in post.get("attachments") or []:
        name = (item or {}).get("name")
        if name:
            names.append(str(name))
    main = post.get("file") or {}
    if main.get("name"):
        names.append(str(main["name"]))
    for item in post.get("inline") or []:
        name = (item or {}).get("name")
        if name:
            names.append(str(name))
    return names


def page_for(name: str, ordered: list[str]) -> int | None:
    """1-based page of ``name`` in ``ordered``, or ``None`` when unsure."""
    key = name.casefold()
    for index, candidate in enumerate(ordered, 1):
        if candidate.casefold() == key:
            return index
    stripped = _COPY.sub("", name).casefold()
    for index, candidate in enumerate(ordered, 1):
        if candidate.casefold() == stripped:
            return index
    hits = [
        index for index, candidate in enumerate(ordered, 1)
        if candidate.casefold().startswith(key)
    ]
    return hits[0] if len(hits) == 1 else None


def split_row(fields: list[str], ordered: list[str]) -> list[str] | None:
    """The per-page rows for one merged row, or ``None`` when it cannot split."""
    names = fields[2].split(";")
    sizes = fields[3].split(";") if len(fields) > 3 and fields[3] else []
    while len(sizes) < len(names):
        sizes.append("0")
    pages: dict[int, tuple[list[str], list[str]]] = {}
    for name, size in zip(names, sizes, strict=True):
        page = page_for(name, ordered)
        if page is None:
            return None
        got_names, got_sizes = pages.setdefault(page, ([], []))
        got_names.append(name)
        got_sizes.append(size)
    match = _URL.match(fields[1])
    assert match is not None
    base = (
        f"{match['host']}/{match['service']}/user/{match['user']}"
        f"/post/{match['id']}"
    )
    author = fields[4] if len(fields) > 4 else ""
    return [
        f"{fields[0]}\t{base}?page={page}\t"
        f"{';'.join(pages[page][0])}\t{';'.join(pages[page][1])}\t{author}"
        for page in sorted(pages)
    ]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--records", default="data/downloads.tsv")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--limit", type=int, default=0,
                        help="stop after this many posts (trial run)")
    args = parser.parse_args(argv)
    _safe_console()

    path = Path(args.records)
    lines = path.read_text(encoding="utf-8-sig").splitlines()
    posts: dict[tuple[str, str, str, str], list[str] | None] = {}
    out: list[str] = []
    split = unmapped = failed = new_rows = 0
    samples: list[str] = []

    for line in lines:
        fields = line.split("\t")
        if len(fields) < 5 or "pawchive.pw" not in fields[1]:
            out.append(line)
            continue
        match = _URL.match(fields[1])
        if not match or ";" not in fields[2]:
            out.append(line)
            continue
        key = (match["host"], match["service"], match["user"], match["id"])
        if args.limit and key not in posts and len(posts) >= args.limit:
            out.append(line)
            continue
        if key not in posts:
            post = _get_json(
                f"https://{match['host']}/api/v1/{match['service']}"
                f"/user/{match['user']}/post/{match['id']}"
            )
            posts[key] = ordered_files(post) if post else None
        ordered = posts[key]
        if not ordered:
            failed += 1
            out.append(line)
            continue
        rows = split_row(fields, ordered)
        if rows is None:
            unmapped += 1
            out.append(line)
            continue
        split += 1
        new_rows += len(rows)
        out.extend(rows)
        if len(samples) < 3:
            samples.extend(rows)

    print(f"{split} row(s) split into {new_rows} page row(s); "
          f"{unmapped} unmapped, {failed} post(s) not answered; "
          f"{len(posts)} post(s) queried")
    for sample in samples:
        print("  " + sample[:160])
    if not args.apply:
        print("dry run - pass --apply to rewrite the file")
        return 0
    if split == 0:
        return 0

    backup = path.with_name(f"{path.name}.bak-{time.strftime('%Y%m%d-%H%M%S')}")
    shutil.copy2(path, backup)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text("".join(row + "\r\n" for row in out), encoding="utf-8", newline="")
    try:
        os.replace(temp, path)
    except OSError as exc:
        print(f"could not replace {path}: {exc} (rows are in {temp})")
        return 1
    print(f"rewrote {path} (backup: {backup})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
