"""Automatic sidecar scan: links in downloaded metadata go to clipboard.txt.

A download writes metadata beside its files: yt-dlp's ``.description``,
gallery-dl's ``<file>.<ext>.json`` postprocessor output, and a post's
``info.json``. This module reads those sidecars for http(s) links, stages each
link in ``data/clipboard.txt`` and removes the sidecar afterwards - the links
are the only part worth keeping. This is the whole sidecar policy now: the
engines write their default JSON/description files, and the scan consumes them.

A clipboard line has three tab-separated columns::

    <link>  <folder relative to the destination root>  <referrer>

The referrer is the queue URL that produced the download. Only the first two
columns reach ``queue.txt``; the referrer stays on the Clipboard tab.

The engines have no "scan this metadata and discard it" command that also
names the post to use as the referrer, so the sidecar is written normally, read
here, and sent to the recycle bin by :func:`consume`.
"""

from __future__ import annotations

import html
import json
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

from .config import Paths, Settings
from .records import append_unique_lines
from .trash import recycle

# Only links dredge can download. Other schemes (mailto:, ftp:) stay out of
# clipboard.txt, which is a staging list for the queue.
URL_RE = re.compile(r"https?://[^\s\"'<>\\^`|]+", re.IGNORECASE)

# Punctuation that is far more likely to be sentence/markdown noise than part
# of the URL itself.
_TRAILING_JUNK = ".,;:!?'\"\u201d\u2019\u00bb)]}>*"

# Patreon (and similar rich editors) render a pasted MEGA link as
# ``<a href="short">short</a>#key`` when the key was pasted after the anchor:
# the raw HTML puts the closing tag between the URL and its fragment. The
# visible text reads as one link, so reattach the fragment to the anchor text
# before extracting and drop the anchor tag. The href copy is the same short
# URL and goes away with the tag; the fragmentless check below also drops it
# if some other shape leaves both copies behind.
_ANCHOR_FRAGMENT = re.compile(
    r"(?is)<a\b[^>]*>\s*(https?://[^<]*?)\s*</a>\s*(#[A-Za-z0-9_\-./?=&%]+)"
)

# Posts and sidecars that carry their body in these keys. A gallery-dl metadata
# sidecar's ``attachments``/``file`` URLs point at the files already on disk,
# so they are never scanned.
_BODY_KEYS = ("content", "description")

# A post's whole metadata lives here; every other JSON name is unrelated data
# (a game mod's upgrades table, for example) and must not be consumed.
_POST_NAMES = frozenset({"info.json", "post.json"})

# A sidecar's base file may be gone by the time it is scanned (a postprocessor
# can convert or delete it), but a real media extension in front of ".json"
# still identifies it. Mod data such as "Shu.upgrades.json" is not in here.
SIDECAR_EXTENSIONS = frozenset({
    ".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".avif", ".tif", ".tiff",
    ".mp4", ".webm", ".mkv", ".mov", ".avi", ".m4v", ".wmv", ".ts", ".vob",
    ".mp3", ".m4a", ".flac", ".wav", ".ogg", ".opus",
    ".zip", ".rar", ".7z", ".tar", ".gz", ".z01", ".psd", ".clip", ".pdf",
    ".txt", ".epub", ".apk",
})


def enabled(settings: Settings) -> bool:
    """Whether the automatic scan is on (``scan_links`` in dredge.conf)."""
    value = str(getattr(settings, "scan_links", "off")).strip().lower()
    return value not in ("", "off", "no", "false", "0")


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


def extract_links(text: str) -> list[str]:
    """Distinct http(s) links in ``text``, in order of first appearance."""
    text = _ANCHOR_FRAGMENT.sub(r"\1\2", text or "")
    seen: set[str] = set()
    links: list[str] = []
    for match in URL_RE.finditer(text):
        # HTML bodies carry &amp; where the URL itself has &. The regex sees the
        # entity, so decode it before the trailing-punctuation pass.
        url = _clean_url(html.unescape(match.group(0)).strip())
        if not url or url in seen:
            continue
        seen.add(url)
        links.append(url)
    # A bare URL beside its fragment form is the same link without its key
    # (MEGA needs the fragment); keep only the one that carries it.
    fragment_bases = {
        link.split("#", 1)[0] for link in links if "#" in link
    }
    if fragment_bases:
        links = [link for link in links if "#" in link or link not in fragment_bases]
    return links


def json_body(text: str) -> str | None:
    """The post text of a metadata sidecar, or ``None`` when it has none.

    A gallery-dl metadata sidecar carries the post's own text in ``content``
    and every downloaded file in ``attachments``/``file``. Only the body can
    hold links the user wants back; the attachments are the files themselves.
    """
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    for key in _BODY_KEYS:
        body = data.get(key)
        if isinstance(body, str):
            return body
    return None


def json_dump_bodies(text: str) -> list[str]:
    """Post bodies from gallery-dl's ``--dump-json`` output.

    The output is a JSON array of ``[message_type, data]`` entries, often
    preceded by warning lines from the engine. Only dicts carrying a post body
    are read; a file entry's ``attachments``/``file`` URLs are the files, not
    links the post handed out.
    """
    decoder = json.JSONDecoder()
    parsed = None
    start = (text or "").find("[")
    while start != -1:
        try:
            value, _ = decoder.raw_decode(text, start)
        except ValueError:
            start = text.find("[", start + 1)
            continue
        if isinstance(value, list):
            parsed = value
            break
        start = text.find("[", start + 1)
    if parsed is None:
        return []
    bodies: list[str] = []

    def walk(node) -> None:
        if isinstance(node, list):
            for item in node:
                walk(item)
        elif isinstance(node, dict):
            for key in _BODY_KEYS:
                body = node.get(key)
                if isinstance(body, str):
                    if body:
                        bodies.append(body)
                    return

    walk(parsed)
    return bodies


def is_sidecar(path: Path, siblings: Iterable[str] = ()) -> bool:
    """Whether ``path`` is engine metadata beside a downloaded file.

    ``siblings`` are the names in the same folder. A ``<file>.<ext>.json`` is
    a sidecar when its base file is there, whatever the extension; the media
    extension allowlist covers a base a postprocessor already removed.
    Unrelated JSON such as ``Shu.upgrades.json`` is rejected.
    """
    if path.suffix.lower() == ".description":
        return True
    if path.suffix.lower() != ".json":
        return False
    name = path.name.lower()
    if name in _POST_NAMES:
        return True
    base = path.name[:-5].lower()
    # The caller usually passes a lower-cased set, so the O(1) test hits; the
    # fallback keeps a hand-written mixed-case list working.
    if base and (base in siblings or any(
        str(sibling).lower() == base for sibling in siblings
    )):
        return True
    suffixes = path.suffixes
    return len(suffixes) > 1 and suffixes[-2].lower() in SIDECAR_EXTENSIONS


def sidecar_candidates(files: Iterable[Path]) -> list[Path]:
    """Sidecars that can belong to the downloaded ``files``.

    A sidecar is named after the file it describes, so only these names are
    considered: the file plus ``.json`` (gallery-dl's metadata postprocessor),
    the file with its extension replaced by ``.description``/``.info.json``
    (yt-dlp), and the post-level ``info.json``/``post.json`` in its folder.
    Every other JSON is unrelated data and is left alone.
    """
    found: dict[Path, None] = {}
    for path in files:
        p = Path(path)
        candidates = (
            p.with_name(p.name + ".json"),
            p.with_suffix(".description"),
            p.with_suffix(".info.json"),
            p.parent / "info.json",
            p.parent / "post.json",
        )
        for candidate in candidates:
            # A downloaded file whose own name ends in .description/.json is
            # the download, not metadata about it.
            if candidate != p:
                found.setdefault(candidate, None)
    return list(found)


def _relative_folder(path: Path, root: Path) -> str:
    """The sidecar's folder relative to the destination root, ``""`` at the top."""
    try:
        relative = path.parent.relative_to(root)
    except ValueError:
        return ""
    text = str(relative)
    return "" if text in ("", ".") else text


def _clipboard_line(url: str, folder: str, referrer: str) -> str:
    # The empty middle field is meaningful: it keeps the referrer in column 3.
    if referrer:
        return f"{url}\t{folder}\t{referrer}"
    return f"{url}\t{folder}" if folder else url


@dataclass(frozen=True)
class ScanResult:
    """What one scan did: links added, sidecars read, removed and kept."""

    links: int = 0
    scanned: int = 0
    removed: int = 0
    kept: int = 0
    failed: int = 0


def consume(
    paths: Paths,
    sidecars: Iterable[tuple[Path, bool]],
    *,
    dest_root: Path,
    referrer: str,
    exclude: Iterable[str] = (),
    remove: Callable[[list[Path]], tuple[int, list[str]]] | None = None,
) -> ScanResult:
    """Scan ``sidecars``, stage their links, and recycle those not marked keep.

    ``sidecars`` is ``(path, keep)``. A kept sidecar is read but not removed.
    ``exclude`` names URLs that are the post rather than links inside
    it: the queue URL is always excluded, and a mirror URL the download was
    rewritten to is passed by the caller so the post cannot stage itself.
    ``remove`` is injectable for tests; by default it is the recycle bin.
    """
    ignored = {url for url in (*exclude, referrer) if url}
    wanted: dict[Path, bool] = {}
    for path, keep in sidecars:
        candidate = Path(path)
        wanted[candidate] = wanted.get(candidate, False) or keep

    lines: list[str] = []
    to_remove: list[Path] = []
    scanned = kept = failed = 0
    for path in sorted(wanted, key=lambda p: str(p).lower()):
        try:
            text = path.read_text(encoding="utf-8-sig", errors="replace")
        except OSError:
            failed += 1
            continue
        body = json_body(text) if path.suffix.lower() == ".json" else text
        folder = _relative_folder(path, dest_root)
        for url in extract_links(body or ""):
            # A .description starts with the URL that produced it; that is the
            # referrer, not a link the post handed out.
            if url in ignored:
                continue
            lines.append(_clipboard_line(url, folder, referrer))
        scanned += 1
        if wanted[path]:
            kept += 1
        else:
            to_remove.append(path)

    unique = list(dict.fromkeys(lines))
    added = append_unique_lines(paths.clipboard, unique) if unique else 0

    removed = 0
    if to_remove:
        recycle_fn = remove or recycle
        removed, leftovers = recycle_fn(to_remove)
        failed += len(leftovers)
    return ScanResult(links=added, scanned=scanned, removed=removed, kept=kept,
                      failed=failed)


def consume_bodies(
    paths: Paths,
    bodies: Iterable[str],
    *,
    folder: str = "",
    referrer: str = "",
    exclude: Iterable[str] = (),
) -> ScanResult:
    """Stage links from post bodies the engine printed instead of writing.

    A post with no files leaves no sidecar to read, so gallery-dl's JSON
    metadata dump is scanned directly. Nothing is written to disk and there is
    no sidecar to recycle.
    """
    ignored = {url for url in (*exclude, referrer) if url}
    lines: list[str] = []
    scanned = 0
    for body in bodies:
        scanned += 1
        for url in extract_links(body or ""):
            if url in ignored:
                continue
            lines.append(_clipboard_line(url, folder, referrer))
    unique = list(dict.fromkeys(lines))
    added = append_unique_lines(paths.clipboard, unique) if unique else 0
    return ScanResult(links=added, scanned=scanned)
