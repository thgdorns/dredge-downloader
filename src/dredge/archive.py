"""Reader/writer for ``data/downloads.tsv``.

Columns: timestamp, URL, names (``;``), sizes in bytes (``;``), folder, notes.
The URL is canonical and scheme-less; a MEGA row keeps its ``#passkey`` because
that fragment is the decryption key, not a page anchor. The optional sixth
notes column is omitted for ordinary rows; a manual "mark as done" row carries
the user's note there.
The folder column is the folder the files went into, not the drive path: the
drive changes with every fallback (and E: comes and goes), while ``Arzagod`` or
``Jinxedmd`` still says where to look. Legacy rows with three or four columns are
accepted: the URL is still there, the rest may not be, and an old fifth column
with something else in it is simply kept as-is.

New rows are parked in ``data/state/fold-pending.tsv`` and merged in batches, so
a finished download never rewrites the whole archive. The merge keeps one row per
URL: a pending row for a URL already recorded grows that row with the names it
does not have yet (a post that gained an attachment), and a size of 0 - "never
measured" - is filled in.
"""

from __future__ import annotations

import shutil
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from itertools import chain
from pathlib import Path

from .records import _locked
from .urls import Knowledge
from .urls import seen_id as _seen_id_value

_UTF8 = "utf-8"


@dataclass(frozen=True)
class Row:
    timestamp: str
    url: str
    names: tuple[str, ...] = ()
    sizes: tuple[int, ...] = ()
    folder: str = ""
    note: str = ""


@dataclass(frozen=True)
class MergeResult:
    added: int = 0
    grown: int = 0

    @property
    def total(self) -> int:
        return self.added + self.grown


def _ints(values: list[str]) -> tuple[int, ...]:
    out = []
    for value in values:
        try:
            out.append(int(value))
        except (TypeError, ValueError):
            out.append(0)
    return tuple(out)


def parse_row(line: str) -> Row | None:
    text = line.rstrip("\r\n")
    if not text.strip():
        return None
    fields = text.split("\t")
    if len(fields) < 2:
        return None
    names = tuple(n for n in fields[2].split(";") if n) if len(fields) > 2 else ()
    sizes = (
        _ints(fields[3].split(";"))
        if len(fields) > 3 and fields[3].strip()
        else ()
    )
    folder = fields[4].strip() if len(fields) > 4 else ""
    note = fields[5].strip() if len(fields) > 5 else ""
    return Row(
        timestamp=fields[0], url=fields[1], names=names, sizes=sizes,
        folder=folder, note=note,
    )


def read_rows(path: str | Path) -> Iterator[Row]:
    p = Path(path)
    if not p.exists():
        return
    with p.open(encoding=_UTF8, errors="replace") as fh:
        for line in fh:
            row = parse_row(line)
            if row:
                yield row


def format_row(row: Row) -> str:
    names = ";".join(row.names)
    sizes = ";".join(str(n) for n in row.sizes)
    line = f"{row.timestamp}\t{row.url}\t{names}\t{sizes}\t{row.folder}"
    return f"{line}\t{row.note}" if row.note else line


def append_row(path: str | Path, row: Row) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a", encoding=_UTF8, newline="") as fh:
        fh.write(format_row(row) + "\r\n")


def append_pending(path: str | Path, rows: Iterable[str]) -> int:
    """Park finished rows in the append-only pending file; returns the count."""
    keep = [row for row in rows if row.strip()]
    if not keep:
        return 0
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a", encoding=_UTF8, newline="") as fh:
        for row in keep:
            fh.write(row.rstrip("\r\n") + "\r\n")
    return len(keep)


def _read_lines(path: Path) -> list[str]:
    if not path.exists():
        return []
    with path.open(encoding=_UTF8, errors="replace") as fh:
        return [line.rstrip("\r\n") for line in fh if line.strip()]


def _write_lines(path: Path, lines: Iterable[str]) -> None:
    """Write ``lines`` as CRLF through a sibling temp, then replace.

    Streamed, not joined: the archive is ~26 MB and a joined copy doubled the
    peak memory of every merge for no benefit.
    """
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding=_UTF8, newline="") as fh:
        for line in lines:
            fh.write(line + "\r\n")
    tmp.replace(path)


def _prepend_lines(path: Path, lines: Iterable[str]) -> None:
    """Put new rows on top by writing them, then copying the old file bytes.

    The common merge is "all new URLs": nothing in the old archive needs to be
    parsed, so it is never read into memory at all.
    """
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("wb") as out:
        for line in lines:
            out.write((line + "\r\n").encode(_UTF8))
        if path.exists():
            with path.open("rb") as src:
                shutil.copyfileobj(src, out, length=1024 * 1024)
    tmp.replace(path)


def load_sets(path: str | Path, knowledge: Knowledge) -> tuple[set[str], set[str]]:
    """``(seen, archived)`` - answers "already downloaded?" for queue filtering.

    Keys are the stored URL as-is plus the site's ``id=`` identity. Stored URLs
    are never re-canonicalised (that would rewrite 160k rows on every start).

    Both names are the same set. They used to be built side by side with
    identical contents, which doubled the biggest allocation Dredge holds; the
    merge API still takes two sets so a caller can pass distinct ones.
    """
    seen: set[str] = set()
    p = Path(path)
    if not p.exists():
        return seen, seen
    mirrors = knowledge.mirrors
    with p.open(encoding=_UTF8, errors="replace") as fh:
        for line in fh:
            tab = line.find("\t")
            if tab < 0:
                continue
            tab2 = line.find("\t", tab + 1)
            url = line[tab + 1:] if tab2 < 0 else line[tab + 1:tab2]
            url = url.rstrip("\r\n")
            if not url:
                continue
            seen.add(url)
            # Most archive rows are already canonical. Skip the expensive full
            # parser for the no-query/no-fragment form; anything with a query,
            # fragment or a rewrite rule takes the original slow path.
            if "?" in url or "#" in url:
                for key in knowledge.keys(url):
                    seen.add(key)
                ident = knowledge.seen_id(url)
                if ident:
                    seen.add(ident)
                continue
            text = url.strip()
            if "://" in text:
                text = text.split("://", 1)[1]
            host_raw, _sep, rest = text.partition("/")
            host_raw = host_raw.lower().removeprefix("www.")
            rule = knowledge.rule_for_host(host_raw) if host_raw else None
            if rule and rule.rewrite:
                for key in knowledge.keys(url):
                    seen.add(key)
                ident = knowledge.seen_id(url)
                if ident:
                    seen.add(ident)
                continue
            rest = rest.removesuffix("/")
            if rest == "/":
                rest = ""
            host = mirrors.lang_host(host_raw)
            host = mirrors.aliases.get(host, host)
            canonical = host + (("/" + rest) if rest else "")
            seen.add(canonical)
            target = mirrors.mirrors.get(host, host)
            seen.add(target + (("/" + rest) if rest else ""))
            if rule and rule.id:
                value = _seen_id_value(url, rule.id)
                if value:
                    seen.add(f"id:{rule.key or rule.host}:{value}")
    return seen, seen


def record_manual_row(archive: str | Path, row: Row) -> None:
    """Prepend one manual row (newest first) under the writer lock.

    The row is always added, even when the URL is already archived: a manual
    download is a distinct record of the user completing that link by hand.
    """
    p = Path(archive)
    p.parent.mkdir(parents=True, exist_ok=True)
    line = format_row(row)
    with _locked(p):
        tmp = p.with_suffix(p.suffix + ".tmp")
        with tmp.open("wb") as out:
            out.write((line + "\r\n").encode(_UTF8))
            if p.exists():
                with p.open("rb") as src:
                    shutil.copyfileobj(src, out, length=1024 * 1024)
        tmp.replace(p)


def merge_pending(
    pending: str | Path,
    archive: str | Path,
    seen: set[str],
    archived: set[str],
    knowledge: Knowledge,
    *,
    write: bool = True,
) -> MergeResult:
    """Fold ``fold-pending.tsv`` into the archive (newest row on top)."""
    with _locked(Path(archive)):
        return _merge_pending_unlocked(
            pending, archive, seen, archived, knowledge, write=write
        )


def _merge_pending_unlocked(
    pending: str | Path,
    archive: str | Path,
    seen: set[str],
    archived: set[str],
    knowledge: Knowledge,
    *,
    write: bool = True,
) -> MergeResult:
    """Fold ``fold-pending.tsv`` into the archive (newest row on top).

    The common batch is entirely new URLs. That case never builds the old
    row-key index (it used to cost ~20 s and ~250 MB on a 26 MB archive): it
    only scans for exact URLs, then prepends the new rows and copies the old
    file bytes. Canonical keys and ids are consulted only for the few pending
    rows the in-memory ``seen`` set already knows, or when that set is empty
    (a stale cache, as in tests or after a manual archive edit).
    """
    pending_p = Path(pending)
    archive_p = Path(archive)
    rows = _read_lines(pending_p)
    if not rows:
        return MergeResult()

    pending: list[tuple[str, list[str], str, tuple[str, ...], str]] = []
    pending_urls: dict[str, list[int]] = {}
    for row in rows:
        fields = row.split("\t")
        if len(fields) < 3 or not fields[1]:
            continue
        url = fields[1]
        pos = len(pending)
        pending.append((row, fields, url, knowledge.keys(url), knowledge.seen_id(url)))
        pending_urls.setdefault(url, []).append(pos)

    if not pending:
        if write:
            _write_lines(pending_p, [])
        return MergeResult()

    # Exact URLs already in the archive. A current ``seen`` set already holds
    # every stored URL, so the scan is needed only when that set is empty (a
    # fresh archive, a test, or a manual edit before the next pass refreshes it).
    exact_rows: dict[int, int] = {}
    if not seen:
        try:
            index = -1
            with archive_p.open(encoding=_UTF8, errors="replace") as fh:
                for line in fh:
                    if not line.strip():
                        continue
                    index += 1
                    tab = line.find("\t")
                    if tab < 0:
                        continue
                    tab2 = line.find("\t", tab + 1)
                    url = line[tab + 1:] if tab2 < 0 else line[tab + 1:tab2]
                    url = url.rstrip("\r\n")
                    for pos in pending_urls.get(url, ()):
                        exact_rows.setdefault(pos, index)
        except OSError:
            pass

    known = set(exact_rows)
    for pos, (_, _, url, keys, ident) in enumerate(pending):
        if url in seen or any(key in seen for key in keys) or (
            ident and ident in seen
        ):
            known.add(pos)
    # Empty seen with a non-empty archive is a stale cache. Match canonically
    # before treating anything as new.
    if not seen:
        try:
            has_rows = archive_p.stat().st_size > 0
        except OSError:
            has_rows = False
        if has_rows:
            known.update(range(len(pending)))

    # Fast path: every pending row is new. No key index and no archive list.
    if not known:
        keep: list[str] = []
        added: set[str] = set()
        for row, _, url, keys, ident in pending:
            if url in added or any(key in added for key in keys) or (
                ident and ident in added
            ):
                continue          # same URL twice in one batch: one row
            added.add(url)
            added.update(keys)
            if ident:
                added.add(ident)
            keep.append(row)
            values = [url, *keys]
            if ident:
                values.append(ident)
            seen.update(values)
            if archived is not seen:
                archived.update(values)
        if write:
            if keep:
                # pending holds rows oldest-first, the archive is newest-first
                _prepend_lines(archive_p, reversed(keep))
            _write_lines(pending_p, [])
        return MergeResult(added=len(keep), grown=0)

    existing = _read_lines(archive_p)
    row_for_pending = dict(exact_rows)

    # Only look for canonical/id variants of the pending rows that can match.
    # The archive stores canonical URLs, so most variants match by raw URL
    # against the pending row's keys (mirror pairs included). Only the rows
    # still unmatched need canon()/seen_id() on every archive line - the
    # expensive pass that used to run for every duplicate batch.
    canonical = [pos for pos in sorted(known) if pos not in exact_rows]
    if canonical:
        wanted_urls: dict[str, list[int]] = {}
        wanted_ids: dict[str, list[int]] = {}
        for pos in canonical:
            _, _, url, keys, ident = pending[pos]
            for key in (url, *keys):
                wanted_urls.setdefault(key, []).append(pos)
            if ident:
                wanted_ids.setdefault(ident, []).append(pos)

        remaining = set(canonical)
        for index, line in enumerate(existing):
            fields = line.split("\t")
            if len(fields) < 2 or not fields[1]:
                continue
            for pos in wanted_urls.get(fields[1], ()):
                row_for_pending.setdefault(pos, index)
                remaining.discard(pos)

        if remaining:
            for index, line in enumerate(existing):
                fields = line.split("\t")
                if len(fields) < 2 or not fields[1]:
                    continue
                url = fields[1]
                c = knowledge.canon(url)
                for pos in wanted_urls.get(c, ()):
                    row_for_pending.setdefault(pos, index)
                    remaining.discard(pos)
                ident = knowledge.seen_id(url)
                if ident:
                    for pos in wanted_ids.get(ident, ()):
                        row_for_pending.setdefault(pos, index)
                        remaining.discard(pos)
                if not remaining:
                    break

    keep: list[str] = []
    added: set[str] = set()
    grown = 0
    for pos, (row, fields, url, keys, ident) in enumerate(pending):
        index = row_for_pending.get(pos)
        if index is not None and index >= len(existing):
            index = None

        if index is None:
            if url in added or any(key in added for key in keys) or (
                ident and ident in added
            ):
                continue          # same URL twice in one batch: one row
            added.add(url)
            added.update(keys)
            if ident:
                added.add(ident)
            keep.append(row)
            values = [url, *keys]
            if ident:
                values.append(ident)
            seen.update(values)
            if archived is not seen:
                archived.update(values)
            continue

        old = existing[index].split("\t")
        while len(old) < 5:
            old.append("")
        names = [n for n in old[2].split(";") if n]
        sizes = [s for s in old[3].split(";") if s] if old[3] else []
        while len(sizes) < len(names):
            sizes.append("0")
        new_names = [n for n in fields[2].split(";") if n]
        new_sizes = [s for s in fields[3].split(";") if s] if len(fields) > 3 and fields[3] else []
        new_folder = fields[4].strip() if len(fields) > 4 else ""

        changed = False
        if old[1] and "#" not in old[1] and "#" in url:
            # A partial retry now carries the MEGA passkey; let it repair a
            # row that was stored without one.
            old[1] = url
            changed = True
        for name_pos, name in enumerate(new_names):
            size = (
                new_sizes[name_pos]
                if name_pos < len(new_sizes) and new_sizes[name_pos]
                else "0"
            )
            if name in names:
                at = names.index(name)
                if sizes[at] == "0" and size != "0":
                    sizes[at] = size
                    changed = True
            else:
                names.append(name)
                sizes.append(size)
                changed = True
        if new_folder and not old[4].strip():
            old[4] = new_folder
            changed = True
        if changed:
            old[2] = ";".join(names)
            old[3] = ";".join(sizes)
            existing[index] = "\t".join(old)
            grown += 1

    if write:
        if keep or grown:
            # pending holds rows oldest-first, the archive is newest-first
            _write_lines(archive_p, chain(reversed(keep), existing))
        _write_lines(pending_p, [])
    return MergeResult(added=len(keep), grown=grown)
