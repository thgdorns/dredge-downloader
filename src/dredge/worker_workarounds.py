"""Code-level workarounds kept out of ``worker.py``.

Everything here corresponds to an entry in ``workarounds.json`` whose fix needs
Dredge logic because the engine has no option for it: the site data (regexes,
probe URLs, flags) lives in ``sites.txt`` and is only read here. Keeping these
helpers together makes an expired workaround easy to find and delete.
"""

from __future__ import annotations

import contextlib
import http.cookiejar
import re
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .sites import SiteRule


def _rule_regex(
    rule: SiteRule | None, key: str, flags: int = 0,
) -> re.Pattern[str] | None:
    """Compile a regex carried by a site rule's ``key=`` value, or ``None``."""
    raw = rule.extra.get(key, "") if rule else ""
    if not raw:
        return None
    try:
        return re.compile(raw, flags)
    except re.error:
        return None


def _enabled(rule: SiteRule | None, key: str) -> bool:
    raw = rule.extra.get(key, "") if rule else ""
    return raw.strip().lower() not in ("", "off", "no", "false", "0")


# -- Drive: missing-file probe (drive-gone-probe) ---------------------------


def file_gone(
    url: str, rule: SiteRule | None = None, timeout: float = 15.0,
) -> bool:
    """True when a file host's download endpoint answers 404 for this file.

    gdown reports "Cannot retrieve the public link ... or have had many
    accesses" for both a deleted file and a temporarily throttled one, so the
    status is asked directly: a live file answers 206 to a one-byte range (and
    the connection is dropped unread), a deleted one answers 404. The rule
    carries the host's ``goneid=`` and ``goneurl=`` (``{id}`` filled in) so no
    host shape lives here.
    """
    pattern = _rule_regex(rule, "goneid", re.IGNORECASE)
    template = rule.extra.get("goneurl", "") if rule else ""
    if pattern is None or not template:
        return False
    match = pattern.search(url)
    if not match:
        return False
    probe = template.replace("{id}", match.group(1))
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


# -- Drive: gdown cookie jar (drive-cookie-copy) ----------------------------


def gdown_cookie_args(source: Path, temps: list[Path]) -> list[str]:
    """A throwaway copy of config/cookies.txt; gdown rewrites the file it reads."""
    if not source.exists():
        return ["--no-cookies"]
    target = Path(tempfile.gettempdir()) / f"dredge-gdown-{uuid.uuid4().hex}.txt"
    try:
        target.write_bytes(source.read_bytes())
    except OSError:
        return ["--no-cookies"]
    temps.append(target)
    return ["--cookies", str(target)]


# -- pawchive: force IPv4 (pawchive-ipv4) and backend redirect (pawchive-redirect)


@contextlib.contextmanager
def _force_ipv4(enabled: bool):
    """Run the block with AAAA answers filtered out when ``enabled``.

    A host whose IPv6 addresses black-hole (pawchive) otherwise waits out the
    full timeout on each address before IPv4; ``socket.getaddrinfo`` is the only
    place to drop them for urllib, and this keeps the swap in one place.
    """
    if not enabled:
        yield
        return
    import socket

    original = socket.getaddrinfo

    def force_ipv4(*args, **kwargs):
        rows = original(*args, **kwargs)
        v4 = [row for row in rows if row[0] == socket.AF_INET]
        return v4 or rows

    socket.getaddrinfo = force_ipv4
    try:
        yield
    finally:
        socket.getaddrinfo = original


def redirect_target(
    url: str, *, ipv4: bool = False, timeout: float = 20.0,
) -> str | None:
    """The URL a redirect lands on, or ``None`` when it does not move.

    Used when the engines answer "Unsupported URL": the sites keep short
    shapes that redirect to the canonical page (pawchive's
    ``/patreon/post/<id>`` does), and gallery-dl matches the URL it was given
    rather than the redirect. ``ipv4`` follows the site rule: an AAAA answer
    that black-holes would only cost the full timeout.
    """
    with _force_ipv4(ipv4):
        try:
            request = urllib.request.Request(url, headers={"User-Agent": "dredge"})
            with urllib.request.urlopen(request, timeout=timeout) as response:
                final = response.geturl()
        except (OSError, ValueError):
            return None
    return final if final and final != url else None


# -- pawchive: a missing file answers 429 then 404 (pawchive-429-404) --------


_TOO_MANY_URL = re.compile(r"429 Too Many Requests'? for '([^']+)'")
_NOT_FOUND_URL = re.compile(r"404 Not Found'? for '([^']+)'")


def missing_after_429(rule: SiteRule | None, text: str) -> bool:
    """True when every 429 in the output is followed by a 404 for the same URL."""
    if not _enabled(rule, "missing429"):
        return False
    blocked = set(_TOO_MANY_URL.findall(text))
    missing = set(_NOT_FOUND_URL.findall(text))
    return bool(blocked and blocked <= missing)


# -- e-hentai: ban probe (exhentai-ban-probe) -------------------------------


def site_banned(url: str, rule: SiteRule | None = None, timeout: float = 15.0) -> bool:
    """True when the host answers this URL with its rate-limit notice.

    A host whose notice cannot be read from the link itself names the page that
    serves it with ``banprobe=`` and words it with ``banregex=`` in sites.txt
    (exhentai.org refuses an anonymous request with a redirect loop, while its
    twin shows the same per-IP notice to anyone), so the probe is configuration,
    not a hardcoded host.
    """
    probe = (rule.extra.get("banprobe", "") if rule else "") or url
    notice = _rule_regex(rule, "banregex", re.IGNORECASE)
    if notice is None:
        return False
    request = urllib.request.Request(probe, headers={
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
    })
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            page = response.read(4096).decode("utf-8", "replace")
    except Exception:  # noqa: BLE001 - a probe must never break the download
        return False
    return bool(notice.search(page))


# -- e-hentai: GP failure and peak-hour wait (exhentai-gp-silent) ------------


def gp_failed(rule: SiteRule | None, text: str) -> bool:
    """True when gallery-dl says the account is out of GP for originals."""
    pattern = _rule_regex(rule, "gpfail", re.IGNORECASE)
    return bool(pattern and pattern.search(text))


# e-hentai charges GP for an original image unless the account is a donator, the
# gallery is newer than 3 months, or it is newer than 12 months and the request
# falls outside "peak hours" (EHWiki, Downloading). Peak is 14:00-20:00 UTC
# Monday to Saturday and 05:00-20:00 UTC on Sunday, so a gallery in the three to
# twelve month window is free a few hours later: waiting beats paying.
_GP_YOUNG_DAYS = 90
_GP_OLD_DAYS = 365


def gallery_key(url: str, rule: SiteRule | None = None) -> tuple[str, str] | None:
    """The gallery id and token of a ``/g/`` link, from its rule's ``gallerykey=``."""
    pattern = _rule_regex(rule, "gallerykey", re.IGNORECASE)
    if pattern is None:
        return None
    match = pattern.search(url.partition("#")[0])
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


def gallery_posted(
    url: str, cookies: Path | None, rule: SiteRule | None = None,
    timeout: float = 15.0,
) -> datetime | None:
    """The gallery page's ``Posted:`` time, read from the host the link names.

    One page, no images and no GP: the same request a browser makes when the
    gallery is opened. exhentai-only galleries need the login cookies, so the
    jar is handed to the opener; a failure only means "assume it is free now".
    """
    key = gallery_key(url, rule)
    if key is None:
        return None
    posted_re = _rule_regex(rule, "posted")
    template = rule.extra.get("galleryurl", "") if rule else ""
    if posted_re is None or not template:
        return None
    gid, token = key
    jar = http.cookiejar.MozillaCookieJar(str(cookies) if cookies else None)
    if cookies:
        try:
            jar.load(ignore_discard=True, ignore_expires=True)
        except (OSError, http.cookiejar.LoadError):
            pass
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    gallery_url = (
        template.replace("{host}", urllib.parse.urlsplit(url).hostname or "")
        .replace("{gid}", gid).replace("{token}", token)
    )
    request = urllib.request.Request(
        gallery_url,
        headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"},
    )
    try:
        with opener.open(request, timeout=timeout) as response:
            page = response.read().decode("utf-8", "replace")
    except Exception:  # noqa: BLE001 - a probe must never break the download
        return None
    match = posted_re.search(page)
    if not match:
        return None
    try:
        return datetime.strptime(match.group(1).strip(), "%Y-%m-%d %H:%M").replace(
            tzinfo=UTC
        )
    except ValueError:
        return None


# -- e-hentai: page-list scrape (exhentai-page-list) ------------------------


# A gallery listing page shows this many thumbnails, each linking to its image page.
_LISTING_SIZE = 20


def _listing_size(rule: SiteRule | None) -> int:
    raw = rule.extra.get("listingsize", "") if rule else ""
    try:
        value = int(raw) if raw else _LISTING_SIZE
    except ValueError:
        return _LISTING_SIZE
    return value if value > 0 else _LISTING_SIZE


def listing_page_links(
    url: str, cookies: Path | None, pages: list[int],
    rule: SiteRule | None = None, timeout: float = 20.0,
) -> list[str] | None:
    """The image-page link of each gallery page, read from the listing pages.

    Listing page ``p`` shows pages ``20p+1`` to ``20p+20`` with a link to each one's
    ``/s/<hash>/<gid>-<page>``. That is one request per 20 pages, where the
    extractor's own api.php walk costs about two requests per page from the start
    of the gallery. ``None`` when the listing cannot be read or lacks a wanted page,
    so the caller falls back to gallery-dl's own range.
    """
    key = gallery_key(url, rule)
    if key is None:
        return None
    gid, token = key
    host = urllib.parse.urlsplit(url).hostname or ""
    page_template = rule.extra.get("listpage", "") if rule else ""
    item_pattern = rule.extra.get("listitem", "") if rule else ""
    image_template = rule.extra.get("imageurl", "") if rule else ""
    if not page_template or not item_pattern or not image_template:
        return None
    item_re = item_pattern.replace("{gid}", gid)
    jar = http.cookiejar.MozillaCookieJar(str(cookies) if cookies else None)
    if cookies:
        try:
            jar.load(ignore_discard=True, ignore_expires=True)
        except (OSError, http.cookiejar.LoadError):
            pass
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    links: dict[int, str] = {}
    listing_size = _listing_size(rule)
    for index in sorted({(page - 1) // listing_size for page in pages}):
        page_url = (
            page_template.replace("{host}", host)
            .replace("{gid}", gid).replace("{token}", token)
            .replace("{page}", str(index))
        )
        request = urllib.request.Request(
            page_url,
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"},
        )
        try:
            with opener.open(request, timeout=timeout) as response:
                listing = response.read().decode("utf-8", "replace")
        except Exception:  # noqa: BLE001 - a listing that fails falls back to the range
            return None
        for image_hash, number in re.findall(item_re, listing):
            link = (
                image_template.replace("{host}", host)
                .replace("{gid}", gid).replace("{hash}", image_hash)
                .replace("{page}", number)
            )
            links[int(number)] = link
    if any(page not in links for page in pages):
        return None
    return [links[page] for page in pages]
