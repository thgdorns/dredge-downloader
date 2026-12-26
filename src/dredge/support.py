"""Strict-mode support checks for links entering the queue from the clipboard.

No engine is started here: the supported-site list is built from the engines'
local extractor listings (``config/supported-sites.txt``). A link is considered
supported when its host matches any of:

* ``config/supported-sites.txt`` (engine extractors and plain extractor names);
* ``config/generic-sites.txt`` (the hosts strict mode already allows through
  the generic yt-dlp tier);
* an explicit rule in ``config/sites.txt`` (including ``also=`` hosts);
* ``config/filehosts.txt`` or ``config/shorteners.txt``.

Entries with a dot match that domain and its subdomains. Entries without a dot
are engine extractor names and match a host label (``youtube`` matches
``youtube.com``).
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field

from . import records
from .archive import load_sets
from .config import Paths
from .destinations import load_domains
from .urls import Knowledge, host

_ARCHIVE_CACHE_LOCK = threading.RLock()
_ARCHIVE_CACHE: dict[str, object] = {"key": None, "seen": set()}
_ARCHIVE_WARMING = {"value": False}


def _stat_sig(path) -> tuple[int, int]:
    try:
        stat = path.stat()
    except OSError:
        return (0, 0)
    return (stat.st_size, stat.st_mtime_ns)


def _archive_cache_key(paths: Paths) -> tuple:
    return (
        str(paths.archive),
        _stat_sig(paths.archive),
        _stat_sig(paths.sites),
        _stat_sig(paths.mirrors),
    )


def archive_seen(paths: Paths, knowledge: Knowledge) -> set[str]:
    """The archive duplicate-key set, cached until the archive/config changes."""
    key = _archive_cache_key(paths)
    with _ARCHIVE_CACHE_LOCK:
        if _ARCHIVE_CACHE["key"] == key:
            return _ARCHIVE_CACHE["seen"]  # type: ignore[return-value]
        seen, _ = load_sets(paths.archive, knowledge)
        _ARCHIVE_CACHE["key"] = key
        _ARCHIVE_CACHE["seen"] = seen
        return seen


def start_archive_warm(paths: Paths) -> None:
    """Load the archive duplicate keys in the background if they are stale."""
    key = _archive_cache_key(paths)
    with _ARCHIVE_CACHE_LOCK:
        if _ARCHIVE_WARMING["value"] or _ARCHIVE_CACHE["key"] == key:
            return
        _ARCHIVE_WARMING["value"] = True

    def run() -> None:
        try:
            knowledge = Knowledge.load(paths.config)
            archive_seen(paths, knowledge)
        except Exception:  # noqa: BLE001, S110 - warming is best effort
            pass
        finally:
            with _ARCHIVE_CACHE_LOCK:
                _ARCHIVE_WARMING["value"] = False

    threading.Thread(target=run, daemon=True, name="archive-warm").start()


def host_matches(hostname: str, entries: tuple[str, ...]) -> bool:
    """True when ``hostname`` matches one of the configured entries."""
    h = (hostname or "").strip().lower().removeprefix("www.")
    if not h:
        return False
    labels = set(h.split("."))
    for raw in entries:
        entry = raw.strip().lower().removeprefix("www.")
        if not entry:
            continue
        if "." in entry:
            if h == entry or h.endswith("." + entry):
                return True
        elif entry in labels:
            return True
    return False


@dataclass(frozen=True)
class Support:
    """A loaded support filter: one config read per clipboard batch."""

    knowledge: Knowledge
    domains: tuple[str, ...]

    @classmethod
    def load(cls, paths: Paths, knowledge: Knowledge | None = None) -> Support:
        if knowledge is None:
            knowledge = Knowledge.load(paths.config)
        found: list[str] = []
        for path in (
            paths.supported_sites,
            paths.generic_sites,
            paths.filehosts,
            paths.shorteners,
        ):
            found.extend(load_domains(path))
        return cls(knowledge=knowledge, domains=tuple(dict.fromkeys(found)))

    def supports(self, url: str) -> bool:
        """True when the URL's host is known to a rule, engine or allowlist."""
        if not url:
            return False
        if self.knowledge.rule(url):
            return True
        candidates = [host(url)]
        rewritten = self.knowledge.dl_url(url)
        if rewritten and rewritten != url:
            candidates.append(host(rewritten))
        return any(
            host_matches(candidate, self.domains)
            for candidate in candidates
            if candidate
        )


@dataclass(frozen=True)
class KnownLinks:
    """Canonical duplicate sets from the queue and the known-bad/parked lists.

    ``downloads.tsv`` is only read when ``include_archive=True``: loading it
    takes several seconds, so it is loaded only when the user enabled duplicate
    checking for clipboard queueing.
    """

    knowledge: Knowledge
    queued: set[str]
    failed: set[str]
    parked: set[str]
    downloaded: set[str] = field(default_factory=set)

    @classmethod
    def load(
        cls, paths: Paths, knowledge: Knowledge | None = None, *,
        include_archive: bool = False,
    ) -> KnownLinks:
        if knowledge is None:
            knowledge = Knowledge.load(paths.config)
        queued = records.keyed_set(records.read_lines(paths.queue), knowledge)
        failed = records.keyed_set(records.read_lines(paths.fail), knowledge)
        failed |= records.keyed_set(records.read_lines(paths.offline), knowledge)
        parked = records.keyed_set(records.read_lines(paths.skip), knowledge)
        downloaded: set[str] = set()
        if include_archive:
            downloaded = archive_seen(paths, knowledge)
        return cls(
            knowledge=knowledge, queued=queued, failed=failed, parked=parked,
            downloaded=downloaded,
        )

    def status(self, url: str) -> str:
        """``already queued`` / ``already downloaded`` / ``known failed`` /
        ``parked`` / ``""``."""
        keys = records.line_keys(url, self.knowledge)
        if keys & self.queued:
            return "already queued"
        if keys & self.downloaded:
            return "already downloaded"
        if keys & self.failed:
            return "known failed"
        if keys & self.parked:
            return "parked"
        return ""
