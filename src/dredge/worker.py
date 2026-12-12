"""One URL, the whole tier chain, one verdict.

The worker is deliberately engine-agnostic: gallery-dl first, then yt-dlp with
its dedicated extractors, then yt-dlp again with its own downloader, then the
all-extractor pass. The next tier only runs when the previous one exited non-zero
or produced nothing. A host never picks an engine; the only skip is
``engine=gdl`` in ``sites.txt`` and "gallery-dl knows this creator page".

Verdicts: ``OK|<engine>``, ``OK|expanded`` (a flat listing staged its item URLs
for the next pass), ``EMPTY|<engine>`` (the post has no files and no text could
be kept either, so there is nothing to record), ``FAILED``, ``OFFLINE`` (a dead
post, including one whose files the archive kept only as previews).
"""

from __future__ import annotations

import html as html_lib
import http.cookiejar
import json
import os
import re
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .archive import append_row, format_row
from .config import AV_EXT, MEDIA_EXT, OFFLINE_RE, RATE_RE, Paths, Settings
from .destinations import destination_for, filehost_folder
from .engines import Engines, dir_signature, probe_down, produced, run
from .mega import folder_name as mega_folder_name
from .sites import SiteRule
from .urls import Knowledge, Playlist, quota_host, resolve_short_url

_PATH_CHARS = r'[^\r\n"<>|]+'
# The engines that fetch one file (or one folder) from a file host. What they
# write is the download whatever it is called: Drive keeps names as uploaded,
# and plenty of uploads carry no extension at all.
FILEHOST_ENGINES = ("megadl", "mdrs", "gdown")
_SKIP_LINE = re.compile(r"(?m)^#\s+(.+?)\s*$")
# yt-dlp prints this when the file is still on disk and it refuses to fetch it
# again. With no download archive that is the normal way a repeat is skipped, and
# it is a success: the bytes are there.
_ALREADY_LINE = re.compile(r"(?m)^\[download\]\s+.+ has already been downloaded")
# A dedicated extractor that matches the URL but finds no formats blocks the
# generic one: yt-dlp dispatches by URL, so "[Rule34Video] ... No video formats
# found" is the whole answer even though the page is readable. The name is the
# extractor to exclude on a second run.
_NO_FORMATS = re.compile(r"\[([A-Za-z0-9_]+)\][^\r\n]*No video formats found")
# The kemono family stores a post's files even when only the thumbnail was
# archived; gallery-dl refuses to save that thumbnail as the real file and says
# so. When the archive does not also warn that the import is incomplete, it
# considers the post finished - the full files are gone, so the post is as dead
# as a file URL that answers 404.
_PREVIEW_LINE = re.compile(r"\('preview only'\)")
# yt-dlp's own wording when the account may not watch a video ("Private video.
# Login if you have permissions to watch."). Retrying cannot change it.
_PRIVATE_LINE = re.compile(r"(?i)\bprivate video\b")
# iwara says a video is gone in several ways: logged in, its API answers
# "Iwara says: errors.notFound"; logged out, yt-dlp falls back to its generic
# "Video may need login to view" hint; and a video stuck in "processing" (a site
# bug) leaves yt-dlp with "No video formats found". None is a login gate.
_IWARA_OFFLINE_LINE = re.compile(
    r"(?i)\[iwara\].*(?:errors\.notfound|video may need login to view|"
    r"no video formats found|video is processing)"
)
# The kemono family's warning for a post it knows but has not imported yet:
# the status is 'pending' (nothing imported) or 'scraped' (only previews
# scraped, the full files missing - e.g. they exceed the archive size limit).
# The files may still arrive, so the post is parked, never called dead.
_PENDING_LINE = re.compile(r"(?i)incomplete/missing file import")
# Dredge's own note in the engine output when the stall watchdog killed it or a
# hard timeout fired: the host stopped answering, which is throttling by another
# name. The link waits with the host instead of being marked failed.
_STALL_LINE = re.compile(r"\[dredge\] engine (?:stopped: no output|timed out)")
# gallery-dl names the URL that got a status: '429 Too Many Requests' for 'URL'.
# The kemono family answers a missing file with 429 and then 404 for that same
# URL (upstream #9904), so a 429 that is followed by its 404 is a dead file, not
# a rate limit.
_TOO_MANY_URL = re.compile(r"429 Too Many Requests'? for '([^']+)'")
_NOT_FOUND_URL = re.compile(r"404 Not Found'? for '([^']+)'")

# Conditions an engine retries forever instead of failing. megatools sleeps for
# minutes per chunk on a MEGA "509 over quota", so the lane would stay busy
# until the quota resets; kill it and let the URL go to fail.txt instead.
# EBLOCKED is not in here: measured 2026-12-08, it is returned for one link while
# another from the same IP downloads, so it names the file (or its uploader), not
# the IP.
_QUOTA_STOP = (
    r"(?i)(?:server returned 509|over ?quota|transfer quota|quota exceeded)"
)

# e-hentai/exhentai answer "you do not have enough GP" when the account cannot
# pay for the original images. gallery-dl says so as "Not enough GP" (gp =
# "stop") and, without that setting, quietly continues with the resized copies
# ("Falling back to non-original downloads"). The GP balance belongs to the
# account, so one answer condemns every gallery link, on either domain.
_GP_STOP = re.compile(r"(?i)not enough GP|falling back to non-original")

# A Drive folder's own name, for the output folder instead of its id. The
# public folder page carries the name in its <title> ("加长HMV - Google Drive");
# one request per folder is cheap next to the download. A failed lookup returns
# "" so the caller falls back to the id, which is where gdown would put it.
_DRIVE_TITLE = re.compile(r"<title>(.*?)</title>", re.DOTALL | re.IGNORECASE)
_BAD_FOLDER_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def drive_folder_name(folder_id: str, timeout: float = 15.0) -> str:
    url = f"https://drive.google.com/drive/folders/{folder_id}"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            page = response.read().decode("utf-8", "replace")
    except Exception:  # noqa: BLE001 - a name is optional, never fatal
        return ""
    match = _DRIVE_TITLE.search(page)
    if not match:
        return ""
    name = html_lib.unescape(match.group(1)).strip()
    name = re.sub(r"\s*-\s*Google Drive$", "", name, flags=re.IGNORECASE)
    name = _BAD_FOLDER_CHARS.sub("_", name).strip().rstrip(".")
    return name[:120]


def drive_file_gone(url: str, timeout: float = 15.0) -> bool:
    """True when Drive's download endpoint answers 404 for this file.

    gdown reports "Cannot retrieve the public link ... or have had many
    accesses" for both a deleted file and a temporarily throttled one, so the
    status is asked directly: a live file answers 206 to a one-byte range (and
    the connection is dropped unread), a deleted one answers 404.
    """
    match = re.search(r"/file/d/([A-Za-z0-9_-]+)", url)
    if not match:
        return False
    probe = f"https://drive.google.com/uc?id={match.group(1)}&export=download"
    request = urllib.request.Request(probe, headers={
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
        "Range": "bytes=0-0",
    })
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status == 404
    except urllib.error.HTTPError as exc:
        return exc.code == 404
    except Exception:  # noqa: BLE001 - a probe must never break the download
        return False


# e-hentai answers a burst with a plain-text notice instead of the gallery, and
# gallery-dl can only report "Failed to extract gallery token" - the notice
# itself never reaches its output. The ban is per IP and expires by itself, so
# the pass parks the host exactly like an exhausted quota.
_BAN_NOTICE = re.compile(
    r"(?i)temporarily banned|excessive request rate|excessive pageloads"
)


def site_banned(url: str, timeout: float = 15.0) -> bool:
    """True when the host answers this URL with its rate-limit notice."""
    # exhentai.org refuses an anonymous request outright (302 loop, no cookies),
    # but the ban is per IP and e-hentai.org serves the same notice to anyone, so
    # either domain is probed through e-hentai.org's front page.
    probe = "https://e-hentai.org/" if quota_host(url) == "exhentai.org" else url
    request = urllib.request.Request(probe, headers={
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
    })
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            page = response.read(4096).decode("utf-8", "replace")
    except Exception:  # noqa: BLE001 - a probe must never break the download
        return False
    return bool(_BAN_NOTICE.search(page))


def _stall_seconds(rule: SiteRule | None, default: float) -> float:
    """The host's own ``stall=`` when it has one, else the configured setting.

    A site that holds a request open for a minute (pawchive did: 42 s for one
    API call) must not be killed by the global watchdog, which exists for hangs.
    """
    raw = rule.extra.get("stall", "") if rule else ""
    try:
        value = float(raw)
    except ValueError:
        return default
    return value if value > 0 else default


def page_from_fragment(url: str) -> str | None:
    """The page or page list the URL fragment selects.

    ``…#ppixiv?page=5`` is what the ppixiv userscript records for pixiv: the
    fifth picture. The fragment is the only part of a URL that nothing else
    uses, so the same slot carries e-hentai's page too — ``#?page=12,34-36``
    selects those gallery pages, which are the ``-12`` suffix of the image page
    URL. The value goes to gallery-dl's 1-based ``--range`` as-is: it accepts a
    list, so one line per gallery can fetch just the queued pages instead of
    parsing the gallery once per page.
    """
    fragment = url.partition("#")[2]
    if not fragment:
        # An e-hentai image page carries its page in the path (.../s/<hash>/<gid>-106)
        # and the extractor expands it from there to the end of the gallery, with the
        # linked page as item 1 - so --range 1 is exactly that picture. Without this
        # the whole tail came down (106-390 on one link).
        if quota_host(url) == "exhentai.org" and re.search(
            r"/s/[0-9a-f]{6,}/\d+-\d+", url, re.IGNORECASE
        ):
            return "1"
        return None
    match = re.search(r"[?&]page=([0-9][0-9,-]*)", fragment)
    return match.group(1) if match else None


# e-hentai charges GP for an original image unless the account is a donator, the
# gallery is newer than 3 months, or it is newer than 12 months and the request
# falls outside "peak hours" (EHWiki, Downloading). Peak is 14:00-20:00 UTC
# Monday to Saturday and 05:00-20:00 UTC on Sunday, so a gallery in the three to
# twelve month window is free a few hours later: waiting beats paying.
_GP_YOUNG_DAYS = 90
_GP_OLD_DAYS = 365
_GALLERY_KEY = re.compile(r"/(?:g|mpv)/(\d+)/([0-9a-f]{10})", re.IGNORECASE)
_POSTED = re.compile(r'Posted:</td><td class="gdt2">([^<]+)<')


def gallery_key(url: str) -> tuple[str, str] | None:
    """The gallery id and token of a ``/g/`` link, if the URL is one."""
    match = _GALLERY_KEY.search(url.partition("#")[0])
    return (match.group(1), match.group(2)) if match else None


def peak_ends(now: datetime) -> datetime | None:
    """When the GP peak window holding ``now`` ends; ``None`` outside one."""
    starts, ends = (5, 20) if now.weekday() == 6 else (14, 20)
    if starts <= now.hour < ends:
        return now.replace(hour=ends, minute=0, second=0, microsecond=0)
    return None


def gp_peak_until(posted: datetime | None, now: datetime) -> datetime | None:
    """When a gallery's original stops costing GP, or ``None`` to run now.

    Only the three to twelve month window gains anything from waiting: younger
    galleries are free at any hour, and older ones cost GP whatever the clock
    says, so the link may as well run and pay.
    """
    if posted is None:
        return None
    end = peak_ends(now)
    if end is None:
        return None
    age = now - posted
    if not (timedelta(days=_GP_YOUNG_DAYS) < age <= timedelta(days=_GP_OLD_DAYS)):
        return None
    return end


def gallery_posted(url: str, cookies: Path | None, timeout: float = 15.0) -> datetime | None:
    """The gallery page's ``Posted:`` time, read from the host the link names.

    One page, no images and no GP: the same request a browser makes when the
    gallery is opened. exhentai-only galleries need the login cookies, so the
    jar is handed to the opener; a failure only means "assume it is free now".
    """
    key = gallery_key(url)
    if key is None:
        return None
    gid, token = key
    jar = http.cookiejar.MozillaCookieJar(str(cookies) if cookies else None)
    if cookies:
        try:
            jar.load(ignore_discard=True, ignore_expires=True)
        except (OSError, http.cookiejar.LoadError):
            pass
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    request = urllib.request.Request(
        f"https://{urllib.parse.urlsplit(url).hostname}/g/{gid}/{token}/",
        headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"},
    )
    try:
        with opener.open(request, timeout=timeout) as response:
            page = response.read().decode("utf-8", "replace")
    except Exception:  # noqa: BLE001 - a probe must never break the download
        return None
    match = _POSTED.search(page)
    if not match:
        return None
    try:
        return datetime.strptime(match.group(1).strip(), "%Y-%m-%d %H:%M").replace(
            tzinfo=UTC
        )
    except ValueError:
        return None


# A gallery listing page shows this many thumbnails, each linking to its image page.
_LISTING_SIZE = 20
_MAX_LISTED_PAGES = 300


def expand_pages(selection: str) -> list[int] | None:
    """``3,459,461-463`` as the page numbers it names, or ``None`` if it is too big."""
    pages: list[int] = []
    for item in selection.split(","):
        if not item:
            continue
        match = re.fullmatch(r"(\d+)(?:-(\d+))?", item)
        if not match:
            return None
        low = int(match.group(1))
        high = int(match.group(2) or low)
        if high < low or len(pages) + (high - low + 1) > _MAX_LISTED_PAGES:
            return None
        pages.extend(range(low, high + 1))
    pages = list(dict.fromkeys(pages))
    return pages or None


def listing_page_links(
    url: str, cookies: Path | None, pages: list[int], timeout: float = 20.0,
) -> list[str] | None:
    """The image-page link of each gallery page, read from the listing pages.

    Listing page ``p`` shows pages ``20p+1`` to ``20p+20`` with a link to each one's
    ``/s/<hash>/<gid>-<page>``. That is one request per 20 pages, where the
    extractor's own api.php walk costs about two requests per page from the start
    of the gallery. ``None`` when the listing cannot be read or lacks a wanted page,
    so the caller falls back to gallery-dl's own range.
    """
    key = gallery_key(url)
    if key is None:
        return None
    gid, token = key
    host = urllib.parse.urlsplit(url).hostname
    jar = http.cookiejar.MozillaCookieJar(str(cookies) if cookies else None)
    if cookies:
        try:
            jar.load(ignore_discard=True, ignore_expires=True)
        except (OSError, http.cookiejar.LoadError):
            pass
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    links: dict[int, str] = {}
    for index in sorted({(page - 1) // _LISTING_SIZE for page in pages}):
        request = urllib.request.Request(
            f"https://{host}/g/{gid}/{token}/?p={index}",
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"},
        )
        try:
            with opener.open(request, timeout=timeout) as response:
                listing = response.read().decode("utf-8", "replace")
        except Exception:  # noqa: BLE001 - a listing that fails falls back to the range
            return None
        for image_hash, number in re.findall(
            rf"https?://[^/\"'\s]+/s/([0-9a-f]+)/{gid}-(\d+)", listing,
        ):
            links[int(number)] = f"https://{host}/s/{image_hash}/{gid}-{number}"
    if any(page not in links for page in pages):
        return None
    return [links[page] for page in pages]


def _off(value: str) -> bool:
    """Whether a ``dredge.conf`` switch is off (the same spellings as elsewhere)."""
    return value.strip().lower() in ("off", "no", "false", "0", "")


def _high_quality(value: str) -> bool:
    """Whether ``exhentai_quality`` asks for originals rather than resizes."""
    return value.strip().lower() in (
        "high", "original", "orig", "full", "on", "yes", "true", "1",
    )


def _no_formats_extractor(text: str) -> str:
    """The dedicated extractor that answered "No video formats found".

    Excluding it on a second run lets the generic extractor read the same page
    (rule34video's extractor matches the URL and finds nothing, while the page
    carries 1080p). The engine also prints "[generic]" and "[html5]" tags for a
    tier rather than an extractor, so those names are not candidates.
    """
    names = _NO_FORMATS.findall(text or "")
    for name in reversed(names):
        if name.lower() not in ("generic", "html5", "debug", "info", "warning"):
            return name
    return ""


def _read_dates(path: Path) -> dict[str, str]:
    """The gallery-id-to-posting-time cache; a broken file is simply empty."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(key): str(value) for key, value in data.items()}


def _write_dates(path: Path, dates: dict[str, str]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(dates, ensure_ascii=False, sort_keys=True), encoding="utf-8"
        )
    except OSError:
        pass


@dataclass(frozen=True)
class FileRecord:
    name: str
    path: Path
    size: int


@dataclass
class GalleryResult:
    engine: str | None = None
    page_ids: list[str] = field(default_factory=list)
    pages_manifest: Path | None = None
    handled: bool = False
    auth: str = ""
    # Every file was preview-only and the archive did not flag the import as
    # incomplete: the full files are gone, so the post is dead (OFFLINE).
    preview: bool = False
    pending: bool = False
    # Nothing was downloaded and nothing is on disk: the post has no files at
    # all (an announcement, a text-only update). Its text is the whole download.
    text_only: bool = False
    # The .description written for a text-only post; when set, the post is
    # recorded in downloads.tsv like any other finished link.
    text_file: Path | None = None
    # The engine skipped everything it was asked for, so nothing was written and
    # nothing is recorded. Not a failure, and not a download either.
    noop: bool = False
    # The site answered "429 Too Many Requests" (pawchive does this to a burst):
    # the link is fine, the IP is not welcome right now, so it waits.
    rate_limited: bool = False
    # Some attachments were saved and some failed: the saved ones are recorded,
    # the post is kept in fail.txt so a retry fetches only what is missing.
    partial: bool = False


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _post_id(url: str) -> str:
    """The last path segment of a post URL - what the folder is named after."""
    path = url.split("?", 1)[0].split("#", 1)[0].rstrip("/")
    return path.rsplit("/", 1)[-1]


def _safe_name(name: str) -> str:
    """A filename fragment that every filesystem accepts."""
    cleaned = re.sub(r'[\\/:*?"<>|\r\n\t]+', " ", name)
    return re.sub(r"\s+", " ", cleaned).strip()[:120].strip()


def _description_text(data: dict, url: str) -> str:
    """A plain-text ``.description`` from gallery-dl's post metadata."""
    title = str(data.get("title") or "").strip()
    content = str(data.get("content") or "")
    content = re.sub(r"(?i)<br\s*/?>", "\n", content)
    content = re.sub(r"(?i)</p\s*>", "\n\n", content)
    content = re.sub(r"<[^>]+>", "", content)
    content = html_lib.unescape(content)
    content = re.sub(r"[ \t]+\n", "\n", content)
    content = re.sub(r"\n{3,}", "\n\n", content).strip()
    head = "\n".join(
        part for part in (title, url, str(data.get("published") or "")) if part
    )
    return f"{head}\n\n{content}\n" if content else f"{head}\n"


def _clock() -> str:
    return time.strftime("%H:%M:%S")


def file_records(
    text: str,
    dest: str | Path,
    manifest: str | Path | None = None,
    *,
    include_skipped: bool = False,
    extensions: str | None = None,
) -> list[FileRecord]:
    """Media files an engine wrote, with their on-disk sizes.

    The manifest wins over parsed text: both frozen exes encode stdout in the
    ANSI codepage and drop characters it cannot represent, so the printed path
    stops matching the file on disk. ``--print-to-file`` writes the real path in
    UTF-8. Without a manifest the text is parsed and every path is checked on
    disk, which also drops merged-away intermediates.

    ``extensions`` restricts what counts as a download (``a|b|c`` without the
    dot). A manifest from the generic tier happily lists ``adv_vert.js`` or a
    ``.css`` file; those are page assets, not media. ``""`` accepts any name:
    a file host hands over a file, and Drive keeps whatever name it was given,
    which is often none at all.
    """
    allowed = MEDIA_EXT if extensions is None else extensions
    ext_re = re.compile(rf"(?i)\.(?:{allowed})$") if allowed else None
    dest_text = str(dest)
    paths: list[str] = []
    have_manifest = False
    if manifest:
        mp = Path(manifest)
        try:
            have_manifest = mp.is_file() and mp.stat().st_size > 0
        except OSError:
            have_manifest = False
    if have_manifest:
        for line in Path(manifest).read_text(encoding="utf-8", errors="replace").splitlines():
            path = line.strip()
            if (
                path and path.lower().startswith(dest_text.lower())
                and (ext_re is None or ext_re.search(path))
            ):
                paths.append(path)
    else:
        body = text
        if not include_skipped:
            body = "\n".join(
                line for line in text.splitlines() if not line.lstrip().startswith("#")
            )
        suffix = rf"\.(?:{allowed})" if allowed else ""
        pattern = re.compile(
            r"(?i)(" + re.escape(dest_text) + _PATH_CHARS + suffix
            + r")(?=$|[\r\n\"<>|]|\s)"
        )
        paths = [m.group(1) for m in pattern.finditer(body)]

    records: list[FileRecord] = []
    seen: set[str] = set()
    for path in paths:
        if path in seen:
            continue
        seen.add(path)
        p = Path(path)
        if not have_manifest and not p.is_file():
            # Parsed text also carries lines the engine printed before a fetch
            # (a start line, a merged-away intermediate), so there only a file
            # that is on disk counts. A manifest line is the engine's own
            # report of a finished file: it is kept even when the file is not
            # there under that name any more (pixiv ugoira: the zip it fetched
            # is converted to a .webm and deleted).
            continue
        try:
            size = p.stat().st_size
        except OSError:
            size = 0
        records.append(FileRecord(name=p.name, path=p, size=size))
    return records


def unique_path(path: str | Path) -> Path:
    """``name (1).ext`` for the first free name next to ``path``."""
    p = Path(path)
    if not p.exists():
        return p
    for i in range(1, 1000):
        candidate = p.with_name(f"{p.stem} ({i}){p.suffix}")
        if not candidate.exists():
            return candidate
    return p


class Worker:
    """Runs the tier chain for exactly one URL."""

    def __init__(
        self,
        paths: Paths,
        settings: Settings,
        engines: Engines,
        knowledge: Knowledge,
        *,
        filehosts: tuple[str, ...] = (),
        shorteners: tuple[str, ...] = (),
        strict_generic: bool | None = None,
        seen: set[str] | None = None,
        skip_always: set[str] | None = None,
    ) -> None:
        self.paths = paths
        self.settings = settings
        self.engines = engines
        self.knowledge = knowledge
        self.filehosts = filehosts
        self.shorteners = shorteners
        # The pass's record sets, so a creator-page listing can skip posts that
        # are already downloaded without staging thousands of dead links.
        self.seen = seen or set()
        self.skip_always = skip_always or set()
        self.strict = (
            settings.strict_generic if strict_generic is None else strict_generic
        )
        self._buffer: list[str] = []
        self._log_path: Path | None = None
        self._lock = threading.Lock()
        self._url = ""
        # The rule of the URL this worker is running: ``_engine_run`` reads its
        # ``stall=`` so a slow host is not killed by the global watchdog.
        self._site_rule: SiteRule | None = None
        # Set when an engine was killed for silence (or hit a hard timeout).
        self._stalled = False
        # The site may answer the queued shape with a redirect to its canonical
        # one (pawchive: /patreon/post/<id> -> /patreon/user/<uid>/post/<id>),
        # and gallery-dl matches the URL it was given, not the redirect. Follow
        # it once and run the chain again on the target.
        self._redirected = False
        self._temps: list[Path] = []
        # The /s/ link of each page a listing gave gallery-dl, and the file that
        # records which page each saved file came from (gallery-dl's own num).
        self._page_urls: dict[int, str] = {}
        self._page_manifest: Path | None = None
        self._drive_names: dict[str, str] = {}
        self._quota_host = ""
        self._gone = False
        self._invalid = False
        self._extractor = ""
        self._dates: dict[str, str] | None = None

    # -- logging ---------------------------------------------------------
    def _engine_run(self, args, **kwargs):
        """``run()`` for an engine child, with the stall watchdog applied.

        Every engine call goes through here: an engine that prints nothing for
        ``stall_seconds`` is killed, so a silent hang (megatools waiting on a
        blocked IP, a dead socket) cannot hold a lane forever. A host with
        ``stall=`` in sites.txt gets its own, longer limit.
        """
        kwargs.setdefault("cwd", self.paths.root)
        kwargs.setdefault(
            "stall", _stall_seconds(self._site_rule, self.settings.stall_seconds)
        )
        rc, out = run(args, **kwargs)
        if _STALL_LINE.search(out):
            # Remember it for the verdict: whichever tier ends the link, a host
            # that stopped answering must not be retried at once.
            self._stalled = True
        return rc, out

    def _lane(self, message: str) -> None:
        line = f"[{_clock()}] {message}"
        with self._lock:
            self._buffer.append(line)
            if self._log_path:
                try:
                    with self._log_path.open("a", encoding="utf-8", newline="") as fh:
                        fh.write(line + "\r\n")
                except OSError:
                    pass

    def _sink(self, line: str) -> None:
        with self._lock:
            self._buffer.append(line)
            if self._log_path:
                try:
                    with self._log_path.open("a", encoding="utf-8", newline="") as fh:
                        fh.write(line + "\r\n")
                except OSError:
                    pass

    @property
    def text(self) -> str:
        return "\n".join(self._buffer)

    # -- entry point -----------------------------------------------------
    def download(
        self,
        url: str,
        *,
        dest: str | Path | None = None,
        flat: bool = False,
        dest_tpl: str = "",
        ignore_records: bool = False,
        retry_partial: bool = False,
        refresh: bool = False,
        lane_log: str | Path | None = None,
        result: str | Path | None = None,
        archive: str | Path | None = None,
        slot: int = 0,
        queue_spec: str = "",
    ) -> str:
        self._buffer = []
        self._url = url
        self.paths.ensure()
        self._log_path = Path(lane_log) if lane_log else self.paths.lane_log(slot)
        try:
            self._log_path.write_text("", encoding="utf-8")
        except OSError:
            self._log_path = None

        resolved = resolve_short_url(url, self.shorteners)
        if resolved != url:
            self._lane(f"[redirect] {url} -> {resolved}")
        self._quota_host = ""      # set when the engine says the IP is out of quota
        self._gone = False         # set when a probe proves the file is deleted
        self._invalid = False      # set when the link itself cannot be parsed

        if dest is None:
            target = destination_for(resolved, self.knowledge, self.settings)
            dest_root = target.path
            flat = target.layout == "flat"
            dest_tpl = target.tpl
        else:
            dest_root = Path(dest)
        folder = filehost_folder(
            resolved, self.knowledge, self.filehosts,
            mega_name=mega_folder_name(resolved),
        )
        final_dest = dest_root / folder if folder else dest_root
        if folder:
            self._lane(f"[filehost] writing into {folder}\\")

        dl = self.knowledge.dl_url(resolved)
        if dl != resolved:
            from .urls import host as url_host

            if url_host(dl) != url_host(resolved):
                self._lane(f"[mirror] {url_host(resolved)} -> {url_host(dl)}")
            else:
                self._lane(f"[url] tracking stripped: {dl}")

        wait = self._gp_peak_wait(dl)
        if wait:
            # Three to twelve months old, and the clock is inside a peak window:
            # the original costs GP now and nothing a few hours later. Keep the
            # link queued for the free window instead of paying for it.
            self._lane(
                "[gallery-dl] this gallery's original costs GP until peak hours "
                f"end ({time.strftime('%H:%M', time.localtime(wait))}) - the "
                "link stays queued"
            )
            return self._finish(f"DEFER|{int(wait)}", result)
        final_dest.mkdir(parents=True, exist_ok=True)
        # Published so the pass can link the lane line at the folder this URL
        # writes into: the same folder the worker just resolved, file-host
        # collection folder included.
        try:
            self.paths.lane_dest(slot).write_text(str(final_dest), encoding="utf-8")
        except OSError:
            pass

        dry = self.settings.dry_run
        sim = ["--simulate"] if dry else []
        ignore = bool(ignore_records) or self.settings.ignore_records
        ignore_args = ["--no-download-archive"] if ignore else []
        refresh_args = ["--force-overwrites"] if refresh else []

        rule = self.knowledge.rule(resolved)
        dl_rule = self.knowledge.rule(dl) or rule
        self._site_rule = dl_rule
        site_yt = list((dl_rule or rule).yt) if (dl_rule or rule) else []

        if not dry and probe_down(dl_rule, self.paths):
            self._lane(
                f"[skip] {dl_rule.key or dl_rule.host}: no content server answering "
                f"({', '.join(dl_rule.probe)}) - retry later"
            )
            return self._finish("FAILED", result)

        # A creator page yt-dlp can list flat is expanded, not crawled: the
        # listing returns item URLs in seconds and the next pass drops the ones
        # already in downloads.tsv.
        if dl_rule and dl_rule.list and not dry and self.engines.yt:
            path = _url_path(dl)
            if path and re.search(dl_rule.list, path):
                verdict = self._expand_flat(dl, queue_spec)
                if verdict:
                    return self._finish(verdict, result)

        if dl_rule and dl_rule.playlist == "user" and not dry:
            # A kemono-family creator page: list its posts through the API and
            # queue the new ones, instead of crawling the page with gallery-dl
            # (archive=null + skip=enumerate turns a re-crawl into .1/.2 copies).
            verdict = self._expand_kemono(dl, queue_spec)
            if verdict:
                return self._finish(verdict, result)

        playlist = self.knowledge.playlist(resolved)
        page_ids: list[str] = []
        gdl_handled = False
        gdl_partial = False
        engine: str | None = None
        sig0 = dir_signature(final_dest)
        files_manifest = (
            Path(str(self._log_path).rsplit(".log", 1)[0] + ".files")
            if self._log_path
            else self.paths.lane_files(slot)
        )
        try:
            files_manifest.unlink()
        except OSError:
            pass
        extractor_file = self.paths.lane_extractor(slot)
        extractor_args = ["--print-to-file", "after_move:extractor", str(extractor_file)]
        try:
            extractor_file.unlink()
        except OSError:
            pass
        # The path the engine is about to write, published for the lane link.
        target_file = self.paths.lane_target(slot)
        try:
            target_file.unlink()
        except OSError:
            pass
        blocked = False

        # engine= in sites.txt names one engine for the host and nothing else:
        # a failed download is retried on a later run instead of being handed to
        # a chain of engines that can only repeat the same answer (an iwara CDN
        # timeout became yt-dlp -> yt-dlp-native -> yt-dlp-generic -> gallery-dl
        # for every file). Only hosts with no pin cascade.
        pinned = (dl_rule.engine if dl_rule else "") or ""
        pin_yt = pinned in ("yt-dlp", "ytdlp")
        pin_gdl = pinned in ("gdl", "gallery-dl")
        pin_filehost = bool(pinned) and not pin_yt and not pin_gdl

        # --- tier 1: gallery-dl -----------------------------------------
        if self.engines.gdl and (not pinned or pin_gdl):
            gallery = self._gallery_tier(
                resolved, dl, final_dest, flat, folder, dl_rule, playlist,
                files_manifest, sim, ignore, archive, sig0, dry, target_file,
                retry_partial=retry_partial,
            )
            engine = gallery.engine
            gdl_partial = gallery.partial
            page_ids = gallery.page_ids
            gdl_handled = gallery.handled
            if gallery.rate_limited:
                self._lane(
                    "[gallery-dl] the site answered 429 Too Many Requests - this "
                    "link and the rest of the host wait 15 minutes"
                )
                # Everything written before the first 429 is on disk. Without its
                # rows the next pass sees nothing recorded and walks the whole
                # creator again, which is how each file became a .N copy.
                if not dry and archive:
                    self._write_rows(
                        archive, url, engine, final_dest, files_manifest, dl_rule,
                        playlist, page_ids,
                    )
                return self._finish(
                    f"DEFER|{int(time.time()) + 900}|{quota_host(dl)}", result
                )
            if gallery.auth:
                return self._finish(f"AUTH|{gallery.auth}", result)
            if gallery.preview:
                # All files were preview-only and the archive called the post
                # complete: its full files are gone for good, so this is a dead
                # post, the same outcome as a kemono post whose file URLs 404.
                return self._finish("OFFLINE", result)
            if gallery.pending:
                return self._finish("PENDING|gallery-dl", result)
            if gallery.text_only:
                # A description made the text-only post a real artifact: record
                # it in downloads.tsv like any finished link. Without one the
                # post has nothing to keep, so it stays parked as EMPTY.
                return self._finish(
                    "OK|gallery-dl" if gallery.text_file else "EMPTY|gallery-dl",
                    result,
                )
            if gallery.noop:
                return self._finish("OK|gallery-dl", result)
            if self._quota_host:
                # Out of GP: the answer is about the account, not this link, so
                # the pass parks the host instead of failing every gallery.
                return self._finish(f"QUOTA|{self._quota_host}", result)

        # --- tier 1f: file-host engines ---------------------------------
        if not engine and not dry and pin_filehost:
            engine = self._filehost_engine(dl, final_dest, dl_rule, files_manifest)
            if engine is None and self._quota_host:
                # Host-wide: the quota is per IP, so one answer condemns them all.
                return self._finish(f"QUOTA|{self._quota_host}", result)

        # --- tiers 2-3: yt-dlp ------------------------------------------
        # dest_tpl wins over the site rule: it is either the destination's own
        # template or a full path template built from a queue line's
        # destination, and in both cases the caller was explicit about it.
        if dest_tpl:
            tpl = dest_tpl
        elif rule and rule.tpl:
            tpl = rule.tpl
        elif flat:
            tpl = self.settings.tpl_flat
        elif folder:
            tpl = self.settings.tpl_generic
        else:
            tpl = self.settings.tpl_default
        common = ["-P", str(final_dest), "-o", tpl]
        if flat or folder or dest_tpl:
            common3 = common
        elif rule and rule.tpl:
            common3 = ["-P", str(final_dest), "-o", rule.tpl]
        else:
            common3 = ["-P", str(final_dest), "-o", self.settings.tpl_generic]
        manifest_args = ["--print-to-file", "after_move:filepath", str(files_manifest)]
        # Before the bytes start, yt-dlp knows the final path (outtmpl applied),
        # so the lane line can link at the folder the file is really going into -
        # the creator subfolder included - instead of the destination root.
        target_args = (
            ["--print-to-file", "before_dl:%(filename)s", str(target_file)]
            if not dry else []
        )
        progress_args = [
            "--newline", "--progress", "--progress-template",
            ("download:dredge-yt %(progress.downloaded_bytes)s "
             "%(progress.total_bytes)s %(progress.speed)s"),
        ]
        yt_log = ""

        if not engine and not gdl_handled and self.engines.yt and (
            not pinned or pin_yt
        ):
            self._lane(f"[yt-dlp] {resolved}")
            yt_args: list[str] = []
            if dl_rule and dl_rule.native:
                yt_args = ["--downloader", "native"]
                self._lane("[yt-dlp] native downloader (native in sites.txt)")
            mark = len(self._buffer)
            rc, _ = self._engine_run(
                [self.engines.yt, "--ignore-config", "--config-locations",
                 str(self.paths.ytdlp_conf), *yt_args, *site_yt, *ignore_args,
                 *refresh_args, *common, *manifest_args, *target_args, *progress_args,
                 *extractor_args, *sim, dl],
                cwd=self.paths.root, sink=self._sink,
            )
            if rc == 0 and (
                produced(final_dest, sig0, self.text, dry)
                or _ALREADY_LINE.search(self.text)
            ):
                engine = "yt-dlp"
                self._extractor = self._read_extractor(extractor_file)
                if self._strict_blocks(resolved, self._extractor):
                    engine = None
                    blocked = True
            yt_log = "\n".join(self._buffer[mark:])

        if (
            not engine and not blocked and not gdl_handled and not dry and yt_log
            and not pinned
            and not re.search(r"Unsupported URL|is not a valid URL", yt_log)
            and self.engines.yt
        ):
            self._lane(f"[yt-dlp-native] {resolved} (retry without aria2c)")
            sig1 = dir_signature(final_dest)
            rc, _ = self._engine_run(
                [self.engines.yt, "--ignore-config", "--config-locations",
                 str(self.paths.ytdlp_conf), "--downloader", "native", *site_yt,
                 *ignore_args, *refresh_args, *common, *manifest_args, *target_args,
                 *progress_args, *extractor_args, dl],
                cwd=self.paths.root, sink=self._sink,
            )
            if rc == 0 and (
                produced(final_dest, sig1, self.text, False)
                or _ALREADY_LINE.search(self.text)
            ):
                engine = "yt-dlp-native"
                self._extractor = self._read_extractor(extractor_file)
                if self._strict_blocks(resolved, self._extractor):
                    engine = None
                    blocked = True

        generic_allowed = True
        if self.strict and not gdl_handled and not pinned:
            from .urls import host as url_host

            h = url_host(resolved)
            generic_allowed = any(
                h == d or h.endswith("." + d) for d in self._generic_sites()
            )
            if not generic_allowed:
                self._lane(
                    f"[strict] {h} is not in generic-sites.txt - the generic tier is "
                    "skipped (add the host there to allow it)"
                )

        if (
            not engine and not blocked and not gdl_handled and generic_allowed
            and self.engines.yt and not pinned
        ):
            self._lane(f"[yt-dlp-generic] {resolved}")
            rc, _ = self._engine_run(
                [self.engines.yt, "--ignore-config", "--config-locations",
                 str(self.paths.ytdlp_generic_conf), *ignore_args, *refresh_args,
                 *site_yt, *common3, *manifest_args, *target_args, *progress_args,
                 *extractor_args, *sim, dl],
                cwd=self.paths.root, sink=self._sink,
            )
            if rc == 0 and (
                produced(final_dest, sig0, self.text, dry)
                or _ALREADY_LINE.search(self.text)
            ):
                engine = "yt-dlp-generic"
                self._extractor = self._read_extractor(extractor_file)

        # One dedicated extractor can block the generic one: yt-dlp picks it by
        # URL, so "[Rule34Video] 4714072: No video formats found!" ends the link
        # even though the exact same page is readable by the generic extractor.
        # Excluding that name is the only lever yt-dlp offers (there is no
        # --force-generic-extractor any more), and it recovered 4/4 rule34video
        # links and an xh.partners short link in the 2026-12-09 audit.
        if (
            not engine and not blocked and not dry and not pinned
            and generic_allowed and self.engines.yt
        ):
            broken = _no_formats_extractor(self.text)
            if broken:
                self._lane(
                    f"[yt-dlp-generic] {resolved} (retry without {broken}: "
                    "its extractor found no formats)"
                )
                rc, _ = self._engine_run(
                    [self.engines.yt, "--ignore-config", "--config-locations",
                     str(self.paths.ytdlp_generic_conf), *ignore_args, *refresh_args,
                     *site_yt, *common3, *manifest_args, *target_args,
                     *progress_args, *extractor_args, "--ies", f"all,-{broken}",
                     *sim, dl],
                    cwd=self.paths.root, sink=self._sink,
                )
                if rc == 0 and (
                    produced(final_dest, sig0, self.text, dry)
                    or _ALREADY_LINE.search(self.text)
                ):
                    engine = "yt-dlp-generic"
                    self._extractor = self._read_extractor(extractor_file)

        # A yt-dlp tier counts only if a media file is actually on disk: a
        # manifest can list page assets (.js, .css) or preview images, which
        # are not downloads. Small videos are fine - size is not a signal.
        if (
            engine and str(engine).startswith("yt-dlp") and not dry
            and not file_records(self.text, final_dest, files_manifest, extensions=AV_EXT)
        ):
            engine = None
            self._lane(
                "[yt-dlp] no media file on disk after a successful exit - counting as failed "
                "(a page asset or an image is not a download)"
            )

        if engine:
            verdict = f"{'PARTIAL' if gdl_partial else 'OK'}|{engine}"
        elif RATE_RE.search(self.text):
            verdict = "FAILED"          # throttled: retry on a later run
        elif _IWARA_OFFLINE_LINE.search(self.text):
            verdict = "OFFLINE"
        elif _PRIVATE_LINE.search(self.text):
            # yt-dlp says "Private video. Login if you have permissions to
            # watch." - the account cannot see it, and a retry will not change
            # that, so the pass parks it instead of adding it to fail.txt.
            verdict = "PRIVATE|yt-dlp"
        elif self._invalid:
            # The link itself is unusable (a MEGA folder without its #key), so
            # there is nothing to retry; the pass parks it in skip.txt.
            verdict = "INVALID|megadl"
        elif self._gone or OFFLINE_RE.search(self.text):
            verdict = "OFFLINE"
        elif (
            not dry and not self._redirected
            and re.search(r"Unsupported URL|is not a valid URL", self.text)
        ):
            target = self._redirect_target(dl)
            if target:
                self._redirected = True
                verdict = self.download(
                    target, dest=dest, flat=flat, dest_tpl=dest_tpl,
                    ignore_records=ignore_records, retry_partial=retry_partial,
                    refresh=refresh, lane_log=lane_log, result=result,
                    archive=archive, slot=slot, queue_spec=queue_spec,
                )
                # After the retry: it truncates the lane log when it starts.
                self._lane(f"[redirect] {dl} -> {target}")
                return verdict
            verdict = "FAILED"
        elif self._stalled and not dry and self.settings.timeout_block_minutes > 0:
            # The engine was killed because the host stopped answering. Retrying
            # at once only hits the same wall, so the link waits with its host
            # instead of being marked failed (pawchive held one call open 42 s).
            minutes = self.settings.timeout_block_minutes
            self._lane(
                f"[dredge] the host stopped answering - this link and the rest "
                f"of it wait {minutes} minutes"
            )
            if archive:
                self._write_rows(
                    archive, url, engine, final_dest, files_manifest, rule,
                    playlist, page_ids,
                )
            return self._finish(
                f"DEFER|{int(time.time()) + minutes * 60}|{quota_host(dl)}", result
            )
        else:
            verdict = "FAILED"

        partial = bool(playlist and not engine and page_ids)
        if (engine or partial) and not dry and archive:
            self._write_rows(
                archive, url, engine, final_dest, files_manifest, rule,
                playlist, page_ids,
            )
        return self._finish(verdict, result)

    # -- helpers ---------------------------------------------------------
    def _finish(self, verdict: str, result: str | Path | None) -> str:
        self._lane(f"verdict: {verdict}")
        for temp in self._temps:
            try:
                temp.unlink()
            except OSError:
                pass
        self._temps.clear()
        if result:
            try:
                Path(result).write_text(verdict, encoding="utf-8")
            except OSError:
                pass
        return verdict

    def _gp_peak_wait(self, url: str) -> float:
        """Epoch a gallery's original stops costing GP, or ``0`` to run now."""
        if self.settings.dry_run:
            return 0.0
        if _off(self.settings.save_gp_peak):
            return 0.0
        if not _high_quality(self.settings.exhentai_quality):
            return 0.0             # the resized copy never costs GP
        if quota_host(url) != "exhentai.org":
            return 0.0             # no other host charges by the clock
        if gallery_key(url) is None:
            return 0.0             # an image page names no gallery to look up
        until = gp_peak_until(self._gallery_date(url), datetime.now(UTC))
        return until.timestamp() if until else 0.0

    def _gallery_date(self, url: str) -> datetime | None:
        """The gallery's posting time, cached per gallery id."""
        key = gallery_key(url)
        if key is None:
            return None
        gid = key[0]
        path = self.paths.state / "gallery-dates.json"
        if self._dates is None:
            self._dates = _read_dates(path)
        stamp = self._dates.get(gid)
        if stamp:
            try:
                return datetime.fromisoformat(stamp)
            except ValueError:
                self._dates.pop(gid, None)
        posted = gallery_posted(url, self.paths.cookies)
        if posted is not None:
            self._dates[gid] = posted.isoformat()
            _write_dates(path, self._dates)
        return posted

    def _listing_links(self, dl: str, selection: str) -> list[str]:
        """Image-page links for an e-hentai page list, or ``[]`` to use the range."""
        if quota_host(dl) != "exhentai.org":
            return []
        pages = expand_pages(selection)
        if pages is None:
            return []
        links = listing_page_links(dl, self.paths.cookies, pages)
        if links is None:
            self._lane("[gallery-dl] listing did not give every page - using the range")
            return []
        self._page_urls = dict(zip(pages, links))
        return links

    def _exhentai_quality(self) -> list[str]:
        """The original-or-resized choice for e-hentai, from ``dredge.conf``.

        Passed as ``-o`` so it beats ``gallery-dl.conf``: the shipped default is
        the 1280px copy, and ``high`` pins ``gp = "stop"`` so a refusal fails the
        link instead of quietly saving the smaller file.
        """
        if _high_quality(self.settings.exhentai_quality):
            return ["-o", "original=true", "-o", "gp=stop"]
        return ["-o", "original=false"]

    def _pixiv_ugoira_quality(self) -> list[str]:
        """The quality choice for pixiv ugoira, from ``dredge.conf``.

        ``high`` → keep original quality (``-o ugoira=copy`` or similar).
        ``low``  → re‑encode to a smaller webm/mp4.
        """
        if _high_quality(self.settings.ugoira_quality):
            return ["-o", "ugoira=copy"]
        return ["-o", "ugoira=webm"]

    def _generic_sites(self) -> tuple[str, ...]:
        from .destinations import load_domains

        return load_domains(self.paths.generic_sites)

    def _gallery_tier(
        self,
        url: str,
        dl: str,
        final_dest: Path,
        flat: bool,
        folder: str,
        dl_rule: SiteRule | None,
        playlist: Playlist | None,
        files_manifest: Path,
        sim: list[str],
        ignore: bool,
        archive: str | Path | None,
        sig: str,
        dry: bool,
        target_file: Path | None = None,
        retry_partial: bool = False,
    ) -> GalleryResult:
        """One gallery-dl attempt; used first or as the yt-dlp fallback."""
        result = GalleryResult()
        self._lane(f"[gallery-dl] {url}")
        args = self._gdl_args(
            dl, final_dest, flat or bool(folder), dl_rule, playlist,
            files_manifest, sim, ignore, target_file,
        )
        if retry_partial:
            # The attachments saved last time are on disk under their names:
            # skip exactly those and fetch only what failed.
            args = ["-o", "skip=true", *args]
        page = page_from_fragment(url)
        if page is None and dl_rule and dl_rule.page.isdigit():
            # The rule decides what a link without a page means (pixiv: page 1,
            # the first picture, instead of the whole post).
            page = dl_rule.page
        if page is not None:
            if page.isdigit():
                page = str(max(1, int(page)))
            self._page_urls = {}
            links = (
                self._listing_links(dl, page)
                if not playlist and args and args[-1] == dl else []
            )
            if links:
                self._lane(
                    f"[gallery-dl] {len(links)} page(s) from the gallery listing - "
                    "no api walk"
                )
                self._page_manifest = Path(f"{files_manifest}.num")
                try:
                    self._page_manifest.unlink()
                except OSError:
                    pass
                args = [
                    "--range", "1", *args[:-1],
                    "--Print-to-file", "after:{num} {_path}", str(self._page_manifest),
                    *links,
                ]
            else:
                self._lane(f"[gallery-dl] page {page} only")
                args = ["--range", page, *args]
        if playlist and archive:
            result.pages_manifest = Path(str(archive) + ".pages")
            try:
                result.pages_manifest.unlink()
            except OSError:
                pass
            args = ["--Print-to-file", "after:{id}", str(result.pages_manifest)] + args

        rc, _ = self._engine_run([self.engines.gdl, *args], cwd=self.paths.root, sink=self._sink)
        if ignore:
            self._auto_rename(args, files_manifest)
        out = self.text
        if _GP_STOP.search(out):
            # gallery-dl.conf sets gp = "stop", so the run ends here instead of
            # saving the 1280px copies. The pass parks the whole host: a retry
            # cannot conjure GP, and every other gallery link would say the same.
            self._quota_host = quota_host(dl)
            self._lane(
                "[gallery-dl] the account is out of GP for originals - every "
                "gallery link waits for the balance to refill"
            )
        if dl_rule and dl_rule.oauth and re.search(
            r"(?i)AuthenticationError|refresh.?token'?.? required", out
        ):
            # The site is pinned to gallery-dl and it has no token yet. The pass
            # runs the login flow once and retries the link, so a fresh install
            # authorises itself instead of failing every link it sees.
            self._lane(
                f"[gallery-dl] {dl_rule.oauth} needs authorization - "
                "the pass will run its login flow"
            )
            result.auth = dl_rule.oauth
            return result
        unsupported = bool(re.search(r"Unsupported URL|is not a valid URL", out))
        page_err = bool(re.search(r"\[(?!download\b)[\w-]+\]\[error\]", out))
        file_err = bool(re.search(r"\[download\]\[error\]", out))
        n_file_err = len(re.findall(r"\[download\]\[error\]", out))
        n_404 = len(re.findall(r"404 Not Found", out))
        throttled = bool(re.search(r"(?i)(too many requests|rate limit|too many attempts)", out))
        if throttled:
            # A 429 that is answered by a 404 for the same URL is the site's way
            # of saying the file is missing, not a rate limit. Parking the host
            # for it stops the whole queue for 15 minutes per missing picture.
            blocked = set(_TOO_MANY_URL.findall(out))
            missing = set(_NOT_FOUND_URL.findall(out))
            if blocked and blocked <= missing:
                throttled = False
        if throttled and not dry:
            # A 429 is about the IP, not the link: retrying the same file now
            # only deepens the block, and the rest of the host would get the
            # same answer. The link waits and so does the host.
            result.rate_limited = True
        dead_only = bool(
            playlist and n_file_err and not page_err and n_404 >= n_file_err and not throttled
        )
        gdl_err = (file_err or page_err) and not unsupported and not dead_only
        if page_err and not self._quota_host and site_banned(dl):
            # gallery-dl only says "Failed to extract gallery token" when the
            # site answers its rate-limit notice instead of the page, so one probe
            # tells a ban from a dead gallery. While the ban lasts every link on
            # the host gets the same notice: parking the host is what stops the
            # rest of the queue from failing one by one.
            self._quota_host = quota_host(dl)
            self._lane(
                "[gallery-dl] the site is rate-limiting this IP - every gallery "
                "link waits for the ban to lift"
            )
        result.page_ids = self._page_ids(result.pages_manifest) if playlist else []
        exit_ok = rc == 0 or dead_only
        media = file_records(out, final_dest, files_manifest)
        made = produced(final_dest, sig, out, dry)
        skipped = bool(_SKIP_LINE.search(out))
        # A metadata file is not a download: with the description rule on,
        # --write-info-json would otherwise turn an empty post into a success.
        metadata_only = bool(
            made and dl_rule and dl_rule.description and not playlist and not dry
        )
        # Only what this run actually wrote counts as a download. A file the
        # engine skipped - because of its archive or because the name is already
        # taken - is not one: "already downloaded" is decided by downloads.tsv,
        # never by what happens to sit on a disk.
        content = bool(
            result.page_ids or media or (made and not skipped and not metadata_only)
        )
        partial = bool(media) and gdl_err and not playlist and not dry
        # A non-zero exit is not proof that nothing was written: the pixiv ugoira
        # postprocessor converts the fetched zip to a .webm after the download
        # itself finished, and a kill or a failing ffmpeg leaves a clean log, a
        # finished file the engine reported, and a non-zero code. The engine's
        # own report wins over its exit status.
        if ((exit_ok or media) and not gdl_err and content) or partial:
            result.engine = "gallery-dl"
            result.partial = partial
            if dl_rule and dl_rule.description and not playlist:
                self._write_description(final_dest, dl)
        if not result.engine and playlist and not unsupported:
            result.handled = True
        if dl_rule and dl_rule.engine == "gdl":
            result.handled = True

        if _PENDING_LINE.search(out) and not media and not playlist:
            # "Incomplete/Missing file import ('pending')" or "('scraped')":
            # the archive knows the post but has not imported every file yet,
            # so every file URL 404s or is preview-only. Nothing can be fetched
            # now, the files may still arrive, and the post text is the only
            # thing worth keeping, so the link is parked.
            self._lane(
                "[gallery-dl] the archive has not imported every file yet - "
                "parking the link"
            )
            if self._save_parked_text():
                self._save_description(final_dest, dl, args)
            result.pending = True
            result.handled = True
        elif (
            exit_ok and not gdl_err and not playlist
            and _PREVIEW_LINE.search(out) and not media
        ):
            # The archive kept only thumbnails and did not flag the import as
            # incomplete: the full files are gone (a time-limited post, or a
            # mirror purge). No engine has the original and a retry cannot bring
            # it back, so the post is dead - the same outcome as a kemono post
            # whose file URLs answer 404.
            self._lane(
                "[gallery-dl] the archive kept only previews and calls the post "
                "complete - its full files are gone, marking it offline"
            )
            if self._save_parked_text():
                self._save_description(final_dest, dl, args)
            result.preview = True
            result.handled = True
        elif (
            exit_ok and not gdl_err and not playlist and not media and not skipped
            and not result.engine
            and not _PENDING_LINE.search(out)
            and not _PREVIEW_LINE.search(out)
        ):
            # The post has no files at all (an announcement, a text-only
            # update): gallery-dl writes nothing and exits 0. The text is the
            # whole download, so write the description and park the link
            # instead of calling it a success with an empty file list.
            self._lane(
                "[gallery-dl] this post has no files - keeping its text and "
                "recording it"
            )
            text_file = None
            if dl_rule and dl_rule.description and not self.settings.dry_run:
                text_file = self._write_description(final_dest, dl)
            result.text_only = True
            result.text_file = text_file
            result.handled = True
            if text_file and archive:
                try:
                    record = FileRecord(
                        name=text_file.name,
                        path=text_file,
                        size=text_file.stat().st_size,
                    )
                except OSError:
                    record = None
                if record:
                    try:
                        append_row(
                            archive,
                            _row(self.knowledge.canon(url), [record], final_dest),
                        )
                    except OSError:
                        pass
        elif exit_ok and not gdl_err and not media and skipped and not result.engine:
            # gallery-dl skipped what it found on disk (its archive is off, so
            # this is a name that already exists). Nothing was fetched, so
            # nothing is recorded: downloads.tsv stays the only record.
            self._lane("[gallery-dl] nothing new to fetch - no record written")
            result.noop = True
            result.handled = True
        return result

    def _save_parked_text(self) -> bool:
        """Whether a parked post (preview-only or pending) keeps its text."""
        return self.settings.preview_description.strip().lower() not in (
            "off", "no", "false", "0", "",
        )

    def _save_description(self, dest: Path, url: str, args: list[str]) -> None:
        """Fetch the post metadata for a parked post, then save its text.

        ``--write-info-json`` writes the post metadata even when every file is
        skipped, into the same folder the files would have gone to; the
        ``.description`` beside it is the same plain-text sidecar yt-dlp writes
        for a video, so a preview-only post still leaves a record of what it is.
        """
        if self.settings.dry_run:
            return
        self._engine_run(
            [self.engines.gdl, "--write-info-json", *args],
            cwd=self.paths.root, sink=self._sink,
        )
        # No exit-code check: a pending import fails the same 404s again but
        # still writes info.json, which is the only thing wanted here.
        self._write_description(dest, url)

    def _write_description(self, dest: Path, url: str) -> Path | None:
        """Turn the info.json gallery-dl wrote into <id>_<title>.description."""
        info = self._find_info(dest, _post_id(url))
        if info is None:
            self._lane("[gallery-dl] no info.json was written - no post text to keep")
            return None
        try:
            data = json.loads(info.read_text(encoding="utf-8", errors="replace"))
            stem = _safe_name(f"{data.get('id') or info.parent.name}_{data.get('title') or ''}")
            target = info.parent / f"{stem or 'post'}.description"
            target.write_text(_description_text(data, url), encoding="utf-8")
        except (OSError, ValueError):
            return None
        try:
            # The description is the record; info.json was only its source.
            info.unlink()
        except OSError:
            pass
        return target

    @staticmethod
    def _find_info(dest: Path, post_id: str) -> Path | None:
        """The info.json gallery-dl wrote for this post, if it is findable."""
        if not post_id:
            return None
        for pattern in (f"{post_id}/info.json", f"*/{post_id}/info.json",
                        f"*/*/{post_id}/info.json"):
            for path in dest.glob(pattern):
                if path.is_file():
                    return path
        return None

    def _ytdlp_author(self, url: str) -> str:
        """The uploader's display name from yt-dlp (gallery-dl often has the handle)."""
        if not self.engines.yt:
            return ""
        _, out = self._engine_run(
            [self.engines.yt, "--ignore-config", "--config-locations",
             str(self.paths.ytdlp_conf), "--no-download-archive", "--simulate",
             "--no-warnings", "--print", "%(uploader)s", url],
            cwd=self.paths.root,
        )
        for line in reversed(out.splitlines()):
            name = line.strip()
            if name and not name.startswith("[") and name != "NA":
                return name
        return ""

    def _gdl_args(
        self,
        dl: str,
        dest: Path,
        flat: bool,
        rule: SiteRule | None,
        playlist: Playlist | None,
        files_manifest: Path,
        sim: list[str],
        ignore: bool,
        target_file: Path | None = None,
    ) -> list[str]:
        args = ["--config-ignore", "-c", str(self.paths.gallery_conf)]
        if rule and rule.ipv4:
            # gallery-dl tries every AAAA address before IPv4, each with the
            # full timeout. pawchive.pw publishes AAAA that black-holes from
            # this network, so a request cost 42 s; -4 skips them (CLI-only:
            # there is no force-ipv4 config key).
            args.append("-4")
        if self.paths.gallery_runtime.exists():
            args += ["-c", str(self.paths.gallery_runtime)]
        # downloads.tsv is the only record of what was downloaded, so the
        # engine's own archive must not decide anything: it would skip a page the
        # record does not know (or fetch one the record already has).
        args += ["-o", "archive=null"]
        if quota_host(dl) == "exhentai.org":
            args += self._exhentai_quality()
        if quota_host(dl).startswith("pixiv"):
            args += self._pixiv_ugoira_quality()
        args += ["-D" if flat else "-d", str(dest)]
        if rule and rule.gdl:
            for option in rule.gdl:
                args += ["-o", option]
        if rule and rule.description and not playlist:
            # One info.json for the whole post, which _write_description turns
            # into <id>_<title>.description and deletes. Only for post URLs: a
            # creator page would leave one info.json per post behind.
            args.append("--write-info-json")
        if rule and rule.author == "yt-dlp":
            author = self._ytdlp_author(dl)
            if author:
                args += ["-o", f"directory={author}"]
        if files_manifest:
            args += ["--Print-to-file", "after:{_path}", str(files_manifest)]
        if target_file and not sim:
            # prepare-after: the target path exists but nothing was fetched yet
            args += [
                "--Print-to-file", "prepare-after:{_path}", str(target_file),
            ]
        if ignore:
            temp = Path(_temp_archive())
            self._temps.append(temp)
            args = ["--download-archive", str(temp)] + args
        args += sim
        args.append(dl)
        return args

    def _auto_rename(self, args: list[str], files_manifest: Path) -> None:
        """Move files gallery-dl skipped to a free name, then fetch new copies."""
        aside: list[Path] = []
        for m in _SKIP_LINE.finditer(self.text):
            p = Path(m.group(1).strip())
            if p.is_file():
                aside.append(p)
        aside = list(dict.fromkeys(aside))
        if not aside:
            return
        moved = 0
        for p in aside:
            try:
                p.rename(unique_path(p))
                moved += 1
            except OSError:
                pass
        self._lane(f"[auto-rename] {moved} existing file(s) moved aside")
        self._engine_run([self.engines.gdl, "--no-skip", *args], cwd=self.paths.root, sink=self._sink)

    def _page_ids(self, manifest: Path | None) -> list[str]:
        if not manifest or not manifest.is_file():
            return []
        out = []
        for line in manifest.read_text(encoding="utf-8", errors="replace").splitlines():
            text = line.strip()
            if re.fullmatch(r"\d+", text):
                out.append(text)
        return list(dict.fromkeys(out))

    def _read_extractor(self, path: Path) -> str:
        """The extractor yt-dlp reported for the files it moved (last line)."""
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        return lines[-1].lower() if lines else ""

    def _strict_blocks(self, url: str, extractor: str) -> bool:
        """True when strict mode refuses a generic result from an unknown host."""
        if not self.strict or extractor != "generic":
            return False
        from .urls import host as url_host

        host = url_host(url)
        if any(host == d or host.endswith("." + d) for d in self._generic_sites()):
            return False
        self._lane(
            f"[strict] {host} has no dedicated extractor - add `{host}` to "
            "config/generic-sites.txt to allow the generic tier"
        )
        return True

    def _expand_flat(self, dl: str, spec: str = "") -> str | None:
        self._lane(f"[expand] flat listing {dl}")
        _rc, out = self._engine_run(
            [self.engines.yt, "--ignore-config", "--config-locations",
             str(self.paths.ytdlp_conf), "--no-download-archive", "--flat-playlist",
             "--simulate", "--print", "%(webpage_url)s", dl],
            cwd=self.paths.root,
        )
        items = list(dict.fromkeys(
            line.strip() for line in out.splitlines()
            if re.match(r"(?i)^https?://", line.strip())
        ))
        if not items:
            self._lane("[expand] yt-dlp listed nothing - crawling the page instead")
            return None
        staged = self.paths.staged_queue
        # The line's destination travels with every item: a creator URL copied
        # with a folder still means that folder for each of its posts.
        payload = "".join(
            (f"{item}\t{spec}" if spec else item) + "\r\n" for item in items
        )
        for _ in range(5):
            try:
                with staged.open("a", encoding="utf-8", newline="") as fh:
                    fh.write(payload)
                self._lane(f"[expand] {len(items)} item URL(s) staged for the next pass")
                return "OK|expanded"
            except OSError:
                time.sleep(0.2)
        self._lane("[expand] could not write queue-requeue.txt - crawling the page instead")
        return None

    _CREATOR = re.compile(r"(?i)^/([^/]+)/user/([^/?#]+)/?$")

    def _expand_kemono(self, dl: str, spec: str = "") -> str | None:
        """List a kemono-family creator through the API instead of crawling it.

        The creator page is one gallery-dl playlist run with ``archive=null``, so
        every file already on disk is fetched again as a ``.1``/``.2`` copy and
        nothing is recorded until the crawl ends. The API returns 50 posts per
        page; only posts the records do not know are staged for the next pass.
        """
        parts = urllib.parse.urlsplit(dl)
        match = self._CREATOR.match(parts.path)
        if not match:
            return None
        service, user = match.groups()
        base = f"{parts.scheme}://{parts.netloc}"
        self._lane(f"[expand] listing {base}/{service}/user/{user} through the API")
        posts = self._api_posts(base, service, user)
        if posts is None:
            self._lane("[expand] the API did not answer - crawling the page instead")
            return None

        items = []
        for post in posts:
            post_id = str(post.get("id") or "")
            if not post_id:
                continue
            item = f"{base}/{service}/user/{user}/post/{post_id}"
            keys = self.knowledge.keys(item)
            if item in self.seen or any(key in self.seen for key in keys):
                continue
            if any(key in self.skip_always for key in keys):
                continue
            items.append(item)
        if not items:
            self._lane(f"[expand] {len(posts)} post(s) listed - nothing new")
            return "OK|expanded"

        staged = self.paths.staged_queue
        payload = "".join(
            (f"{item}\t{spec}" if spec else item) + "\r\n" for item in items
        )
        for _ in range(5):
            try:
                with staged.open("a", encoding="utf-8", newline="") as fh:
                    fh.write(payload)
                self._lane(
                    f"[expand] {len(items)} new post URL(s) of {len(posts)} staged "
                    "for the next pass"
                )
                return "OK|expanded"
            except OSError:
                time.sleep(0.2)
        self._lane("[expand] could not write queue-requeue.txt - crawling the page instead")
        return None

    def _api_posts(self, base: str, service: str, user: str) -> list[dict] | None:
        """Every post of a creator, 50 per API page; ``None`` on a failed call."""
        posts: list[dict] = []
        offset = 0
        while True:
            page = self._get_json(f"{base}/api/v1/{service}/user/{user}?o={offset}")
            if page is None:
                return None
            if not page:
                break
            posts.extend(post for post in page if isinstance(post, dict))
            offset += len(page)
            if len(page) < 50:
                break
        return posts

    def _redirect_target(self, url: str) -> str | None:
        """The URL a redirect lands on, or ``None`` when it does not move.

        Used when the engines answer "Unsupported URL": the sites keep short
        shapes that redirect to the canonical page (pawchive's
        ``/patreon/post/<id>`` does), and gallery-dl matches the URL it was given
        rather than the redirect.
        """
        import socket

        original = socket.getaddrinfo

        def ipv4(*args, **kwargs):
            rows = original(*args, **kwargs)
            v4 = [row for row in rows if row[0] == socket.AF_INET]
            return v4 or rows

        socket.getaddrinfo = ipv4
        try:
            request = urllib.request.Request(url, headers={"User-Agent": "dredge"})
            with urllib.request.urlopen(request, timeout=20) as response:
                final = response.geturl()
        except (OSError, ValueError):
            return None
        finally:
            socket.getaddrinfo = original
        return final if final and final != url else None

    def _get_json(self, url: str) -> list | None:
        """GET a JSON list over IPv4: pawchive's AAAA records black-hole."""
        import json
        import socket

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
            return data if isinstance(data, list) else None
        except (OSError, ValueError):
            return None
        finally:
            socket.getaddrinfo = original

    def _filehost_engine(
        self,
        dl: str,
        dest: Path,
        rule: SiteRule,
        files_manifest: Path,
    ) -> str | None:
        name = rule.engine
        exe = self.engines.for_rule(name)
        if not exe:
            self._lane(f"[{name}] not installed - cannot fetch this host without it (engine= in sites.txt)")
            return None
        self._lane(f"[{name}] {dl}")
        # Download straight into the destination: megatools keeps its partial
        # data in .megatmp.<id> files next to the target, so a killed run can
        # resume instead of starting over. Nothing is deleted on failure.
        #
        # What appeared is read from the folder this engine writes into, never
        # from the destination root: the other lanes are filling that root at
        # the same moment, and their files are not this link's download. A Drive
        # folder link gets a folder of its own, so everything inside it is.
        folder_link = "/folders/" in dl or "folderview" in dl
        watch = Path(self._gdown_output(dl, dest)) if name == "gdown" else dest
        before = _file_snapshot(watch)
        if name == "megadl":
            args = [exe, "dl", "--path", str(dest), "--no-ask-password",
                    "--ignore-config-file", dl]
        elif name == "gdown":
            # Drive is used for public folders. Asking as the logged-in account
            # turns "public but not shared with me" into an empty listing, so
            # anonymous is the default and the jar is only a fallback.
            args = self._gdown_args(exe, dl, dest, cookies=False)
        else:
            args = [exe, "-o", str(dest), "-m", "4", "-t", "2", dl]
        rc, out = self._engine_run(args, cwd=self.paths.root, sink=self._sink, stop_on=_QUOTA_STOP)
        moved = sorted(_file_snapshot(watch) - before)
        if name == "gdown" and not folder_link:
            # A file link lands straight in the destination root, next to the
            # creator folders: only a file written there itself is this link's.
            moved = [p for p in moved if Path(p).parent == watch]
        if name == "gdown" and "--no-cookies" in args and (
            rc != 0 or ("/folders/" in dl and not moved)
        ) and self.paths.cookies.exists():
            # Private links are the only thing the jar helps with: an anonymous
            # run either errors or lists nothing. Retrying costs one request.
            self._lane(
                "[gdown] anonymous access did not work - retrying with the cookie jar"
            )
            rc, out = self._engine_run(
                self._gdown_args(exe, dl, dest, cookies=True),
                cwd=self.paths.root, sink=self._sink, stop_on=_QUOTA_STOP,
            )
            moved = sorted(_file_snapshot(watch) - before)
            if not folder_link:
                moved = [p for p in moved if Path(p).parent == watch]
        if moved:
            try:
                files_manifest.write_text(
                    "".join(path + "\n" for path in moved), encoding="utf-8"
                )
            except OSError:
                pass
        if name == "megadl":
            if re.search(r"(?i)invalid mega download link", out):
                # megatools refuses the URL before it ever talks to MEGA: a
                # folder link needs its "#<key>", so nothing can be known about
                # the folder - not even whether it still exists. Park it.
                self._invalid = True
                self._lane(
                    "[megadl] the link is incomplete (a MEGA folder link needs "
                    "its #key) - parked; paste the full link and retry skipped"
                )
            elif re.search(r"(?i)malformed attributes", out):
                # The folder answered, but its attributes do not decrypt: the
                # key is wrong (a 22-character key from another link does this).
                # Retrying with the same link cannot help either.
                self._invalid = True
                self._lane(
                    "[megadl] the #key does not decrypt this folder - wrong key, "
                    "not a dead link; parked, retry skipped with the right link"
                )
        if rc == 0 and moved:
            return name
        if rc == 0:
            if not self._invalid:
                self._lane(f"[{name}] exit 0 but nothing new on disk - counting as failed")
        else:
            self._lane(f"[{name}] exit {rc}")
            if moved:
                self._lane(f"[{name}] kept {len(moved)} finished file(s)")
            if any(p.is_file() for p in dest.rglob(".megatmp.*")):
                self._lane(f"[{name}] partial data kept - the next run resumes it")
            if re.search(r"(?i)over ?quota|transfer quota|quota exceeded", out):
                self._lane(f"[{name}] MEGA transfer quota for this IP is spent - retry on a later run")
            if re.search(r"(?i)EBLOCKED|IP (?:is )?blocked", out):
                # EBLOCKED names the link, not the IP: on 2026-12-08 two links
                # of three answered it while the third downloaded from the same
                # IP over IPv4 and IPv6. The link fails; the host keeps going.
                self._lane(
                    f"[{name}] MEGA blocked this link (the file or its uploader) - "
                    "it goes to fail.txt; other MEGA links are unaffected"
                )
            if re.search(_QUOTA_STOP, out):
                # The quota is per IP, so this answer applies to every link on
                # the host, not just this one: the pass parks the rest.
                self._quota_host = quota_host(dl)
            if name == "megadl" and re.search(r"(?i)server returned error ENOENT", out):
                # ENOENT from MEGA's 'g' call means the node is not there at
                # all: deleted, or the link is wrong. No retry can fix it.
                self._gone = True
                self._lane(
                    "[megadl] MEGA answers ENOENT - the file no longer exists "
                    "(deleted, or a broken link), not a quota problem"
                )
            if re.search(r"(?i)too many users have viewed|download quota|quota exceeded"
                r"|cannot retrieve the public link|many accesses",
                out,
            ):
                self._lane(
                    f"[{name}] Drive refused it: the link is not public any more, "
                    "or the access limit for this file is spent - retry later"
                )
                if name == "gdown" and drive_file_gone(dl):
                    # The same wording covers a deleted file and a throttled one;
                    # the endpoint itself says which, and only a deleted file is
                    # worth parking in offline.txt.
                    self._gone = True
                    self._lane(
                        "[gdown] Drive answers 404 for this file - it was deleted, "
                        "not throttled"
                    )
        return None

    def _gdown_args(
        self, exe: str, url: str, dest: Path, *, cookies: bool
    ) -> list[str]:
        """The gdown command line, with or without the browser cookie jar.

        ``-c`` resumes a partial file and skips a finished one; ``--retries``
        covers the transient 403s Drive answers under load.
        """
        args = [exe, "-c", "--retries", "3", "-O", self._gdown_output(url, dest)]
        if "/folders/" in url:
            # gdown only treats a URL as a folder when told to: without this a
            # /drive/u/0/folders/<id>?resourcekey=... link is taken for a file
            # and the page itself is downloaded.
            args.append("--folder")
        args += self._gdown_cookies() if cookies else ["--no-cookies"]
        args.append(url)
        return args

    def _gdown_output(self, url: str, dest: Path) -> str:
        """Where gdown writes: a folder link gets a folder with the folder's name.

        gdown would name it after the raw id, which says nothing; the folder's
        own name is what a person recognises.
        """
        match = re.search(r"/folders/([A-Za-z0-9_-]+)", url)
        if not match and "folderview" in url:
            match = re.search(r"[?&]id=([A-Za-z0-9_-]+)", url)
        if match:
            folder_id = match.group(1)
            if folder_id not in self._drive_names:
                self._drive_names[folder_id] = drive_folder_name(folder_id)
            return str(dest / (self._drive_names[folder_id] or folder_id))
        return str(dest) + os.sep      # trailing separator: keep the file's name

    def _gdown_cookies(self) -> list[str]:
        """A throwaway copy of config/cookies.txt; gdown rewrites the file it reads."""
        source = self.paths.cookies
        if not source.exists():
            return ["--no-cookies"]
        target = Path(tempfile.gettempdir()) / f"dredge-gdown-{uuid.uuid4().hex}.txt"
        try:
            target.write_bytes(source.read_bytes())
        except OSError:
            return ["--no-cookies"]
        self._temps.append(target)
        return ["--cookies", str(target)]

    def _write_rows(
        self,
        archive: str | Path,
        url: str,
        engine: str | None,
        dest: Path,
        manifest: Path,
        rule: SiteRule | None,
        playlist: Playlist | None,
        page_ids: list[str],
    ) -> None:
        include_skipped = False
        if str(engine or "").startswith("yt-dlp"):
            extensions = AV_EXT
        elif engine in FILEHOST_ENGINES:
            # A file host names a file, not a media type, so its manifest is the
            # whole truth - extension or no extension.
            extensions = ""
        else:
            extensions = MEDIA_EXT
        records = file_records(
            self.text, dest, manifest,
            include_skipped=include_skipped, extensions=extensions,
        )
        if rule and records:
            records = self._apply_site_rules(rule, records)
        lines: list[str] = []
        if playlist:
            by_post: dict[str, list[FileRecord]] = {}
            post_re = re.compile(playlist.rule.postid)
            for record in records:
                m = post_re.search(record.name)
                if m:
                    by_post.setdefault(m.group(1), []).append(record)
            for post_id in sorted(by_post):
                hit = by_post[post_id]
                page = playlist.rule.posturl
                page = page.replace("{host}", playlist.host).replace("{service}", playlist.service)
                page = page.replace("{user}", playlist.user).replace("{id}", post_id)
                lines.append(format_row(_row(self.knowledge.canon(page), hit, dest)))
        elif records and self._page_urls and engine == "gallery-dl":
            lines.extend(self._page_rows(records, url, dest))
        elif records:
            lines.append(format_row(_row(self.knowledge.canon(url), records, dest)))
        if lines:
            try:
                Path(archive).write_text(
                    "".join(line + "\r\n" for line in lines),
                    encoding="utf-8",
                    newline="",
                )
            except OSError:
                pass

    def _page_rows(self, records: list[FileRecord], url: str, dest: Path) -> list[str]:
        """One row per page of a page-list run, keyed by the page's own /s/ URL.

        The page a file came from is gallery-dl's ``num`` (the ``-###`` of the
        image URL), read from the manifest it wrote - not parsed out of the file
        name. Files without a page go on the gallery row as before.
        """
        numbers: dict[str, int] = {}
        manifest = self._page_manifest
        if manifest and manifest.is_file():
            for line in manifest.read_text(encoding="utf-8", errors="replace").splitlines():
                number, _, path = line.partition(" ")
                if number.isdigit() and path:
                    numbers[os.path.normcase(path.strip())] = int(number)
        by_page: dict[int, list[FileRecord]] = {}
        rest: list[FileRecord] = []
        for record in records:
            number = numbers.get(os.path.normcase(str(record.path)))
            if number in self._page_urls:
                by_page.setdefault(number, []).append(record)
            else:
                rest.append(record)
        lines = [
            format_row(_row(self.knowledge.canon(self._page_urls[number]), by_page[number], dest))
            for number in sorted(by_page)
        ]
        if rest:
            lines.append(format_row(_row(self.knowledge.canon(url), rest, dest)))
        return lines

    def _apply_site_rules(self, rule: SiteRule, records: list[FileRecord]) -> list[FileRecord]:
        drop: list[FileRecord] = []
        if rule.min_size > 0:
            drop.extend(r for r in records if r.size < rule.min_size)
        if rule.keep > 0 and len(records) > rule.keep:
            drop.extend(records[rule.keep:])
        for record in drop:
            self._lane(f"[site] discarding {record.size:,} B: {record.name}")
            try:
                record.path.unlink()
            except OSError:
                pass
        doomed = {id(record) for record in drop}
        return [r for r in records if id(r) not in doomed]


def _author_of(path: Path, dest: Path) -> str:
    """The creator folder a file sits in, relative to the destination root."""
    try:
        parts = path.relative_to(dest).parts
    except ValueError:
        return ""
    return parts[0] if len(parts) > 1 else ""


def _row(url: str, records: list[FileRecord], dest: Path | None = None):
    from .archive import Row

    author = ""
    if dest is not None:
        for record in records:
            author = _author_of(record.path, dest)
            if author:
                break
    return Row(
        timestamp=_now(),
        url=url,
        names=tuple(r.name for r in records),
        sizes=tuple(r.size for r in records),
        author=author,
    )


def _url_path(url: str) -> str:
    m = re.match(r"(?i)^(?:[a-z][a-z0-9+.-]*://)?[^/?#]+([^?#]*)", url)
    return m.group(1) if m else ""


def _temp_archive() -> str:
    return str(Path(tempfile.gettempdir()) / f"dredge-archive-{uuid.uuid4().hex}.txt")


def _file_snapshot(folder: Path) -> set[str]:
    """Files under ``folder``, ignoring megatools' in-progress temp files."""
    if not folder.is_dir():
        return set()
    found: set[str] = set()
    for item in folder.rglob("*"):
        if item.is_file() and not item.name.startswith(".megatmp."):
            found.add(str(item))
    return found
