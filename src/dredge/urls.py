"""URL canonicalisation and identity helpers.

Ported from the PowerShell implementation. Pure functions plus a ``Knowledge``
object that carries the ``sites.txt`` / ``mirrors.txt`` rules; nothing here
names a site.
"""

from __future__ import annotations

import http.cookiejar
import re
import urllib.error
import urllib.request
from dataclasses import dataclass, field, fields
from functools import lru_cache
from pathlib import Path
from urllib.parse import unquote, urlsplit

from .sites import MirrorTable, SiteRule, load_global_rule, load_mirrors, load_rules

# Query arguments that never identify an item. ``sites.txt`` overrides this with
# its ``*`` line; the default is the legacy value so a missing config still
# canonicalises the same way.
DEFAULT_STRIP = re.compile(
    r"^(utm_.*|gclid|fbclid|igshid|msclkid|ad_sub|subid\d*|campaign_id|campaign|"
    r"reff|ref_src|site_id|trx|promo|aff|usp|is_from_webapp|feature|ref|ch|t|"
    r"time_continue|timestamp)$",
    re.IGNORECASE,
)
DEFAULT_DLSTRIP = re.compile(
    r"^(utm_.*|gclid|fbclid|igshid|msclkid|ad_sub|subid\d*|campaign_id|campaign|"
    r"reff|ref_src|site_id|trx|promo|aff)$",
    re.IGNORECASE,
)
DEFAULT_KEEPFRAG = re.compile(r"^(file|item)=|/file/|^!", re.IGNORECASE)

_SCHEME = re.compile(r"^[a-z][a-z0-9+.-]*://", re.IGNORECASE)
_HTTP = re.compile(r"^https?://", re.IGNORECASE)
_EXT_TAIL = re.compile(r"\.[A-Za-z0-9]{1,8}$")


def _strip_scheme(url: str) -> str:
    return _HTTP.sub("", url.strip())


def host(url: str) -> str:
    """Lowercase host without port, userinfo or a leading ``www.``; ``""`` if unparsable."""
    u = url.strip()
    if not u:
        return ""
    if "://" not in u:
        u = "http://" + u
    try:
        name = urlsplit(u).hostname or ""
    except ValueError:
        return ""
    return name.lower().removeprefix("www.")


_BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)


def is_shortener(url: str, hosts: tuple[str, ...]) -> bool:
    """True when the URL's host is in the configured shortener list."""
    h = host(url)
    return bool(h) and any(h == d or h.endswith("." + d) for d in hosts)


def resolve_short_url(
    url: str,
    hosts: tuple[str, ...],
    *,
    timeout: float = 10.0,
    opener=None,
) -> str:
    """Follow a shortener's HTTP redirects and return the final URL.

    Only hosts in ``hosts`` are touched, so a normal link costs nothing. HEAD is
    tried first (no body); some servers refuse it, so a ranged GET is the
    fallback. Any failure returns the original URL, leaving the normal tier
    chain to decide what to do.
    """
    if not hosts or not is_shortener(url, hosts):
        return url
    if not url.lower().startswith(("http://", "https://")):
        return url
    if opener is None:
        # A cookie jar matches requests.Session: some shorteners set a consent
        # cookie on the first hop and expect it back on the redirect.
        opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())
        ).open
    open_url = opener
    headers = {"User-Agent": _BROWSER_UA, "Accept": "*/*"}
    attempts = (("HEAD", {}), ("GET", {"Range": "bytes=0-0"}), ("GET", {}))
    for method, extra in attempts:
        request = urllib.request.Request(
            url, headers={**headers, **extra}, method=method
        )
        try:
            with open_url(request, timeout=timeout) as response:
                final = response.geturl()
        except urllib.error.HTTPError as exc:
            # requests does not raise on 4xx: the final URL is still the answer,
            # so the engine can classify the target instead of the shortener.
            final = exc.geturl()
            if final and final != url and final.lower().startswith(
                ("http://", "https://")
            ):
                return final
            continue
        except (urllib.error.URLError, OSError, ValueError):
            continue
        if final and final != url and final.lower().startswith(("http://", "https://")):
            return final
    return url


def _bare(hostname: str, mirrors: MirrorTable | None) -> str:
    h = hostname.lower().removeprefix("www.")
    if mirrors:
        h = mirrors.lang_host(h)
        h = mirrors.aliases.get(h, h)
    return h


def _has_token(rest: str) -> bool:
    for seg in rest.split("/"):
        if not seg:
            continue
        core = _EXT_TAIL.sub("", seg)
        alnum = re.sub(r"[^0-9A-Za-z]", "", core)
        if len(alnum) >= 8 and re.search(r"[0-9]", alnum):
            return True
    return False


def _query_key(param: str) -> str:
    return param.split("=", 1)[0].lower()


def canon(
    url: str,
    *,
    strip: re.Pattern[str] | None = None,
    keepfrag: re.Pattern[str] | None = None,
    key_param: str = "",
    mirrors: MirrorTable | None = None,
) -> str:
    """Canonical form stored in the archive and used for duplicate checks.

    Removes the scheme, a leading ``www.``, a trailing slash and tracking
    arguments. The path keeps its case: many sites use case-sensitive ids.
    A path that carries an identity token (8+ alphanumerics including a digit)
    drops the query entirely; otherwise the query is kept minus tracking
    arguments, or only the site's ``key=`` argument when it has one.
    """
    if not url:
        return ""
    strip_re = strip or DEFAULT_STRIP
    keep_re = keepfrag or DEFAULT_KEEPFRAG
    u = _strip_scheme(url)

    # fragment first, then query, then host/path: a pathless URL
    # (gofile.io/?c=..., mega.nz/#!KEY) would otherwise glue the query or
    # fragment onto the host and get lowercased on the next pass.
    frag = ""
    fi = u.find("#")
    if fi >= 0:
        frag = u[fi + 1:]
        u = u[:fi]
    keep_fragment = bool(frag and keep_re.search(frag))
    # A viewer page in the fragment (#ppixiv?page=5) selects one image of a post,
    # so it is part of what the link means: pages of one post are separate
    # downloads, not duplicates of each other. The same goes for e-hentai's
    # #?page=4,10-12: the *selection* is the link, so two different selections
    # must never collapse into one key (the second would look like a duplicate).
    page = None if keep_fragment else re.search(r"[?&]page=([0-9][0-9,-]*)", frag)

    query = ""
    qi = u.find("?")
    if qi >= 0:
        query = u[qi + 1:]
        u = u[:qi]

    if query:
        # ``?page=4`` means what ``#?page=4`` means: one page of a post is its
        # own download, so it belongs in the key. Taken out of the query here
        # and appended below, exactly like the fragment form.
        kept: list[str] = []
        for part in query.split("&"):
            key, _, value = part.partition("=")
            if key == "page" and re.fullmatch(r"[0-9][0-9,-]*", value):
                if page is None:
                    page = re.match(r"([0-9][0-9,-]*)", value)
                continue
            kept.append(part)
        query = "&".join(kept)

    slash = u.find("/")
    if slash < 0:
        slash = len(u)
    h = _bare(u[:slash], mirrors)
    rest = u[slash:]

    if _has_token(rest):
        query = ""
    elif query:
        has_key = bool(key_param) and any(
            _query_key(kv) == key_param for kv in query.split("&") if kv
        )
        keep: list[str] = []
        for kv in query.split("&"):
            if not kv:
                continue
            k = _query_key(kv)
            if strip_re.search(k):
                continue
            if has_key and k != key_param:
                continue
            keep.append(kv)
        query = "?" + "&".join(keep) if keep else ""

    if len(rest) > 1 and rest.endswith("/"):
        rest = rest[:-1]
    if rest == "/":
        rest = ""

    out = h + rest + query
    if page:
        out += ("&" if query else "?") + "page=" + _page_selection(page.group(1))
    if keep_fragment:
        out += "#" + frag
    return out


def _page_selection(text: str) -> str:
    """One spelling for a page list, so ``10,4`` and ``4,10`` are one link."""
    items = [item for item in text.split(",") if item]

    def first(item: str) -> int:
        head = item.split("-", 1)[0]
        return int(head) if head.isdigit() else 0

    return ",".join(dict.fromkeys(sorted(items, key=first)))


@lru_cache(maxsize=512)
def _id_pattern(rule_id: str) -> re.Pattern[str]:
    return re.compile(r"^(?:.*-)?(" + rule_id + r")$")


def seen_id(url: str, rule_id: str = "") -> str:
    """The site's item id extracted with a ``sites.txt`` rule (bare id).

    ``rule_id`` is a regex matched against one path segment, alone or trailing a
    slug (``/videos/<slug>-<id>``). Returns ``""`` when the rule does not match.
    """
    if not rule_id:
        return ""
    u = url.strip()
    if not _SCHEME.match(u):
        u = "http://" + u
    path = re.split(r"[?#]", u, maxsplit=1)[0]
    path = re.sub(r"^[a-z][a-z0-9+.-]*://[^/]*", "", path, flags=re.IGNORECASE)
    pattern = _id_pattern(rule_id)
    for segment in path.strip("/").split("/"):
        m = pattern.match(segment)
        if m:
            return m.group(1).lower()
    return ""


def apply_rewrite(url: str, rewrite: str) -> str:
    """Apply a rule's ``REGEX=>URL`` rewrite, ignoring a broken pattern."""
    if not url or not rewrite or "=>" not in rewrite:
        return url
    pattern, _, replacement = rewrite.partition("=>")
    try:
        return re.sub(pattern, replacement, url, count=1)
    except re.error:
        return url


def dl_url(url: str, *, strip: re.Pattern[str] | None = None,
           mirrors: MirrorTable | None = None, rewrite: str = "") -> str:
    """The URL actually handed to the engines.

    Same tracking-parameter idea as :func:`canon`, but the URL keeps its original
    shape (scheme, host case, query order) because it is used for downloading.
    Mirror and alias substitution happens first.
    """
    if not url:
        return ""
    u = apply_rewrite(url, rewrite)
    hs = u.find("://")
    if hs >= 0 and mirrors:
        after = u[hs + 3:]
        slash = after.find("/")
        host_part = after if slash < 0 else after[:slash]
        raw = host_part.lower().removeprefix("www.")
        orig = raw
        raw = mirrors.lang_host(raw)
        bare = mirrors.aliases.get(raw, raw)
        bare = mirrors.mirrors.get(bare, bare)
        if bare != orig:
            u = u[: hs + 3] + bare + ("" if slash < 0 else after[slash:])

    qi = u.find("?")
    if qi < 0:
        return u
    fi = u.find("#", qi)
    frag = ""
    if fi >= 0:
        frag = u[fi:]
        u = u[:fi]
    base = u[:qi]
    query = u[qi + 1:]
    strip_re = strip or DEFAULT_DLSTRIP
    keep = [kv for kv in query.split("&") if kv and not strip_re.search(_query_key(kv))]
    return base + ("?" + "&".join(keep) if keep else "") + frag


@dataclass(frozen=True)
class Playlist:
    host: str
    service: str
    user: str
    rule: SiteRule


@dataclass(frozen=True)
class Knowledge:
    """Every site rule the run needs, loaded once."""

    rules: dict[str, SiteRule]
    global_rule: SiteRule
    mirrors: MirrorTable
    # host -> rule, including `also=` aliases; built in __post_init__
    _index: dict[str, SiteRule] = field(default_factory=dict, repr=False, compare=False)

    def __post_init__(self) -> None:
        index: dict[str, SiteRule] = {}
        for key, rule in self.rules.items():
            index.setdefault(key, rule)
            for alias in rule.also:
                index.setdefault(alias, rule)
        object.__setattr__(self, "_index", index)

    @classmethod
    def load(cls, config_dir: str | Path) -> Knowledge:
        config = Path(config_dir)
        return cls(
            rules=load_rules(config / "sites.txt"),
            global_rule=load_global_rule(config / "sites.txt"),
            mirrors=load_mirrors(config / "mirrors.txt"),
        )

    def reload(self, config_dir: str | Path) -> bool:
        """Re-read sites.txt and mirrors.txt into this object.

        Mutates in place so the loop, menu and panel keep the same reference.
        Returns False and leaves the old rules untouched when a file cannot be
        read, so an edit in progress cannot end the run.
        """
        try:
            fresh = Knowledge.load(config_dir)
        except Exception:  # noqa: BLE001 - a bad edit must not end the run
            return False
        for info in fields(self):
            object.__setattr__(self, info.name, getattr(fresh, info.name))
        return True

    @property
    def strip(self) -> re.Pattern[str]:
        if self.global_rule.strip:
            try:
                return re.compile(self.global_rule.strip, re.IGNORECASE)
            except re.error:
                pass
        return DEFAULT_STRIP

    @property
    def dlstrip(self) -> re.Pattern[str]:
        if self.global_rule.dlstrip:
            try:
                return re.compile(self.global_rule.dlstrip, re.IGNORECASE)
            except re.error:
                pass
        return DEFAULT_DLSTRIP

    @property
    def keepfrag(self) -> re.Pattern[str]:
        if self.global_rule.keepfrag:
            try:
                return re.compile(self.global_rule.keepfrag, re.IGNORECASE)
            except re.error:
                pass
        return DEFAULT_KEEPFRAG

    def rule(self, url: str) -> SiteRule | None:
        """Rule for a URL (or a bare host); subdomains match, most specific wins."""
        h = host(url)
        if not h:
            return None
        return self.rule_for_host(h)

    def rule_for_host(self, hostname: str) -> SiteRule | None:
        """Rule for a host: walk the labels from the full host upwards."""
        if not hostname:
            return None
        parts = hostname.lower().removeprefix("www.").split(".")
        for index in range(len(parts)):
            rule = self._index.get(".".join(parts[index:]))
            if rule is not None:
                return rule
        return None

    def canon(self, url: str) -> str:
        rule = self.rule(url)
        if rule and rule.rewrite:
            # A rule that rewrites the URL also decides what the link *means*: a
            # pixiv profile link carrying illust_id= is that artwork, not the
            # user page, so identity must follow the rewrite too.
            url = apply_rewrite(url, rule.rewrite)
        return canon(
            url,
            strip=self.strip,
            keepfrag=self.keepfrag,
            key_param=rule.key if rule else "",
            mirrors=self.mirrors,
        )

    def archive_url(self, url: str) -> str:
        """The URL stored in ``downloads.tsv``.

        ``canon`` is the duplicate key and drops fragments, but a link's
        fragment can be part of the download itself (MEGA's decryption passkey).
        A rule with ``fragment=keep`` says so, and the stored row then keeps it
        so the row can still be opened or retried later. The keyless canon is
        still what :meth:`keys` and ``load_sets`` use for duplicate checks.
        """
        value = self.canon(url)
        if not url or "#" in value:
            return value
        rule = self.rule(url)
        if not rule or rule.extra.get("fragment", "").lower() != "keep":
            return value
        candidate = url.strip()
        if not _SCHEME.match(candidate):
            candidate = "http://" + candidate
        try:
            fragment = urlsplit(candidate).fragment
        except ValueError:
            return value
        if not fragment:
            return value
        return f"{value}#{fragment}"

    def quota_host(self, url: str) -> str:
        """``host()``, with every domain of one site rule folded into one name.

        ``also=`` means "this same site", so its domains share one lane cap and
        one quota window too: a 429 on e-hentai.org parks the exhentai.org links
        as well, because the account and the ban are the same.
        """
        rule = self.rule(url)
        return rule.host if rule and rule.host else host(url)

    def seen_id(self, url: str) -> str:
        """Auxiliary archive key (``id:<host>:<id>``) or ``""``.

        A viewer page (``…#ppixiv?page=5``) is appended as ``#p5``: one image of a
        post is its own download, so two pages must not look like duplicates.
        """
        rule = self.rule(url)
        if not rule or not rule.id:
            return ""
        if rule.rewrite:
            url = apply_rewrite(url, rule.rewrite)
        value = seen_id(url, rule.id)
        if not value:
            return ""
        page = re.search(r"[?#&]page=(\d+)", url)
        suffix = f"#p{page.group(1)}" if page else ""
        return f"id:{rule.key or rule.host}:{value}{suffix}"

    def keys(self, url: str) -> tuple[str, ...]:
        """Canonical duplicate keys: the URL and the host it is mirrored to.

        A plain ``mirrors.txt`` entry rewrites the URL for downloading but keeps
        the queued shape in the archive. Adding the mirror target as a second
        key makes the kemono/pawchive twins the same download without changing
        what the TSV row shows. This works on scheme-less archive keys too.
        """
        canonical = self.canon(url)
        if not canonical:
            return ()
        hostname, sep, rest = canonical.partition("/")
        target = self.mirrors.mirrors.get(hostname, hostname)
        mirrored = target + (sep + rest if sep else "")
        return tuple(dict.fromkeys(k for k in (canonical, mirrored) if k))

    def whole_post_keys(self, url: str) -> tuple[str, ...]:
        """Canonical keys of the whole post, without the page selection.

        Only rules with ``playlist=user`` and no default ``page`` qualify: there
        a bare post URL downloads every attachment, so a ``#?page=N`` link is a
        subset of the same download. Pixiv's bare link means page 1, and
        e-hentai's page list is part of the link's identity, so they return an
        empty tuple and keep their page-level plans.
        """
        rule = self.rule(url)
        if not rule or rule.playlist != "user" or rule.page:
            return ()
        bases: list[str] = []
        for key in self.keys(url):
            base = re.sub(r"[?&]page=[0-9][0-9,-]*$", "", key)
            if base and base not in bases:
                bases.append(base)
        return tuple(bases)

    def expandable(self, url: str) -> bool:
        """Whether this rule expands the URL's path into per-item URLs."""
        rule = self.rule(url)
        if not rule:
            return False
        path = urlsplit(url).path
        for pattern in (rule.expand, rule.list):
            if not pattern:
                continue
            try:
                if re.search(pattern, path):
                    return True
            except re.error:
                continue
        return False

    def dl_url(self, url: str) -> str:
        rule = self.rule(url)
        return dl_url(
            url, strip=self.dlstrip, mirrors=self.mirrors,
            rewrite=rule.rewrite if rule else "",
        )

    def playlist(self, url: str) -> Playlist | None:
        """A creator/user page: one URL that expands into many posts."""
        if not url:
            return None
        u = url if _SCHEME.match(url) else "http://" + url
        rule = self.rule(u)
        if not rule or not rule.playlist or not rule.postid or not rule.posturl:
            return None
        m = re.match(
            r"(?i)^(?:https?://)?(?:www\.)?([^/]+\.[^/]+)/([^/]+)/"
            + re.escape(rule.playlist)
            + r"/([^/?#]+)/?(?:[?#].*)?$",
            u.strip(),
        )
        if not m:
            return None
        return Playlist(
            host=m.group(1).lower(),
            service=m.group(2).lower(),
            user=unquote(m.group(3)),
            rule=rule,
        )
