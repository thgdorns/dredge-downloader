"""Destination routing: named destinations from ``dredge.conf``.

A site chooses one with ``dest=NAME`` in ``sites.txt``; everything else goes to
the ``destination_default`` destination.

A file-hosting link names a file, not a creator, so it is written into
``<destination>/<folder>`` instead of loose in the destination root. The folder
comes from a ``folder=`` regex in ``sites.txt`` or from a path segment that reads
as a name. A MEGA folder link's root name comes from megatools' ``dl --list``
listing in the worker: it is placed at ``<queue destination>/<root name>
[<handle>]`` (inside the post folder a sidecar came from), falling back to the
queue destination when the listing fails.
"""

from __future__ import annotations

import re
import shutil
from dataclasses import replace
from pathlib import Path
from urllib.parse import unquote

from .config import Destination, Settings
from .urls import Knowledge, host

_UNSAFE = re.compile(r'[\x00-\x1f\\/:*?"<>|]')
_SKIP_SEGMENTS = {
    "folder", "folders", "dir", "file", "files", "d", "l", "f", "view",
    "download", "archive", "public", "share", "s", "u",
}


def load_domains(path: str | Path) -> tuple[str, ...]:
    """One domain per line, ``#`` comments (including inline) ignored."""
    p = Path(path)
    if not p.exists():
        return ()
    out = []
    for line in p.read_text(encoding="utf-8-sig", errors="replace").splitlines():
        text = line.split("#", 1)[0].strip().lower()
        if text:
            out.append(text.removeprefix("www."))
    return tuple(out)


def destination_for(url: str, knowledge: Knowledge, settings: Settings) -> Destination:
    """The named destination for a URL (the site rule's dest, else the default)."""
    rule = knowledge.rule(url)
    if rule and rule.dest and rule.dest in settings.destinations:
        return settings.destinations[rule.dest]

    return settings.destinations[settings.default_dest]


def filehost_folder(
    url: str,
    knowledge: Knowledge,
    filehosts: tuple[str, ...],
) -> str:
    """Subfolder for a file-host collection link, ``""`` for a single file."""
    h = host(url)
    if not h:
        return ""
    bare = h.removeprefix("www.")
    if not any(bare == d or bare.endswith("." + d) for d in filehosts):
        return ""

    rule = knowledge.rule("http://" + bare)
    if rule and rule.folder:
        m = re.search(rule.folder, url)
        if not m:
            return ""                      # a single-file link: no collection
        name = _clean(unquote(m.group(1)))
        return name

    path = re.sub(r"^[a-z]+://[^/]+", "", url, flags=re.IGNORECASE)
    path = re.sub(r"[?#].*$", "", path)
    candidates: list[str] = []
    for segment in path.split("/"):
        segment = unquote(segment).strip()
        if not segment:
            continue
        low = segment.lower()
        if low in _SKIP_SEGMENTS:
            continue
        if re.search(r"\.[A-Za-z0-9]{2,5}$", segment):
            continue
        if re.fullmatch(r"[0-9a-fA-F-]{8,}", segment):
            continue
        if re.fullmatch(r"[A-Za-z0-9]{6,}", segment):
            continue
        candidates.append(segment)
    if not candidates:
        return ""
    name = _clean(candidates[-1])
    return name if len(name) >= 2 else ""


def _clean(name: str) -> str:
    return _UNSAFE.sub("_", name).strip().rstrip(" .")


_MEGA_HOST = r"(?:www\.)?mega(?:\.co\.nz|\.nz|\.io|\.app)"
_MEGA_FOLDER_PATH = re.compile(
    rf"(?i)^https?://{_MEGA_HOST}/folder/"
    r"([a-z0-9_-]{8})#([a-z0-9_-]{22})(?:/(folder|file)/([a-z0-9_-]{8}))?/?$"
)
_MEGA_LIST_LINE = re.compile(
    r"(?i)^(?:https?://)?(?:www\.)?mega(?:\.co\.nz|\.nz|\.app)/folder/"
    r"([a-z0-9_-]{8})#([a-z0-9_-]{22})(?:/folder/([a-z0-9_-]{8}))?\s+(.+)$"
)
_MEGA_ENTRY_LINE = re.compile(
    rf"(?i)^(https?://{_MEGA_HOST}/(?:folder|file)/\S+)\s+(.+?)\s*$"
)
_MEGA_LEGACY_FOLDER = re.compile(
    r"(?i)\?_escaped_fragment_=F![a-z0-9_-]{8}![a-z0-9_-]{22}(?![a-z0-9_-])"
)
_WINDOWS_RESERVED = re.compile(
    r"(?i)^(?:con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\..*)?$"
)


def mega_link_parts(url: str) -> tuple[str, str, str, str] | None:
    """``(root handle, root key, child kind, child handle)`` for a MEGA link.

    ``child kind`` is ``""`` for the root folder link, ``"folder"`` for a
    selected subfolder and ``"file"`` for a single file inside the folder.
    Standalone ``/file/<handle>#<key>`` links and legacy ``#F!`` folder links
    return ``None`` because they carry no folder-relative child path.
    """
    text = (url or "").strip()
    match = _MEGA_FOLDER_PATH.match(text)
    if match:
        return (
            match.group(1),
            match.group(2),
            (match.group(3) or "").lower(),
            match.group(4) or "",
        )
    return None


def mega_listing_entries(text: str) -> list[tuple[str, str]]:
    """``(link, path)`` rows from ``megatools dl --list`` output."""
    rows: list[tuple[str, str]] = []
    for raw in (text or "").splitlines():
        match = _MEGA_ENTRY_LINE.match(raw.strip())
        if match:
            rows.append((match.group(1), match.group(2).strip()))
    return rows


def is_mega_folder_link(url: str) -> bool:
    """True for a public MEGA folder link with its 8-char handle and 22-char key.

    A file link nested under a folder (``/folder/...#key/file/<handle>``) is a
    single-file link, not a folder link, even though it carries the folder's
    handle and key.
    """
    parts = mega_link_parts(url or "")
    if parts is not None:
        return parts[2] != "file"
    return bool(_MEGA_LEGACY_FOLDER.search(url or "")) or bool(
        re.search(
            r"(?i)#F![a-z0-9_-]{8}![a-z0-9_-]{22}(?![a-z0-9_-])", url or ""
        )
    )


def mega_folder_name(text: str) -> tuple[str, str] | None:
    """``(root folder name, handle)`` from ``megatools dl --list`` output.

    The listing starts with the opened folder itself: ``<link> <name>/``.
    With a subfolder link megatools rebases the tree, so that first folder line
    names the selected folder and its ``/folder/<handle>`` gives the subfolder
    handle. Nested folder lines contain a path and are ignored here.
    """
    for raw in text.splitlines():
        match = _MEGA_LIST_LINE.match(raw.strip())
        if not match:
            continue
        path = match.group(4).strip()
        if not path.endswith("/"):
            continue
        title = path[:-1].strip()
        if not title or "/" in title:
            continue
        return title, match.group(3) or match.group(1)
    return None


def mega_folder_dir(name: str, handle: str) -> str:
    """The Windows-safe folder name for a MEGA folder: ``<root> [<handle>]``."""
    leaf = _clean(name)
    if not leaf or leaf in (".", ".."):
        return ""
    if _WINDOWS_RESERVED.match(leaf):
        leaf = "_" + leaf
    if len(leaf) > 180:
        leaf = leaf[:180].rstrip(" .")
    if not leaf:
        return ""
    return f"{leaf} [{handle}]"


def mega_folder_path(
    dest_root: str | Path,
    base_dest: str | Path | None,
    name: str,
    handle: str,
    subpath: str = "",
) -> Path | None:
    """``<queue destination>/<root name> [<handle>][/<subpath>]`` for MEGA.

    The new folder always goes inside the queue line's destination, so a link
    scanned from a sidecar stays in the post subfolder where its ``.json`` or
    ``.description`` came from (``Author\\PostId\\<root name> [<handle>]``).
    Without an override it lands directly under the named destination; an
    absolute override is used as the parent folder. ``subpath`` is the folder
    path below the root folder (``2022_04/nested``) and is cleaned segment by
    segment. A destination that already ends with these exact segments is kept
    as it is, so a probed clipboard line carrying the server directory is not
    nested a second time.
    """
    leaf = mega_folder_dir(name, handle)
    if not leaf:
        return None
    parts = [leaf]
    for segment in _PATH_SPLIT.split(subpath or ""):
        segment = segment.strip()
        if not segment or segment in (".", ".."):
            continue
        cleaned = _clean(segment)
        if not cleaned:
            continue
        if _WINDOWS_RESERVED.match(cleaned):
            cleaned = "_" + cleaned
        if len(cleaned) > 180:
            cleaned = cleaned[:180].rstrip(" .")
        if cleaned:
            parts.append(cleaned)
    root = Path(dest_root)
    root_parts = [part.casefold() for part in root.parts]
    wanted = [part.casefold() for part in parts]
    for size in range(len(parts), 0, -1):
        if len(root_parts) >= size and root_parts[-size:] == wanted[:size]:
            return root.joinpath(*parts[size:])
    return root.joinpath(*parts)


# A queue line's destination may name a subpath ("author\post"), not just one
# folder; every separator Windows accepts splits it.
_PATH_SPLIT = re.compile(r"[\\/]+")


def destination_override(spec: str, base: Path) -> Path | None:
    """The folder named by a queue line's tab suffix, or ``None``.

    An absolute path is used as-is. Anything else is relative to ``base``:
    ``bluethebone\\38549292`` keeps both segments, so it lands exactly where the
    absolute form would, and a single word is one folder name. Every segment
    gets the characters Windows refuses replaced, and ``..`` is refused so a
    queue line cannot climb out of the destination.
    """
    text = spec.strip().strip("\"'").strip()
    if not text:
        return None
    # A URL in the tab slot is not a destination. Copying a two-column list
    # where the second column is the URL again used to build
    # <dest>/https_/n.sfw.video/video/<id>/<slug>/ instead of the site folder,
    # scattering files into nested folders that look like the address. A URL
    # can never name a destination here, so ignore the suffix and let the rule
    # decide.
    if "://" in text:
        return None
    candidate = Path(text).expanduser()
    if candidate.is_absolute():
        return candidate
    parts = [part for part in _PATH_SPLIT.split(text) if part not in ("", ".")]
    if not parts or any(part == ".." for part in parts):
        return None
    cleaned = [name for name in (_clean(part) for part in parts) if name]
    if not cleaned:
        return None
    return base.joinpath(*cleaned)


def free_gb(path: str | Path) -> float:
    """Free GB on the drive holding ``path``; ``-1`` when it is not mounted."""
    p = Path(path)
    root = Path(p.anchor) if p.anchor else p
    try:
        return shutil.disk_usage(root).free / 1024**3
    except OSError:
        return -1.0


def drive_letters(value: str) -> tuple[str, ...]:
    out = []
    for part in value.split(","):
        part = part.strip().rstrip("\\")
        if re.fullmatch(r"[A-Za-z]:", part):
            out.append(part.upper())
    return tuple(out)


def apply_fallback(settings: Settings) -> Settings:
    """Move the destinations on a broken primary drive to a fallback drive.

    Same tree, only the drive letter changes, so the libraries stay mergeable.
    The decision is made on the default destination (the bulk of the queue);
    only destinations that share its drive are moved, so a library on another
    disk is never touched. A candidate is skipped when it is not mounted; the
    first one with enough free space wins, otherwise the roomiest.
    """
    drives = drive_letters(",".join(settings.dest_fallback))
    if not drives:
        return settings
    primary = settings.destinations[settings.default_dest]
    free_now = free_gb(primary.path)
    gone = free_now < 0
    chosen: str | None = None
    chosen_free = -1.0
    for drive in drives:
        free = free_gb(drive + "\\")
        if free <= 0:
            continue
        if free >= settings.dest_fallback_below_gb:
            chosen, chosen_free = drive, free
            break
        if free > chosen_free:
            chosen, chosen_free = drive, free
    if not chosen:
        return settings
    below = free_now < settings.dest_fallback_below_gb
    if not (gone or (below and chosen_free > free_now)):
        return settings

    primary_anchor = primary.path.anchor

    def move(p: Path) -> Path:
        parts = p.parts
        if not parts or not re.fullmatch(r"[A-Za-z]:", parts[0].rstrip("\\/")):
            return p
        if p.anchor != primary_anchor:
            return p                 # a destination on another disk stays put
        return Path(chosen + "\\").joinpath(*parts[1:])

    moved = {
        name: replace(dest, path=move(dest.path))
        for name, dest in settings.destinations.items()
    }
    if gone:
        note = f"destination drive is not mounted - writing to {chosen} instead, same tree"
    else:
        note = (
            f"destination drive has only {free_now:.0f} GB free - writing to "
            f"{chosen} instead, same tree"
        )
    return replace(
        settings,
        destinations=moved,
        dest_default=moved["default"].path if "default" in moved else settings.dest_default,
        dest_flat=moved["flat"].path if "flat" in moved else settings.dest_flat,
        fallback_note=note,
    )
