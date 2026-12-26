#!/usr/bin/env python3
"""mega-list-to-clipboard.py -- stage ``megatools dl --list`` output in clipboard.txt.

WHAT IT DOES
    Reads the ``<link> <path>`` lines printed by ``megatools dl --list`` and
    writes Dredge clipboard lines ``<link><TAB><folder><TAB><filename>`` for
    files (and ``<link><TAB><folder>`` for folders). The folder column carries
    the destination prefix plus the server directory with the root folder
    handle (for example ``MMD_upload [hAs0RTyT]/2022_04``); the referrer column
    is only the filename, and empty for folders. The link stays untouched, and
    queueing drops the referrer column as usual.

WHY IT EXISTS
    A MEGA link cannot carry a filesystem path: appending ``/...`` or ``?...``
    to the link breaks megatools. The clipboard's second column carries the
    server directory (the folder handle keeps MEGA folders from colliding); the
    third column shows the filename in the panel and is dropped when queued.

HOW TO RUN
    megatools dl --list "<folder link>" > mega-list.txt
    py -3 tools/mega-list-to-clipboard.py mega-list.txt --output D:/Warez/dredge/data/clipboard.txt
    py -3 tools/mega-list-to-clipboard.py mega-list.txt --dest foos423
    Omit --output to print to stdout. Requires the repository's ``src`` tree.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

_REPO = Path(__file__).resolve().parents[1]
if str(_REPO / "src") not in sys.path:
    sys.path.insert(0, str(_REPO / "src"))

from dredge.destinations import (
    mega_folder_dir,
    mega_link_parts,
    mega_listing_entries,
)
from dredge.records import write_lines


def _safe_segment(value: str) -> str:
    return re.sub(r'[\\/:*?"<>|]', "_", value).strip().rstrip(" .")


def parse_listing(text: str, dest: str = "") -> list[str]:
    """Clipboard lines from megatools ``dl --list`` output.

    The folder column is the optional destination prefix plus the server
    directory (``MMD_upload [<root handle>]/<subfolder>``), matching what the
    clipboard Probe mode writes. File rows keep the filename in the referrer
    column; folder rows have no referrer.
    """
    rows = mega_listing_entries(text)
    if not rows:
        return []
    root_name = ""
    root_handle = ""
    for link, path in rows:
        parts = mega_link_parts(link)
        if parts:
            root_handle = root_handle or parts[0]
        if (
            parts
            and parts[2] == ""
            and path.endswith("/")
            and "/" not in path.strip("/")
        ):
            root_name = path.strip("/")
            root_handle = parts[0]
            break
    if not root_name or not root_handle:
        return []
    root_label = mega_folder_dir(root_name, root_handle)
    if not root_label:
        return []
    base = (dest or "").strip().strip("\"'").replace("\\", "/").strip("/")
    lines: list[str] = []
    for url, path in rows:
        trimmed = path.strip("/")
        if not trimmed:
            continue
        parts = [part for part in trimmed.split("/") if part]
        if not parts:
            continue
        if parts[0] == root_name:
            parts[0] = root_label
        else:
            parts.insert(0, root_label)
        is_folder = path.endswith("/")
        is_root = is_folder and trimmed == root_name
        folder_parts = (
            parts if is_folder
            else parts[:-1]
        )
        folder_parts = [folder_parts[0]] + [
            _safe_segment(part) or part for part in folder_parts[1:]
        ]
        relative = "/".join(folder_parts)
        if is_folder and not is_root:
            relative += "/"
        folder = f"{base}/{relative}" if base else relative
        if is_folder:
            lines.append(f"{url}\t{folder}")
        else:
            filename = trimmed.rsplit("/", 1)[-1]
            lines.append(f"{url}\t{folder}\t{filename}")
    return lines


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("listing", help="file with megatools dl --list output ('-' for stdin)")
    parser.add_argument("-o", "--output", help="write clipboard lines here (default: stdout)")
    parser.add_argument("--dest", default="", help="optional destination column (queue folder)")
    args = parser.parse_args(argv)
    if args.listing == "-":
        text = sys.stdin.read()
    else:
        text = Path(args.listing).read_text(encoding="utf-8-sig", errors="replace")
    lines = parse_listing(text, args.dest)
    if not lines:
        print("no megatools list lines found", file=sys.stderr)
        return 1
    if args.output:
        write_lines(args.output, lines)
        print(f"{len(lines)} clipboard line(s) written to {args.output}")
    else:
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        for line in lines:
            print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
