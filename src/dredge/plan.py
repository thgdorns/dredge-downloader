"""The queue filter: what actually gets downloaded from a queue file.

This is the decision the legacy script made inline at the head of every pass,
extracted so it can be tested and so both implementations can be compared on
the same input.
"""

from __future__ import annotations

import re
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path

from .destinations import destination_for
from .urls import Knowledge

_HTTP = re.compile(r"(?i)^https?://")
_UNUSABLE = re.compile(r"[<>\s]")


@dataclass
class Plan:
    urls: list[str] = field(default_factory=list)
    downloaded: int = 0
    marked_skip: int = 0
    failed_skip: int = 0
    duplicates: int = 0
    unusable: int = 0
    # (URL, reason) for every queued line this pass removes.
    dropped: list[tuple[str, str]] = field(default_factory=list)

    @property
    def skipped(self) -> int:
        return (
            self.downloaded + self.marked_skip + self.failed_skip
            + self.duplicates + self.unusable
        )

    def summary(self) -> str:
        """The ``skipped: ...`` line the legacy console prints."""
        parts: list[str] = []
        if self.downloaded:
            parts.append(f"{self.downloaded} already downloaded")
        if self.marked_skip:
            parts.append(f"{self.marked_skip} in later.txt (parked)")
        if self.failed_skip:
            parts.append(f"{self.failed_skip} known-failed (-RetryFailed retries them)")
        if self.duplicates:
            parts.append(f"{self.duplicates} duplicate line(s) dropped")
        if self.unusable:
            parts.append(f"{self.unusable} unusable line(s) dropped")
        return "skipped: " + ", ".join(parts) + "." if parts else ""


def split_line(line: str) -> tuple[str, str]:
    """``(url, destination)`` from one queue/clipboard line.

    A line is ``URL`` or ``URL<TAB>destination``. The destination is either an
    absolute folder (the files go there) or a plain name (a folder with that
    name is created inside the destination root).
    """
    url, _, spec = line.partition("\t")
    return url.strip(), spec.strip()


def with_spec(url: str, spec: str) -> str:
    """The queue line for ``url``, keeping ``spec`` when there is one."""
    return f"{url}\t{spec}" if spec else url


def build_plan(
    urls: list[str],
    *,
    seen: set[str],
    failed: set[str],
    skip_always: set[str],
    knowledge: Knowledge,
    archive_check: bool = True,
    retry_failed: bool = False,
    failed_specs: dict[str, str] | None = None,
    dedupe: bool = True,
) -> Plan:
    """Drop unusable, downloaded, skipped, known-failed and duplicate lines.

    Order is preserved. ``archive_check=False`` (menu 1 -> 1) ignores every
    record: nothing is skipped, and the caller is expected to tell the engines
    to ignore their own archives as well. ``dedupe=False`` leaves duplicate
    queue lines and links already recorded in downloads.tsv alone (the pass
    start no longer checks for duplicates; that happens when queueing or from
    the panel's remove-duplicates button).
    """
    plan = Plan()
    unique: set[str] = set()
    # The same post can be queued under two shapes (`/artworks/<id>` and
    # `/en/artworks/<id>`); canon keeps the language prefix, so only the site
    # id says they are one download.
    idents: set[str] = set()
    # Lines that survived every record/duplicate check. The page-vs-post pass
    # below runs on these, not on the raw queue, so a parked or recorded post
    # never hides a page that is queued on its own.
    kept: list[tuple[str, tuple[str, ...], tuple[str, ...]]] = []
    kept_by_key: dict[str, int] = {}
    kept_by_ident: dict[str, int] = {}

    def keep_spec(keys: tuple[str, ...], spec: str, ident: str = "") -> None:
        """A destination on a duplicate upgrades the plain line already kept.

        The same URL can sit in the queue twice: a plain copy (a copied link)
        and a copy with its author folder. Whichever arrives first used to
        decide the download; now a later destination wins over an empty one,
        so the download cannot silently lose the folder.
        """
        if not spec:
            return
        index = next((kept_by_key[key] for key in keys if key in kept_by_key), None)
        if index is None and ident:
            index = kept_by_ident.get(ident)
        if index is None:
            return
        line, old_keys, bases = kept[index]
        old_url, old_spec = split_line(line)
        if not old_spec:
            kept[index] = (with_spec(old_url, spec), old_keys, bases)

    for raw in urls:
        url, spec = split_line(raw)
        if not url or url.startswith("#"):
            continue
        if not _HTTP.match(url) or _UNUSABLE.search(url):
            plan.unusable += 1
            plan.dropped.append((url or raw.strip(), "not a usable http(s) URL"))
            continue
        parts = urllib.parse.urlsplit(url)
        if parts.path in ("", "/") and not parts.query and not parts.fragment:
            # A bare host is a site's front page, not a download: the engines
            # treat it as a feed/playlist and pull everything listed there (a
            # stray "youtu.be" line queued the whole home page). A fragment
            # (mega.nz/#!KEY) or a query (?p=123) can still carry the identity.
            plan.unusable += 1
            plan.dropped.append((url, "bare host / front page"))
            continue
        keys = knowledge.keys(url)
        if not keys:
            plan.dropped.append((url, "URL not recognized"))
            continue
        ident = knowledge.seen_id(keys[0])
        failed_match = (
            url in failed
            or any(key in failed for key in keys)
            or bool(ident and ident in failed)
        )
        recorded = (
            url in seen
            or any(key in seen for key in keys)
            or bool(ident and ident in seen)
        )
        skipped_match = (
            url in skip_always
            or any(key in skip_always for key in keys)
            or bool(ident and ident in skip_always)
        )
        expandable = knowledge.expandable(url)
        # A post recorded AND failed/parked is incomplete: some attachments were
        # saved (the row) and the rest is waiting in fail.txt / later.txt.
        # Retrying it with skip=true fetches only the missing files, so it must
        # not be dropped as downloaded.
        partial = recorded and (failed_match or skipped_match)
        if failed_match and not spec and failed_specs:
            # A copied URL retries the failed post with no destination; the
            # fail line still knows the author folder, so keep it. An explicit
            # destination on the queue line always wins.
            for key in (url, *keys, ident):
                if key and key in failed_specs:
                    spec = failed_specs[key]
                    break
        # An expandable creator/listing URL is always re-listed: it stages new
        # and parked posts and skips the complete post rows itself. An old
        # aggregate row for the creator URL must not stop that update.
        if dedupe and archive_check and not partial and not expandable and recorded:
            plan.downloaded += 1
            plan.dropped.append((url, "already downloaded"))
            continue
        if archive_check and skipped_match and not partial:
            plan.marked_skip += 1
            plan.dropped.append((url, "parked in later.txt"))
            continue
        if archive_check and not retry_failed and not partial and failed_match:
            plan.failed_skip += 1
            plan.dropped.append((url, "known failed (Retry failed retries it)"))
            continue
        if dedupe and any(key in unique for key in keys):
            keep_spec(keys, spec, ident)
            plan.duplicates += 1
            plan.dropped.append((url, "duplicate queue line"))
            continue
        if dedupe and ident and ident in idents:
            keep_spec(keys, spec, ident)
            plan.duplicates += 1
            plan.dropped.append((url, "duplicate queue line"))
            continue
        if dedupe:
            unique.update(keys)
            if ident:
                idents.add(ident)
        index = len(kept)
        kept.append((with_spec(url, spec), keys, knowledge.whole_post_keys(url)))
        if dedupe:
            for key in keys:
                kept_by_key.setdefault(key, index)
            if ident:
                kept_by_ident.setdefault(ident, index)

    if not dedupe:
        plan.urls.extend(line for line, _, _ in kept)
        return plan

    # A whole post queued in this same plan fetches every attachment, so a page
    # link of that post is the same download. A recorded whole-post row is not
    # enough (it can be partial), which is why this looks only at ``kept``.
    whole_posts = {
        base
        for _, keys, bases in kept
        if bases and set(bases) == set(keys)
        for base in bases
    }
    for line, keys, bases in kept:
        if (
            bases
            and set(bases) != set(keys)
            and any(base in whole_posts for base in bases)
        ):
            plan.duplicates += 1
            plan.dropped.append(
                (split_line(line)[0], "duplicate of a whole-post link")
            )
            continue
        plan.urls.append(line)
    return plan


def prefilter_duplicates(
    urls: list[str], knowledge: Knowledge
) -> tuple[list[str], list[tuple[str, str]]]:
    """Drop duplicate queue lines before the archive is loaded.

    Uses the same canonical keys and site ids as :func:`build_plan`, including
    a later destination upgrading an earlier plain copy. Only duplicates are
    handled here; every other check stays in ``build_plan`` so its drop reasons
    and partial-record rules are unchanged. Running this first lets the queue
    rewrite remove a duplicate while the large archive is still loading.
    """
    unique: set[str] = set()
    idents: set[str] = set()
    kept: list[str] = []
    kept_by_key: dict[str, int] = {}
    kept_by_ident: dict[str, int] = {}
    dropped: list[tuple[str, str]] = []

    def keep_spec(keys: tuple[str, ...], spec: str, ident: str) -> None:
        if not spec:
            return
        index = next((kept_by_key[key] for key in keys if key in kept_by_key), None)
        if index is None and ident:
            index = kept_by_ident.get(ident)
        if index is None:
            return
        old_url, old_spec = split_line(kept[index])
        if not old_spec:
            kept[index] = with_spec(old_url, spec)

    for raw in urls:
        url, spec = split_line(raw)
        if not url or url.startswith("#"):
            continue
        if not _HTTP.match(url) or _UNUSABLE.search(url):
            kept.append(raw)
            continue
        parts = urllib.parse.urlsplit(url)
        if parts.path in ("", "/") and not parts.query and not parts.fragment:
            kept.append(raw)
            continue
        keys = knowledge.keys(url)
        if not keys:
            kept.append(raw)
            continue
        ident = knowledge.seen_id(keys[0])
        if any(key in unique for key in keys) or (ident and ident in idents):
            keep_spec(keys, spec, ident)
            dropped.append((url, "duplicate queue line"))
            continue
        unique.update(keys)
        if ident:
            idents.add(ident)
        index = len(kept)
        kept.append(with_spec(url, spec))
        for key in keys:
            kept_by_key.setdefault(key, index)
        if ident:
            kept_by_ident.setdefault(ident, index)
    return kept, dropped


def order_by_destination(
    urls: list[str],
    *,
    settings,
    knowledge,
) -> tuple[list[str], int, int]:
    """Default-destination links first; returns ``(ordered, primary, secondary)``.

    They are the bulk of a queue and land in per-creator folders, so they must
    not wait behind a long tail of links going to another root.
    """
    primary: list[str] = []
    secondary: list[str] = []
    for line in urls:
        url, _ = split_line(line)
        target = destination_for(url, knowledge, settings)
        if target.name == settings.default_dest:
            primary.append(line)
        else:
            secondary.append(line)
    return primary + secondary, len(primary), len(secondary)


def read_queue(path: str | Path) -> list[str]:
    p = Path(path)
    if not p.exists():
        return []
    out: list[str] = []
    for line in p.read_text(encoding="utf-8-sig", errors="replace").splitlines():
        text = line.strip().lstrip("\ufeff").strip()
        if text and not text.startswith("#"):
            out.append(text)
    return out
