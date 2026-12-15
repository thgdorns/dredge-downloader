#!/usr/bin/env python3
"""Split Fantia fanclub rows in downloads.tsv into one row per post.

Old Fanlia fanclub crawls left one huge row keyed by
``fantia.jp/fanclubs/<id>`` with every file concatenated. The per-post
expansion now records one ``fantia.jp/posts/<post_id>`` row per post. This
tool migrates the old rows:

* files are grouped by the post id prefix of their names
  (``<post_id>_<file_id>.<ext>``);
* files present in the old row are kept (including deleted/discarded ones, so
  they stay recorded and are not fetched again); duplicated ``.N`` names from
  old enumerate runs are dropped because the originals already cover them;
* optionally the fanclub's destination folder is scanned to add files that
  exist on disk but were missing from the row after an interrupted crawl;
* an existing ``fantia.jp/posts/<post_id>`` row is merged into rather than
  duplicated.

Usage:
    py tools\\migrate-fantia-fanclubs.py --root D:\\Warez\\dredge
    py tools\\migrate-fantia-fanclubs.py --root D:\\Warez\\dredge --apply
"""

from __future__ import annotations

import argparse
import os
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_TSV = re.compile(r"^fantia\.jp/fanclubs/(\d+)$")
_POST_ID = re.compile(r"^(\d+)_")
_DUP = re.compile(r"^(\d+)_(.+?)\.(\d+)\.([^.]+)$")
_IGNORED_SUFFIXES = (".json", ".description", ".part", ".tmp")


def _safe_console() -> None:
    for stream in (sys.stdout, sys.stderr):
        if stream is None:
            continue
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, OSError, ValueError):
            pass


def _destination(root: Path) -> Path:
    """The Fantia default destination from dredge.conf, or E:\\Downloads."""
    from dredge.config import Paths, Settings

    paths = Paths.from_root(root)
    settings = Settings.load(paths)
    name = settings.default_dest
    destination = settings.destinations.get(name)
    if destination is not None:
        return Path(destination.path)
    return Path(settings.dest_default)


def _add_file(files: dict[str, int], name: str, size: int) -> None:
    if not name or name.lower().endswith(_IGNORED_SUFFIXES):
        return
    if _DUP.match(name):
        return                  # old .1/.2 enumerate copy; original is kept
    if name not in files:
        files[name] = size


def _scan_folder(author_dir: Path, files_by_post: dict[str, dict[str, int]]) -> int:
    """Add on-disk Fantia files under author_dir to the post groups."""
    if not author_dir.is_dir():
        return 0
    added = 0
    for folder, _dirs, names in os.walk(author_dir):
        post_id = Path(folder).name
        if not post_id.isdigit():
            continue
        for name in names:
            if not name.startswith(post_id + "_"):
                continue
            path = Path(folder) / name
            try:
                size = path.stat().st_size
            except OSError:
                continue
            group = files_by_post.setdefault(post_id, {})
            if name not in group:
                group[name] = size
                added += 1
    return added


def migrate(
    root: Path,
    *,
    apply: bool,
    scan_disk: bool = True,
    extra_authors: tuple[str, ...] = (),
) -> dict[str, int]:
    archive = root / "data" / "downloads.tsv"
    if not archive.is_file():
        raise SystemExit(f"missing archive: {archive}")
    dest = _destination(root)
    lines = archive.read_text(encoding="utf-8", errors="replace").splitlines()
    parsed = [line.split("\t") for line in lines if line.strip()]
    fanclub_positions: dict[int, str] = {}
    existing_urls = {fields[1] for fields in parsed if len(fields) > 1}

    # post url -> {"timestamp", "author", "files": {name: size}}
    additions: dict[str, dict] = {}
    fanclub_posts: dict[int, list[str]] = {}
    fanclub_leftovers: dict[int, dict[str, int]] = {}
    disk_added = 0
    scanned_authors: set[str] = set()
    for index, fields in enumerate(parsed):
        if len(fields) < 4:
            continue
        match = _TSV.match(fields[1])
        if not match:
            continue
        fanclub_positions[index] = fields[1]
        names = fields[2].split(";") if fields[2] else []
        sizes = fields[3].split(";") if fields[3] else []
        author = fields[4] if len(fields) > 4 else ""
        files_by_post: dict[str, dict[str, int]] = {}
        leftovers: dict[str, int] = {}
        for pos, name in enumerate(names):
            if not name:
                continue
            try:
                size = int(sizes[pos]) if pos < len(sizes) and sizes[pos] else 0
            except ValueError:
                size = 0
            post = _POST_ID.match(name)
            if not post:
                _add_file(leftovers, name, size)
                continue
            group = files_by_post.setdefault(post.group(1), {})
            _add_file(group, name, size)
        if scan_disk and author:
            disk_added += _scan_folder(dest / author, files_by_post)
            scanned_authors.add(author)
        urls: list[str] = []
        for post_id, files in files_by_post.items():
            if not files:
                continue
            url = f"fantia.jp/posts/{post_id}"
            entry = additions.setdefault(url, {
                "timestamp": fields[0],
                "author": author,
                "files": {},
                "from": index,
            })
            for name, size in files.items():
                entry["files"].setdefault(name, size)
            urls.append(url)
        fanclub_posts[index] = urls
        if leftovers:
            fanclub_leftovers[index] = leftovers

    # Author folders of crawls that were interrupted before a row was written:
    # scan them explicitly so their files also become post rows.
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    for author in extra_authors:
        if not author or author in scanned_authors:
            continue
        scanned_authors.add(author)
        files_by_post = {}
        if scan_disk:
            disk_added += _scan_folder(dest / author, files_by_post)
        for post_id, files in files_by_post.items():
            if not files:
                continue
            url = f"fantia.jp/posts/{post_id}"
            entry = additions.setdefault(url, {
                "timestamp": stamp,
                "author": author,
                "files": {},
                "from": len(parsed),
            })
            for name, size in files.items():
                entry["files"].setdefault(name, size)

    # Existing post rows (not fanclub rows): merge additions by exact URL.
    merged_existing = 0
    for fields in parsed:
        if len(fields) < 4 or fields[1] not in additions:
            continue
        if _TSV.match(fields[1]):
            continue
        entry = additions[fields[1]]
        names = [n for n in fields[2].split(";") if n]
        sizes = fields[3].split(";") if fields[3] else []
        size_map = {
            name: (sizes[pos] if pos < len(sizes) and sizes[pos] else "0")
            for pos, name in enumerate(names)
        }
        for name, size in entry["files"].items():
            if name not in size_map:
                names.append(name)
                size_map[name] = str(size)
        fields[2] = ";".join(names)
        fields[3] = ";".join(size_map[n] for n in names)
        entry["merged"] = True
        merged_existing += 1

    out: list[str] = []
    emitted: set[str] = set()
    created = 0
    for index, fields in enumerate(parsed):
        if index in fanclub_positions:
            if fields[1] in existing_urls:
                # Existing target post rows are merged in place; new post rows
                # are emitted here, where the fanclub row used to live.
                pass
            for url in fanclub_posts.get(index, []):
                if url in existing_urls or url in emitted:
                    continue
                entry = additions[url]
                names = list(entry["files"])
                sizes = [str(entry["files"][name]) for name in names]
                out.append("\t".join([
                    entry["timestamp"], url, ";".join(names), ";".join(sizes),
                    entry["author"],
                ]))
                emitted.add(url)
                created += 1
            leftovers = fanclub_leftovers.get(index)
            if leftovers:
                names = list(leftovers)
                sizes = [str(leftovers[name]) for name in names]
                out.append("\t".join([
                    fields[0], fields[1], ";".join(names), ";".join(sizes),
                    fields[4] if len(fields) > 4 else "",
                ]))
            continue
        out.append("\t".join(fields))

    # Any target post URL not present as a row yet is appended to the top/bottom
    # (normally it was already emitted at its fanclub row's position).
    for url, entry in additions.items():
        if url in existing_urls or url in emitted:
            continue
        names = list(entry["files"])
        sizes = [str(entry["files"][name]) for name in names]
        out.append("\t".join([
            entry["timestamp"], url, ";".join(names), ";".join(sizes),
            entry["author"],
        ]))
        emitted.add(url)
        created += 1

    summary = {
        "fanclub_rows": len(fanclub_positions),
        "post_rows": len(additions),
        "created": created,
        "merged": merged_existing,
        "disk_files_added": disk_added,
    }
    if apply:
        tmp = archive.with_name(archive.name + ".migrate.tmp")
        tmp.write_text("".join(line + "\r\n" for line in out), encoding="utf-8", newline="")
        os.replace(tmp, archive)
    return summary


def main(argv: list[str] | None = None) -> int:
    _safe_console()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default=str(ROOT))
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--no-disk-scan", action="store_true")
    parser.add_argument(
        "--scan-author", action="append", default=[], metavar="NAME",
        help="extra Fantia creator folder to scan for post files (repeatable)",
    )
    args = parser.parse_args(argv)
    summary = migrate(
        Path(args.root), apply=args.apply, scan_disk=not args.no_disk_scan,
        extra_authors=tuple(args.scan_author),
    )
    print(
        f"fanclub rows: {summary['fanclub_rows']} -> post rows: {summary['post_rows']} "
        f"(new {summary['created']}, merged into existing {summary['merged']}, "
        f"on-disk files added {summary['disk_files_added']})"
    )
    if not args.apply:
        print("dry run - add --apply to rewrite downloads.tsv")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
