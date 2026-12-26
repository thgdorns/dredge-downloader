#!/usr/bin/env python3
"""Scan the default download folder for URLs and passwords, write HTML reports.

This is the standalone URL hunter, wired to dredge: the folders default to the
default destination in ``config/dredge.conf`` and its folder on each fallback
drive. The reports are ``reports/url-scan.html`` and ``reports/passwords.html``:
each scan adds to them and they hold every result to date, newest first. The
per-scan files from before (``url-scan-<stamp>.*``) are read in once. The
metadata it read (``*.description`` and the ``*.json`` sidecars) is sent to the
recycle bin afterwards (its only content of interest is what was just
extracted), and both reports are opened at the end.

By default it reads the two sidecar kinds the downloaders leave behind:

    *.description        yt-dlp's video or playlist description
    <name>.<ext>.json    pawchive/kemono metadata (photo.jpg.json)

A plain ``something.json`` (or mod data such as ``Shu.upgrades.json``) is not a
downloader sidecar and is left alone. A sidecar is read for its ``content``
field only: the ``attachments`` / ``file`` URLs in it point at the files
already on disk.

Besides URLs it collects the passwords posts hand out (``pass is xyz``,
``password: xy``, ``password is the usual``, ``解压密码：777``, ``密码是abc``,
``パスワード：テスト``, ``비밀번호: 1234``) in English, Spanish, Japanese,
Chinese and Korean.

Once a URL is in the report it has done its job, so the metadata that carried
it is sent to the recycle bin (see ``--keep-metadata``).

Duplicate values are merged into one row, with every file that contained it
joined by ``;``. A mega/mediafire/drive link is not reported at all: it is
appended to ``data/clipboard.txt`` as ``url<TAB>folder``, pointing at the
author's folder (the first subfolder under the scanned root), so it waits for
review in the clipboard instead of being queued automatically.

Each HTML page is a self-contained sortable/filterable table with two columns:
    1. value -- the URL or password that was found, followed by a literal tab
       and the author's name (the first subfolder under the scan root), so a
       row can be copied into queue.txt as ``value<TAB>author``
    2. Found in -- the absolute path(s) of the file(s) that contained it

Examples:
    py tools\\url_scan.py                  # default destination, sidecars only
    py tools\\url_scan.py -e .json         # every .json, sidecar or not
    py tools\\url_scan.py -e '*'           # every file
    py tools\\url_scan.py --no-queue       # leave file-host links in the report
    py tools\\url_scan.py --keep-metadata  # do not recycle what was scanned
    py tools\\url_scan.py --no-passwords   # URLs only
    py tools\\url_scan.py --no-open -q     # headless run
"""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

from dredge.config import Paths, Settings
from dredge.destinations import apply_fallback, drive_letters

ROOT = Path(__file__).resolve().parent.parent

# What a default scan reads: yt-dlp descriptions and the JSON sidecars
# pawchive/kemono write next to every file.
DEFAULT_EXTENSIONS = (".description", ".json")

# One report per kind, rewritten by every scan with all results to date. The
# rows are kept in a data block inside the page, so the HTML is the record.
URL_REPORT = "url-scan.html"
PASSWORD_REPORT = "passwords.html"
_DATA_RE = re.compile(
    r'<script id="scan-data" type="application/json">(.*?)</script>', re.DOTALL
)
_LEGACY_STAMP = re.compile(r"(?:url-scan|passwords)-(\d{8})-(\d{6})\.(?:html|tsv)$")
_LEGACY_ROW = re.compile(
    r'<tr class="row"><td class="value">(.*?)</td><td class="paths">(.*?)</td></tr>',
    re.DOTALL,
)

# Links that are queued instead of reported: each one names a file the post is
# handing out, so dredge fetches it directly into the folder the link was found
# in.
FILEHOSTS = (
    "mediafire.com", "drive.google.com", "docs.google.com", "mega.nz", "mega.io",
)

# The extension in front of ".json" has to be a real file kind: mod data named
# "Shu.upgrades.json" is not a downloader sidecar and must not be recycled.
SIDECAR_EXTENSIONS = frozenset({
    ".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".avif", ".tif", ".tiff",
    ".mp4", ".webm", ".mkv", ".mov", ".avi", ".m4v", ".wmv", ".ts", ".vob",
    ".mp3", ".m4a", ".flac", ".wav", ".ogg", ".opus",
    ".zip", ".rar", ".7z", ".tar", ".gz", ".z01", ".psd", ".clip", ".pdf",
    ".txt", ".epub", ".apk",
})

# --------------------------------------------------------------------------
# URL detection
# --------------------------------------------------------------------------

# Anything with a scheme, e.g. https://, ftp://, s3://, postgres://, ws://
# plus mailto: links. Stops at whitespace, quotes, angle brackets, JSON
# escapes that we did not decode, pipes (markdown tables) and backticks.
_SCHEME_URL = r"[A-Za-z][A-Za-z0-9+.\-]*://[^\s\"'<>\\^`|]+"
_MAILTO_URL = r"mailto:[^\s\"'<>\\^`|]+"
URL_RE = re.compile(f"(?:{_SCHEME_URL})|(?:{_MAILTO_URL})", re.IGNORECASE)

# Punctuation that is far more likely to be sentence/markdown noise than
# part of the URL itself.
_TRAILING_JUNK = ".,;:!?'\"\u201d\u2019\u00bb)]}>*"

# --------------------------------------------------------------------------
# Password detection
# --------------------------------------------------------------------------

# The words a post uses to hand over an archive password, in the five languages
# these creators write in. Bare "pass"/"code"/"clave"/"暗号" are included on
# purpose: the report is read by a human, so a false positive is cheaper than a
# missed password. Longest first so "password" wins over "pass".
_PASSWORD_HINTS = "|".join(sorted({
    # English
    "password", "passwd", "passcode", "pass", "pwd", "pw", "code", "secret",
    # Spanish
    "contraseña", "contrasena", "clave",
    # Japanese
    "パスワード", "解凍パスワード", "解凍パス", "パス", "合言葉", "暗証番号",
    # Chinese
    "解压密码", "解壓密碼", "压缩密码", "解压码", "解壓碼", "提取码", "密码", "密碼",
    # Korean
    "비밀번호", "패스워드", "비번", "암호",
}, key=len, reverse=True))

# After the hint: an optional "is/es/是/=/:…" and then the value, which runs to
# the end of the sentence so a phrase like "the usual" stays whole. The hint,
# the link word and the colon stay on one line: a label with nothing after it
# (an empty line) must not swallow the next paragraph.
# Short hints that are ordinary words on their own ("pass by", "code of
# conduct"): they only count when a separator follows ("pass is", "pass:",
# "pw="). The explicit ones may be followed by the value directly.
_BARE_HINTS = {"pass", "pwd", "pw", "code", "secret", "パス", "暗号"}

PASSWORD_RE = re.compile(
    r"(?P<hint>" + _PASSWORD_HINTS + r")(?![A-Za-z])[ \t]*"
    r"(?:(?P<link>is|are|was|were|es|son|está|esta|是|为|為)|(?P<eq>=|＝))?[ \t]*"
    r"(?P<colon>[:：])?[ \t]*"
    r"(?P<value>[^\s<>{}\[\]()\"'|;:：、。\n][^<>{}\[\]()\"'|;、。\n]{0,60})",
    re.IGNORECASE,
)


def _clean_url(url: str) -> str:
    """Drop trailing punctuation, keeping balanced brackets like /wiki/Foo_(bar)."""
    while url:
        last = url[-1]
        if last not in _TRAILING_JUNK:
            break
        if last == ")" and url.count("(") >= url.count(")"):
            break
        if last == "]" and url.count("[") >= url.count("]"):
            break
        if last == "}" and url.count("{") >= url.count("}"):
            break
        url = url[:-1]
    return url


def decode_json_escapes(text: str) -> str:
    r"""Turn JSON-style escapes into characters so URLs are found intact.

    Handles ``\/`` -> ``/`` and ``\uXXXX`` (including ``\u0026`` -> ``&``).
    Lone surrogates are dropped; they never belong in a URL.
    """
    if "\\" not in text:
        return text
    text = text.replace("\\/", "/")

    def repl(match: re.Match[str]) -> str:
        codepoint = int(match.group(1), 16)
        if 0xD800 <= codepoint <= 0xDFFF:
            return ""
        return chr(codepoint)

    return re.sub(r"\\u([0-9a-fA-F]{4})", repl, text)


def extract_urls(text: str) -> list[str]:
    """Return every distinct URL in ``text``, in order of first appearance."""
    seen: set[str] = set()
    urls: list[str] = []
    for match in URL_RE.finditer(text):
        url = _clean_url(match.group(0))
        if not url or url in seen:
            continue
        seen.add(url)
        urls.append(url)
    return urls


# Values that describe the password instead of being one ("password protected
# archive", "password is required"). "the usual" is deliberately not here.
_PASSWORD_STOPWORDS = {
    "protected", "required", "needed", "incorrect", "wrong", "unknown", "private",
}

# "...del archivo: abc123" / "...del zip es 4321": the value is after the last
# separator. A colon with no space after it (https://…) is left alone.
_PASSWORD_SPLIT = re.compile(r"(?:[:：]|\b(?:es|is|son|are)\b)\s+")


def extract_passwords(text: str) -> list[str]:
    """Passwords hinted at in ``text``, in order of first appearance.

    ``pass is xyz``, ``password: xy``, ``password is xyz``, ``pass is the
    usual``, ``解压密码：777``, ``密码是abc``, ``パスワード：テスト``,
    ``비밀번호: 1234`` all yield the value after the hint, phrase included.
    """
    seen: set[str] = set()
    found: list[str] = []
    for match in PASSWORD_RE.finditer(text):
        hint = match.group("hint").lower()
        separator = bool(
            match.group("link") or match.group("eq") or match.group("colon")
        )
        if hint in _BARE_HINTS and not separator:
            continue
        value = match.group("value")
        # "clave del archivo: abc123" / "contraseña del zip es 4321": the value
        # follows the last separator, the words before it name the archive
        parts = _PASSWORD_SPLIT.split(value)
        if len(parts) > 1 and parts[-1].strip():
            value = parts[-1]
        # "777. Enjoy!" - the sentence ends at the full stop
        value = re.split(r"(?<=[.!?。！？])\s+", value, maxsplit=1)[0]
        value = value.strip().strip("*`").strip().strip(".,;:!?。").strip()
        if not value:
            continue
        if value.split()[0].lower().strip(".,;:") in _PASSWORD_STOPWORDS:
            continue
        if value in seen:
            continue
        seen.add(value)
        found.append(value)
    return found


# --------------------------------------------------------------------------
# File discovery / reading
# --------------------------------------------------------------------------

def normalise_extensions(values: list[str]) -> set[str] | None:
    """Normalise ``.json``/``json``/``*.json`` style values. None means "all"."""
    exts: set[str] = set()
    for value in values:
        for part in value.replace(",", " ").split():
            part = part.strip().lower()
            if part in {"*", "all", ".*"}:
                return None
            if not part.startswith("."):
                part = "." + part
            exts.add(part)
    return exts or None


def is_sidecar(path: Path) -> bool:
    """``photo.jpg.json`` and kemono's ``post.json`` are metadata sidecars."""
    if path.suffix.lower() != ".json":
        return False
    if path.name.lower() == "post.json":
        return True
    suffixes = path.suffixes
    if len(suffixes) < 2:
        return False
    return suffixes[-2].lower() in SIDECAR_EXTENSIONS


def json_content(text: str) -> str | None:
    """The post body of a kemono/pawchive sidecar, or ``None`` when it has none.

    Those sidecars carry the post's own text in ``content`` and every downloaded
    file in ``attachments``/``file``; only the body can hold links the user
    wants back, the attachments are the files themselves.
    """
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    body = data.get("content")
    return body if isinstance(body, str) else None


def iter_files(
    root: Path,
    exts: set[str] | None,
    recursive: bool,
    exclude: list[str],
    sidecar_only: bool = False,
) -> list[Path]:
    walker = root.rglob("*") if recursive else root.glob("*")
    files: list[Path] = []
    for path in walker:
        if not path.is_file():
            continue
        if exts is not None and path.suffix.lower() not in exts:
            continue
        if sidecar_only and path.suffix.lower() == ".json" and not is_sidecar(path):
            continue
        if any(path.match(pattern) for pattern in exclude):
            continue
        files.append(path)
    files.sort(key=lambda p: str(p).lower())
    return files


def decode_bytes(data: bytes, encoding: str) -> str:
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return data.decode("utf-16", "replace")
    for enc in (encoding, "utf-8", "cp1252", "latin-1"):
        try:
            return data.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return data.decode("utf-8", "replace")


def looks_binary(data: bytes) -> bool:
    return b"\x00" in data[:8192]


def read_file(
    path: Path,
    encoding: str,
    max_size: int | None,
    include_binary: bool,
) -> str | None:
    try:
        size = path.stat().st_size
        if max_size is not None and size > max_size:
            return None
        data = path.read_bytes()
    except OSError as exc:
        print(f"warning: cannot read {path}: {exc}", file=sys.stderr)
        return None

    if not include_binary:
        utf16 = data[:2] in (b"\xff\xfe", b"\xfe\xff")
        if not utf16 and looks_binary(data):
            return None
    return decode_bytes(data, encoding)


def is_filehost(url: str) -> bool:
    """True for the links that belong in the queue, not in the report."""
    host = (urlsplit(url).hostname or "").lower().removeprefix("www.")
    return any(host == d or host.endswith("." + d) for d in FILEHOSTS)


def merge_rows(rows: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """One row per value; the files it was found in are joined with ``;``."""
    merged: dict[str, list[str]] = {}
    for value, path in rows:
        paths = merged.setdefault(value, [])
        if path not in paths:
            paths.append(path)
    return [(value, ";".join(paths)) for value, paths in merged.items()]


def author_of(path: Path, root: Path) -> str:
    """The first folder under the scan root, or ``""`` for a root file."""
    try:
        relative = path.relative_to(root)
    except ValueError:
        return ""
    return relative.parts[0] if len(relative.parts) > 1 else ""


def author_for(paths: str, root: Path | None) -> str:
    """The first author among a row's source paths, or ``""``."""
    if root is None:
        return ""
    for raw in paths.split(";"):
        if not raw:
            continue
        author = author_of(Path(raw), root)
        if author:
            return author
    return ""


def clipboard_links(path: Path, rows: list[tuple[str, str]]) -> tuple[int, int]:
    """Append ``url<TAB>folder`` lines to clipboard.txt; returns ``(added, already present)``."""
    if not rows:
        return 0, 0
    existing: set[str] = set()
    if path.exists():
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            existing.add(line.split("\t", 1)[0].strip())
    lines: list[str] = []
    skipped = 0
    for url, folder in rows:
        if not folder or url in existing:
            skipped += 1
            continue
        existing.add(url)
        lines.append(f"{url}\t{folder}")
    if lines:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8", newline="") as handle:
            for line in lines:
                handle.write(line + "\r\n")
    return len(lines), skipped


_REPORT_JS = """
(function () {
  "use strict";
  const table = document.getElementById("t");
  const tbody = table.tBodies[0];
  const all = Array.from(tbody.rows);
  const q = document.getElementById("q");
  let key = "time";
  let dir = -1;
  function apply() {
    const needle = q.value.trim().toLowerCase();
    for (const row of all) {
      row.style.display =
        !needle || row.textContent.toLowerCase().includes(needle) ? "" : "none";
    }
    const idx = key === "value" ? 0 : key === "paths" ? 1 : 2;
    const sorted = all.slice().sort(function (a, b) {
      const x = a.cells[idx].textContent.toLowerCase();
      const y = b.cells[idx].textContent.toLowerCase();
      return (x < y ? -1 : x > y ? 1 : 0) * dir;
    });
    for (const row of sorted) tbody.appendChild(row);
  }
  document.querySelectorAll("th[data-key]").forEach(function (th) {
    th.addEventListener("click", function () {
      if (key === th.dataset.key) dir = -dir;
      else { key = th.dataset.key; dir = 1; }
      document.querySelectorAll("th[data-key]").forEach(function (other) {
        other.classList.remove("sorted", "asc", "desc");
      });
      th.classList.add("sorted", dir === 1 ? "asc" : "desc");
      apply();
    });
  });
  tbody.addEventListener("click", function (event) {
  if (event.target.closest("a")) return;
  const row = event.target.closest("tr.row");
  if (row) row.classList.toggle("open");
});
q.addEventListener("input", apply);
  document.getElementById("reset").addEventListener("click", function () {
    q.value = "";
    key = "time";
    dir = -1;
    document.querySelectorAll("th[data-key]").forEach(function (th) {
      th.classList.remove("sorted", "asc", "desc");
    });
    apply();
  });
  apply();
})();
"""


def _stamp_time(name: str) -> str:
    """``url-scan-20261110-194936.html`` -> ``2026-11-10 19:49:36``."""
    match = _LEGACY_STAMP.search(name)
    if not match:
        return ""
    day, clock = match.groups()
    return f"{day[:4]}-{day[4:6]}-{day[6:]} {clock[:2]}:{clock[2:4]}:{clock[4:]}"


def _legacy_rows(reports: Path, kind: str) -> list[tuple[str, str, str]]:
    """Rows from the per-scan files written before there was one report per kind."""
    prefix = "url-scan" if kind == "url" else "passwords"
    found: list[tuple[str, str, str]] = []
    names = sorted(reports.glob(f"{prefix}-*.html")) + sorted(reports.glob(f"{prefix}-*.tsv"))
    for path in names:
        when = _stamp_time(path.name)
        if not when:
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        if path.suffix == ".tsv":
            for line in text.splitlines():
                value, _, source = line.partition("\t")
                if value.strip() and source.strip():
                    found.append((value.strip(), source.strip(), when))
            continue
        for value_cell, paths_cell in _LEGACY_ROW.findall(text):
            value_cell = value_cell.split('<span class="author">', 1)[0]
            link = re.search(r'<a href="([^"]*)"', value_cell)
            code = re.search(r"<code>(.*?)</code>", value_cell, re.DOTALL)
            if link:
                value = html.unescape(link.group(1))
            elif code:
                value = html.unescape(code.group(1))
            else:
                value = html.unescape(value_cell.strip())
            for source in re.findall(r'<div class="path">(.*?)</div>', paths_cell):
                found.append((value, html.unescape(source), when))
    return found


def _stored_rows(path: Path) -> list[tuple[str, str, str]]:
    """The results a report already holds, read back from its data block."""
    if not path.exists():
        return []
    match = _DATA_RE.search(path.read_text(encoding="utf-8", errors="replace"))
    if not match:
        return []
    return [(row["value"], row["path"], row["time"]) for row in json.loads(match.group(1))]


def merge_results(*sources: list[tuple[str, str, str]]) -> list[tuple[str, str, str]]:
    """One row per (value, source file); the earliest time it was found wins."""
    earliest: dict[tuple[str, str], str] = {}
    for rows in sources:
        for value, source, when in rows:
            key = (value, source)
            if key not in earliest or when < earliest[key]:
                earliest[key] = when
    return [(value, source, when) for (value, source), when in earliest.items()]


def group_rows(flat: list[tuple[str, str, str]]) -> list[tuple[str, str, str]]:
    """One table row per value, newest first: ``(value, sources joined by ;, time)``."""
    grouped: dict[str, list] = {}
    for value, source, when in flat:
        entry = grouped.setdefault(value, [[], when])
        if source not in entry[0]:
            entry[0].append(source)
        entry[1] = min(entry[1], when)
    rows = [(value, ";".join(sources), when) for value, (sources, when) in grouped.items()]
    rows.sort(key=lambda row: row[2], reverse=True)
    return rows


def _data_json(flat: list[tuple[str, str, str]]) -> str:
    data = [{"value": value, "path": source, "time": when} for value, source, when in flat]
    return json.dumps(data, ensure_ascii=False).replace("</", "<\\/")


def _value_html(value: str) -> str:
    """A URL as a link, a password as inline code."""
    safe = html.escape(value, quote=True)
    if value.lower().startswith(("http://", "https://")):
        return f'<a href="{safe}" rel="noreferrer">{safe}</a>'
    return f"<code>{safe}</code>"


def render_report(
    title: str,
    flat: list[tuple[str, str, str]],
    *,
    files: int,
    generated: str | None = None,
    roots: list[Path] | None = None,
    show=lambda value: True,
) -> str:
    """One self-contained sortable/filterable HTML table.

    When ``root`` is the scan folder, each value is followed by a literal tab
    and the first subfolder it came from (the author), so the cell can be
    copied straight into ``queue.txt`` as ``value<TAB>author``.
    """
    grouped = [row for row in group_rows(flat) if show(row[0])]
    stamp = generated or time.strftime("%Y-%m-%d %H:%M")
    parts = [
        "<!doctype html>",
        '<html lang="en"><head><meta charset="utf-8">',
        f"<title>{html.escape(title)}</title>",
        "<style>",
        (
            ":root{color-scheme:light dark}"
            "body{font:15px/1.5 system-ui,Segoe UI,sans-serif;max-width:1400px;margin:2rem auto;"
            "padding:0 1rem;color:#1d1d1f;background:#fff}"
            "h1{font-size:1.5rem;margin:0 0 .25rem}"
            ".meta{color:#666;margin:0 0 1rem}"
            ".controls{display:flex;flex-wrap:wrap;gap:.6rem;align-items:end;margin:1rem 0}"
            ".controls input{font:inherit;padding:.3rem .45rem;border:1px solid #c9c9cf;"
            "border-radius:6px;background:transparent;color:inherit;min-width:22rem}"
            ".controls button{font:inherit;padding:.3rem .7rem;border:1px solid #c9c9cf;"
            "border-radius:6px;background:transparent;color:inherit}"
            "table{border-collapse:collapse;width:100%}"
            "th,td{text-align:left;padding:.35rem .5rem;border-bottom:1px solid #e4e4e8;"
            "vertical-align:top}"
            "th{position:sticky;top:0;background:#fff;cursor:pointer;user-select:none;"
            "white-space:nowrap}"
            "th.sorted.asc::after{content:' \\25B2'}th.sorted.desc::after{content:' \\25BC'}"
            "td.value,td.paths{max-width:0;overflow:hidden;text-overflow:ellipsis;"
            "white-space:nowrap}"
            "td.paths{color:#555}"
            ".path{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}"
            ".path.more{display:none}"
            "tr.row{cursor:pointer}"
            "tr.row.open td{max-width:none;overflow:visible;white-space:normal}"
            "tr.row.open .path{overflow:visible;white-space:normal;word-break:break-all}"
            "tr.row.open .path.more{display:block}"
            ".count{color:#666;font-size:.9em}"
            ".author{color:#666;font-size:.9em}"
            ".hint{color:#666;margin:-.6rem 0 1rem;font-size:.9rem}"
            "a{color:#0645ad}code{font-size:.95em}"
            "@media (prefers-color-scheme:dark){body{background:#111;color:#eee}"
            "th{background:#111}th,td{border-color:#333}.controls input,.controls button{"
            "border-color:#555}a{color:#8ab4f8}td.paths{color:#aaa}"
            ".author,.hint{color:#aaa}}"
        ),
        "</style></head><body>",
        f"<h1>{html.escape(title)}</h1>",
        f'<p class="meta">{len(grouped)} unique value(s) from {files} file(s); generated {stamp}</p>',
        '<p class="hint">Copy a row\'s value as <code>value&lt;TAB&gt;author</code> for queue.txt. Click a row to show every file.</p>',
        '<div class="controls">',
        '<input id="q" type="search" placeholder="Filter value or path..." aria-label="Filter">',
        '<button id="reset" type="button">Reset</button>',
        "</div>",
        '<table id="t"><thead><tr>',
        '<th data-key="value">Value</th><th data-key="paths">Found in</th><th data-key="time" class="sorted desc">Found at</th>',
        "</tr></thead><tbody>",
    ]
    for value, paths, when in grouped:
        items = [path for path in paths.split(";") if path]
        cells = "".join(
            f'<div class="path{" more" if index else ""}">{html.escape(path)}'
            + (f' <span class="count">({len(items)} files)</span>' if index == 0 and len(items) > 1 else "")
            + "</div>"
            for index, path in enumerate(items)
        )
        value_html = _value_html(value)
        author = next((a for a in (author_for(paths, r) for r in roots or []) if a), "")
        if author:
            value_html += f'<span class="author">\t{html.escape(author)}</span>'
        parts.append(
            '<tr class="row">'
            f'<td class="value">{value_html}</td>'
            f'<td class="paths">{cells}</td>'
            f'<td class="time">{html.escape(when)}</td>'
            "</tr>"
        )
    parts.extend([
        "</tbody></table>",
        f'<script id="scan-data" type="application/json">{_data_json(flat)}</script>',
        "<script>",
        _REPORT_JS,
        "</script>",
        "</body></html>",
    ])
    return "\n".join(parts) + "\n"


def write_html(
    path: Path,
    title: str,
    flat: list[tuple[str, str, str]],
    *,
    files: int,
    roots: list[Path] | None = None,
    show=lambda value: True,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        render_report(title, flat, files=files, roots=roots, show=show),
        encoding="utf-8",
        newline="",
    )


# --------------------------------------------------------------------------
# Dredge wiring
# --------------------------------------------------------------------------

def default_destinations(root: Path) -> list[Path]:
    """The default destination and its folder on each fallback drive that exists."""
    settings = apply_fallback(Settings.load(Paths(root)))
    base = Path(settings.destinations[settings.default_dest].path)
    tail = base.relative_to(base.anchor)
    found = [base]
    for drive in drive_letters(",".join(settings.dest_fallback)):
        found.append(Path(drive + "\\") / tail)
    unique: list[Path] = []
    for candidate in found:
        if candidate.is_dir() and candidate not in unique:
            unique.append(candidate)
    return unique


def folder_of(source: str, folders: list[Path]) -> Path | None:
    """The scanned folder a source file sits under."""
    for folder in folders:
        try:
            Path(source).relative_to(folder)
        except ValueError:
            continue
        return folder
    return None


def open_report(path: Path) -> None:
    """Open the HTML report in the desktop's browser."""
    try:
        if sys.platform == "win32":
            os.startfile(str(path), "open")  # type: ignore[attr-defined]
        else:
            subprocess.Popen(
                ["xdg-open", str(path)],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
    except OSError as exc:
        print(f"warning: could not open {path}: {exc}", file=sys.stderr)


# --------------------------------------------------------------------------
# Recycle bin
# --------------------------------------------------------------------------

def _recycle_windows(paths: list[Path]) -> tuple[int, list[str]]:
    """SHFileOperation with FOF_ALLOWUNDO: the Recycle Bin, never a cold delete."""
    import ctypes
    from ctypes import wintypes

    class SHFILEOPSTRUCTW(ctypes.Structure):
        _fields_ = [
            ("hwnd", wintypes.HWND),
            ("wFunc", wintypes.UINT),
            ("pFrom", wintypes.LPCWSTR),
            ("pTo", wintypes.LPCWSTR),
            ("fFlags", ctypes.c_uint16),          # FILEOP_FLAGS is a WORD
            ("fAnyOperationsAborted", wintypes.BOOL),
            ("hNameMappings", ctypes.c_void_p),
            ("lpszProgressTitle", wintypes.LPCWSTR),
        ]

    FO_DELETE = 3
    FOF_SILENT = 0x0004
    FOF_NOCONFIRMATION = 0x0010
    FOF_ALLOWUNDO = 0x0040
    FOF_NOERRORUI = 0x0400
    flags = FOF_ALLOWUNDO | FOF_NOCONFIRMATION | FOF_SILENT | FOF_NOERRORUI

    done = 0
    failed: list[str] = []
    for start in range(0, len(paths), 200):
        chunk = paths[start:start + 200]
        listing = "\0".join(str(p) for p in chunk) + "\0\0"
        source = ctypes.create_unicode_buffer(listing)
        op = SHFILEOPSTRUCTW(
            None, FO_DELETE, ctypes.cast(source, wintypes.LPCWSTR), None,
            flags, False, None, None,
        )
        code = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
        if code == 0 and not op.fAnyOperationsAborted:
            done += len(chunk)
        else:
            failed.extend(str(p) for p in chunk)
    return done, failed


def _recycle_posix(paths: list[Path]) -> tuple[int, list[str]]:
    """``gio trash`` (GNOME/KDE) or ``trash-put``; nothing when neither exists."""
    tool = None
    for name in ("gio", "trash-put"):
        if shutil.which(name):
            tool = name
            break
    if tool is None:
        return 0, [str(p) for p in paths]

    done = 0
    failed: list[str] = []
    for path in paths:
        argv = (
            ["gio", "trash", "--", str(path)] if tool == "gio"
            else ["trash-put", "--", str(path)]
        )
        try:
            subprocess.run(argv, check=False, capture_output=True)
        except OSError:
            pass
        if path.exists():
            failed.append(str(path))
        else:
            done += 1
    return done, failed


def recycle(paths: list[Path]) -> tuple[int, list[str]]:
    """Send files to the desktop's recycle bin / trash. Never deletes outright."""
    if not paths:
        return 0, []
    if sys.platform == "win32":
        return _recycle_windows(paths)
    return _recycle_posix(paths)


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Recursively find URLs in files and write them to a "
                    "sortable HTML report (value + absolute file path).",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__.split("Examples:", 1)[1] if "Examples:" in __doc__ else None,
    )
    parser.add_argument(
        "--root", default=str(ROOT),
        help="dredge root holding config/ and reports/ (default: the folder "
             "above this script)",
    )
    parser.add_argument(
        "folder", nargs="?", default=None,
        help="folder to scan (default: the default destination and its fallback-drive folders)",
    )
    parser.add_argument(
        "-o", "--output", default=None,
        help="URL report path (default: reports/url-scan.html)",
    )
    parser.add_argument(
        "-e", "--ext", "--extensions", nargs="+", default=None,
        dest="ext",
        help="file extensions to scan (default: .description plus the "
             "<name>.<ext>.json sidecars pawchive/kemono write). Pass "
             "'-e .json' to scan every .json, or '*' for every file",
    )
    parser.add_argument(
        "--no-recursive", action="store_true",
        help="only scan the top level of the folder",
    )
    parser.add_argument(
        "--exclude", nargs="+", default=[], metavar="GLOB",
        help="glob patterns to skip, matched against the full path "
             "(e.g. --exclude '*/node_modules/*' '*.min.js')",
    )
    parser.add_argument(
        "--include-binary", action="store_true",
        help="do not skip files that look binary (contain NUL bytes)",
    )
    parser.add_argument(
        "--max-size", type=int, default=None, metavar="BYTES",
        help="skip files larger than this many bytes",
    )
    parser.add_argument(
        "--encoding", default="utf-8-sig",
        help="encoding to try first (default: utf-8-sig; falls back to "
             "utf-8, cp1252, latin-1)",
    )
    parser.add_argument(
        "--json-escapes", dest="json_escapes", action="store_true", default=True,
        help="decode JSON-style escapes like \\/ and \\u0026 (default: on)",
    )
    parser.add_argument(
        "--no-json-escapes", dest="json_escapes", action="store_false",
        help="do not decode JSON-style escapes",
    )
    parser.add_argument(
        "--html-entities", action="store_true",
        help="convert HTML entities in found URLs (&amp; -> &)",
    )
    parser.add_argument(
        "--no-queue", action="store_true",
        help="do not stage mega/mediafire/drive links in clipboard.txt (default: "
             "they are staged into the folder they were found in and dropped "
             "from the report)",
    )
    parser.add_argument(
        "--no-sort", action="store_true",
        help="write rows in scan order instead of sorting by path then URL",
    )
    parser.add_argument(
        "--keep-metadata", action="store_true",
        help="keep the scanned .json/.description files (default: send them "
             "to the recycle bin)",
    )
    parser.add_argument(
        "--no-passwords", action="store_true",
        help="do not look for password hints (default: also write "
             "passwords-<stamp>.html)",
    )
    parser.add_argument(
        "--no-open", action="store_true",
        help="do not open the report when the scan finishes",
    )
    parser.add_argument(
        "-q", "--quiet", action="store_true",
        help="do not print the summary",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    root = Path(args.root).expanduser().resolve()

    if args.folder:
        folder = Path(args.folder).expanduser()
        if not folder.exists():
            print(f"error: no such folder: {folder}", file=sys.stderr)
            return 2
        folders = [folder.resolve()]
    else:
        folders = default_destinations(root)
        if not folders:
            print("error: no default download folder exists", file=sys.stderr)
            return 2

    if args.output:
        output = Path(args.output).expanduser()
        if not output.is_absolute():
            output = (root / output).resolve()
        if output.suffix.lower() not in (".html", ".htm"):
            output = output.with_suffix(".html")
    else:
        output = root / "reports" / URL_REPORT
    passwords_output = output.parent / PASSWORD_REPORT
    now = time.strftime("%Y-%m-%d %H:%M:%S")

    if args.ext is None:
        exts: set[str] | None = set(DEFAULT_EXTENSIONS)
        sidecar_only = True
    else:
        exts = normalise_extensions(args.ext)
        sidecar_only = False
    files = list(dict.fromkeys(
        path
        for folder in folders
        for path in iter_files(
            folder, exts, not args.no_recursive, args.exclude, sidecar_only
        )
    ))

    rows: list[tuple[str, str, str]] = []
    password_rows: list[tuple[str, str, str]] = []
    scanned: list[Path] = []
    skipped_large = 0
    skipped_binary = 0

    for path in files:
        if path in (output, passwords_output):
            continue
        text = read_file(path, args.encoding, args.max_size, args.include_binary)
        if text is None:
            if args.max_size is not None and path.stat().st_size > args.max_size:
                skipped_large += 1
            elif not args.include_binary:
                skipped_binary += 1
            continue
        scanned.append(path)

        # A kemono/pawchive sidecar is read for its post body only: the
        # attachment URLs in it point at the files already on disk.
        if path.suffix.lower() == ".json":
            body = json_content(text)
            if body is not None:
                text = body

        if args.json_escapes:
            text = decode_json_escapes(text)

        full_path = str(path)
        for url in extract_urls(text):
            if args.html_entities:
                url = html.unescape(url)
            rows.append((url, full_path, now))

        if not args.no_passwords:
            for value in extract_passwords(text):
                password_rows.append((value, full_path, now))

    # Every report keeps all results to date: what it held, what the older
    # per-scan files hold, and what this scan found.
    stored_urls = merge_results(
        _stored_rows(output), _legacy_rows(output.parent, "url"), rows,
    )
    stored_passwords = merge_results(
        _stored_rows(passwords_output), _legacy_rows(output.parent, "passwords"),
        password_rows,
    )

    # File-host links are the point of the scan: they are staged in
    # clipboard.txt with the author folder they were found under (the first
    # subfolder beneath the scanned folder), and leave the report.
    clipboard_rows: list[tuple[str, str]] = []
    if not args.no_queue:
        for url, source, _ in rows:
            if not is_filehost(url):
                continue
            home = folder_of(source, folders)
            if home is None:
                continue
            author = author_of(Path(source), home)
            destination = home / author if author else home
            clipboard_rows.append((url, str(destination)))

    def url_shown(value: str) -> bool:
        return args.no_queue or not is_filehost(value)

    write_html(
        output, "URL scan", stored_urls, files=len(scanned), roots=folders,
        show=url_shown,
    )
    if not args.no_passwords:
        write_html(
            passwords_output, "Passwords", stored_passwords, files=len(scanned),
            roots=folders,
        )

    clipboard_path = Paths(root).clipboard
    staged = 0
    already = 0
    if not args.no_queue:
        staged, already = clipboard_links(clipboard_path, clipboard_rows)

    trashed = 0
    leftovers: list[str] = []
    if not args.keep_metadata:
        # Both sidecar kinds are consumed by the scan: the JSON carries the
        # URLs and the .description is the post text it came from. What matters
        # is what was extracted, and that is in the report.
        metadata = [
            path for path in scanned
            if path.suffix.lower() in (".json", ".description")
        ]
        trashed, leftovers = recycle(metadata)

    if not args.quiet:
        print(
            f"scanned {len(files)} file(s) in {len(folders)} folder(s): "
            + "; ".join(str(f) for f in folders)
        )
        print(
            f"found {len(rows)} URL row(s) in this scan; report holds "
            f"{len(stored_urls)} result(s): {output}"
        )
        if staged or clipboard_rows:
            print(
                f"staged {staged} file-host link(s) in {clipboard_path}"
                + (f" ({already} already present)" if already else "")
            )
        if not args.no_passwords:
            print(
                f"passwords: {len(password_rows)} found in this scan; report holds "
                f"{len(stored_passwords)} result(s): {passwords_output}"
            )
        if trashed:
            print(f"moved {trashed} metadata file(s) to the recycle bin")
        if leftovers:
            print(
                f"could not recycle {len(leftovers)} file(s) - left in place",
                file=sys.stderr,
            )
        if skipped_binary:
            print(f"skipped {skipped_binary} binary file(s)")
        if skipped_large:
            print(f"skipped {skipped_large} oversized file(s)")

    if not args.no_open:
        open_report(output)
        if not args.no_passwords:
            open_report(passwords_output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
