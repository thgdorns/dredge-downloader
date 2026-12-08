#!/usr/bin/env python3
"""Rename kemono-family downloads from the long name to the original one.

gallery-dl's kemono family used to name a file
``{id}_{title[:180]}_{num:>02}_{filename[:180]}.{extension}``; the new config
(``config/gallery-dl.conf``) uses ``{filename}.{extension}``, but the files
already on disk still carry the old name. This tool restores the original name
where the split can be decided.

The item number is not always the last ``_NN_`` in the name - an original file
name can contain one too - so the post title decides: every file of the same
post id in the same folder shares it. A file whose split stays ambiguous, or
whose target name already exists, is left alone and counted.

    python tools/rename-kemono-names.py --root G:\\Downloads --root D:\\Downloads
    python tools/rename-kemono-names.py --root ... --apply --records D:\\Warez\\dredge\\data\\downloads.tsv

Dry run by default. ``--apply`` renames and appends every move to the undo file
(``--undo``, default ``rename-kemono-undo.tsv``) as ``folder<TAB>old<TAB>new``,
so the rename can be reversed. ``--records`` also updates the filename column of
``downloads.tsv`` for the rows whose post id and filename match.
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path

_ID = re.compile(r"^(\d+)_")
_NUM = re.compile(r"_(\d{2,3})_")
_POST = re.compile(r"/post/(\d+)")
_SKIP_DIRS = {"$RECYCLE.BIN", "System Volume Information"}


def _safe_console() -> None:
    """Never die on a path the console code page cannot encode."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass


def candidates(name: str) -> tuple[str | None, list[tuple[str, str, str]]]:
    """Every ``(title, num, original)`` split of a long name."""
    match = _ID.match(name)
    if not match:
        return None, []
    out = []
    for hit in _NUM.finditer(name, match.end()):
        title = name[match.end():hit.start()]
        original = name[hit.end():]
        if title and original:
            out.append((title, hit.group(1), original))
    return match.group(1), out


def plan_folder(folder: str, names: list[str]) -> tuple[list[tuple[Path, Path]], Counter]:
    """``(source, target)`` pairs for one folder, plus why the rest were left."""
    reasons: Counter = Counter()
    by_id: dict[str, list[tuple[str, list[tuple[str, str, str]]]]] = defaultdict(list)
    for name in names:
        post_id, splits = candidates(name)
        if post_id:
            by_id[post_id].append((name, splits))
    existing = {os.path.normcase(os.path.join(folder, n)) for n in names}
    moves: list[tuple[Path, Path]] = []

    chosen: list[tuple[str, str, str]] = []
    for pid, plans in by_id.items():
        votes: Counter = Counter()
        for _name, splits in plans:
            for title, _num, _original in splits:
                votes[title] += 1
        if not votes:
            reasons["no split"] += len(plans)
            continue
        ranked = votes.most_common()
        title = ranked[0][0]
        if len(ranked) > 1 and ranked[1][1] == ranked[0][1]:
            reasons["ambiguous title"] += len(plans)
            continue
        for name, splits in plans:
            hits = [(num, original) for t, num, original in splits if t == title]
            if len(hits) != 1:
                reasons["ambiguous split"] += 1
                continue
            chosen.append((name, hits[0][1], pid))

    # The same original name can come from different posts in one artist folder
    # (two posts both shipping s1.png), so uniqueness is decided per folder, and
    # a clash keeps the post id in front of the name.
    counts = Counter(rest for _name, rest, _pid in chosen)
    planned: set[str] = set()
    for name, rest, pid in chosen:
        source = os.path.join(folder, name)
        target_name = rest
        if counts[target_name] > 1 or _taken(folder, target_name, name, existing):
            target_name = f"{pid}_{rest}"
            if _taken(folder, target_name, name, existing):
                reasons["target exists"] += 1
                continue
        if target_name == name:
            continue
        key = target_name.lower()
        if key in planned:
            reasons["two files share the name"] += 1
            continue
        planned.add(key)
        moves.append((Path(source), Path(os.path.join(folder, target_name))))
    return moves, reasons


def _taken(folder: str, target_name: str, source_name: str, existing: set[str]) -> bool:
    target = os.path.normcase(os.path.join(folder, target_name))
    source = os.path.normcase(os.path.join(folder, source_name))
    return target in existing and target != source


def collect(roots: list[Path]) -> dict[str, list[str]]:
    folders: dict[str, list[str]] = defaultdict(list)
    for root in roots:
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS]
            folders[dirpath].extend(filenames)
    return folders


def update_records(records: Path, undo: Path) -> tuple[int, Path]:
    """Rewrite the filename column for rows that name a renamed file.

    The mapping comes from the undo log, not from this run, so a resumed run
    still fixes the rows renamed by an earlier one.
    """
    by_key: dict[str, str] = {}
    if undo.is_file():
        for line in undo.read_text(encoding="utf-8", errors="replace").splitlines():
            parts = line.split("\t")
            if len(parts) != 3:
                continue
            _folder, old, new = parts
            # old names carry the post id, so they are unique across posts
            by_key[old] = new

    stamp = time.strftime("%Y%m%d-%H%M%S")
    backup = records.with_name(f"{records.name}.bak-{stamp}")
    shutil.copy2(records, backup)

    changed = 0
    lines = records.read_text(encoding="utf-8-sig").splitlines()
    for index, line in enumerate(lines):
        fields = line.split("\t")
        if len(fields) < 3:
            continue
        # one row can name several files, joined by ";"
        names = fields[2].split(";")
        renamed = [by_key.get(name, name) for name in names]
        if renamed != names:
            fields[2] = ";".join(renamed)
            lines[index] = "\t".join(fields)
            changed += 1
    temp = records.with_suffix(records.suffix + ".tmp")
    temp.write_text("".join(line + "\r\n" for line in lines), encoding="utf-8", newline="")
    os.replace(temp, records)
    return changed, backup


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", action="append", required=True,
                        help="download folder to scan (repeatable)")
    parser.add_argument("--apply", action="store_true",
                        help="rename the files (default: report only)")
    parser.add_argument("--undo", default="rename-kemono-undo.tsv",
                        help="undo log written by --apply")
    parser.add_argument("--records", default="",
                        help="downloads.tsv to update after renaming")
    parser.add_argument("--quiet", action="store_true",
                        help="counters only, no sample lines")
    args = parser.parse_args(argv)

    _safe_console()
    roots = [Path(root) for root in args.root]
    for root in roots:
        if not root.is_dir():
            print(f"skipping missing folder: {root}")

    folders = collect([root for root in roots if root.is_dir()])
    moves: list[tuple[Path, Path]] = []
    reasons: Counter = Counter()
    for folder, names in folders.items():
        found, why = plan_folder(folder, names)
        moves.extend(found)
        reasons.update(why)

    print(f"{len(folders)} folder(s), {len(moves)} file(s) to rename")
    for reason, count in reasons.most_common():
        print(f"  left alone: {count} ({reason})")
    if not args.quiet:
        for source, target in moves[:10]:
            print(f"  {source.name}")
            print(f"    -> {target.name}")

    if not args.apply:
        if moves:
            print("dry run - pass --apply to rename")
        return 0

    undone = 0
    failures = 0
    undo = Path(args.undo)
    with undo.open("a", encoding="utf-8", newline="") as log:
        for source, target in moves:
            try:
                os.rename(source, target)
            except OSError as exc:
                failures += 1
                print(f"failed: {source} -> {target.name}: {exc}")
                continue
            log.write(f"{source.parent}\t{source.name}\t{target.name}\r\n")
            log.flush()
            undone += 1
    print(f"renamed {undone} file(s); undo log: {undo}")
    if failures:
        print(f"{failures} rename(s) failed")

    if args.records and undo.is_file():
        records = Path(args.records)
        if records.is_file():
            changed, backup = update_records(records, undo)
            print(f"updated {changed} row(s) in {records} (backup: {backup})")
        else:
            print(f"records file not found: {records}")
    return 0 if not failures else 1


if __name__ == "__main__":
    raise SystemExit(main())
