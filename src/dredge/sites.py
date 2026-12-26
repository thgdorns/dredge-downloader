"""Parser for ``config/sites.txt`` and ``config/mirrors.txt``.

The files are the project's site knowledge: one line per host, keys documented
in the example file. Nothing in the code names a site. The parser is deliberately
tolerant: unknown keys are kept in ``extra`` so an older binary never rejects a
newer config.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

_SIZE = re.compile(r"^(\d+)([KMG]?)$", re.IGNORECASE)

# Values that are comma-separated lists of hosts / options.
_LISTS = ("also", "probe", "cookiedrop")
# Values kept verbatim (case matters: gdl= options and URL templates).
_SCALARS = (
    "id", "tpl", "folder", "engine", "author", "postid", "posturl", "itemurl", "playlist",
    "strip", "dlstrip", "keepfrag", "list", "key", "dest", "rewrite", "oauth",
    "page", "offline", "locked", "expand", "pageurl", "itemlink", "retryfilter",
    "profileurl", "profilekey", "listurl", "listkey", "idkey", "apiheaders",
)


@dataclass
class SiteRule:
    host: str = ""
    keep: int = 0                 # 0 = all
    min_size: int = 0             # bytes
    id: str = ""
    also: tuple[str, ...] = ()
    serial: bool = False
    lanes: int = 0                # cap when serial: 1 unless "serial=N" says more
    native: bool = False
    ipv4: bool = False            # gallery-dl -4: its AAAA answer black-holes
    probe: tuple[str, ...] = ()
    gdl: tuple[str, ...] = ()
    yt: tuple[str, ...] = ()      # extra yt-dlp arguments for this host
    key: str = ""
    playlist: str = ""
    postid: str = ""
    posturl: str = ""
    itemurl: str = ""
    list: str = ""                # regex: this host's URLs yt-dlp can list flat
    tpl: str = ""
    folder: str = ""
    engine: str = ""
    author: str = ""              # "yt-dlp": creator folder from its uploader name
    dest: str = ""                # named destination for this host (dredge.conf)
    oauth: str = ""               # gallery-dl site needing a token ("pixiv")
    page: str = ""                # a link without a page means this one ("1")
    rewrite: str = ""             # REGEX=>URL applied to the URL before the engines
    offline: str = ""             # engine output matching this is a dead item
    locked: str = ""              # engine output matching this is content locked for now
    expand: str = ""              # regex: URL path expanded into per-item pages
    pageurl: str = ""             # paginated HTML listing template; {host} {id} {page}
    itemlink: str = ""            # regex over a listing page; group 1 is the item id
    profileurl: str = ""          # JSON profile template; {host} {user}
    profilekey: str = ""          # dotted JSON path in the profile to the user id
    listurl: str = ""             # paginated JSON listing template; {host} {user} {id} {page}
    listkey: str = ""             # dotted JSON path in the listing response to the items
    idkey: str = ""               # key on each item holding its id (default "id")
    apiheaders: str = ""          # extra request headers: Name:Value, comma separated
    retryfilter: str = ""         # post_file: retry filter skips recorded {post_id}_{file_id}
    cookiedrop: tuple[str, ...] = ()
    strip: str = ""
    dlstrip: str = ""
    keepfrag: str = ""
    extra: dict[str, str] = field(default_factory=dict)

    def matches(self, hostname: str) -> bool:
        h = hostname.lower().removeprefix("www.")
        if h == self.host or h.endswith("." + self.host):
            return True
        return any(h == a or h.endswith("." + a) for a in self.also)


def _size(value: str) -> int:
    m = _SIZE.match(value)
    if not m:
        return 0
    n = int(m.group(1))
    return n * {"": 1, "K": 1024, "M": 1024**2, "G": 1024**3}[m.group(2).upper()]


def _hosts(value: str) -> tuple[str, ...]:
    return tuple(v.strip().lower().removeprefix("www.") for v in value.split(",") if v.strip())


def parse_rule(line: str) -> SiteRule | None:
    """Parse one line; ``None`` for blank/comment lines."""
    text = line
    # a description starts at a " #" that follows whitespace, so a value may
    # itself contain a '#' (folder=[^/?#]+ is a real rule)
    cut = text.find(" #")
    if cut >= 0:
        text = text[:cut]
    text = text.strip()
    if not text or text.startswith("#"):
        return None
    parts = text.split()
    host = parts[0].lower().removeprefix("www.")
    rule = SiteRule(host=host)
    for token in parts[1:]:
        if token == "serial":
            rule.serial = True
            continue
        if token.startswith("serial="):
            # A host that tolerates a few parallel connections but not a flood:
            # same cap for every lane, just a higher one than plain "serial".
            rule.serial = True
            rule.lanes = max(1, _size_or_int(token.partition("=")[2]))
            continue
        if token == "description":
            # The description rule was abandoned: gallery-dl writes its default
            # per-file JSON, and the sidecar scan reads it for links. Ignore the
            # old token so an older sites.txt does not silently fail to parse.
            continue
        if token == "native":
            rule.native = True
            continue
        if token == "ipv4":
            # The host publishes AAAA records that never answer here, and
            # gallery-dl waits out the full timeout on each before IPv4.
            rule.ipv4 = True
            continue
        key, sep, value = token.partition("=")
        if not sep:
            rule.extra[token] = ""
            continue
        if key == "keep":
            rule.keep = 0 if value == "all" else _size_or_int(value)
        elif key == "min":
            rule.min_size = _size(value)
        elif key in _LISTS:
            setattr(rule, key, _hosts(value) if key != "cookiedrop" else tuple(
                v.strip() for v in value.split(",") if v.strip()
            ))
        elif key == "gdl":
            rule.gdl = tuple(v.strip() for v in value.split(",") if v.strip())
        elif key == "yt":
            rule.yt = tuple(v.strip() for v in value.split(",") if v.strip())
        elif key in _SCALARS:
            setattr(rule, key, value.lower() if key in ("engine", "key", "dest", "author") else value)
        else:
            rule.extra[key] = value
    return rule


def _size_or_int(value: str) -> int:
    try:
        return int(value)
    except ValueError:
        return 0


def load_rules(path: str | Path) -> dict[str, SiteRule]:
    rules: dict[str, SiteRule] = {}
    p = Path(path)
    if not p.exists():
        return rules
    for line in p.read_text(encoding="utf-8-sig", errors="replace").splitlines():
        rule = parse_rule(line)
        if rule and rule.host != "*":
            rules[rule.host] = rule
    return rules


def load_global_rule(path: str | Path) -> SiteRule:
    """The ``*`` line: strip/dlstrip/keepfrag rules that apply everywhere."""
    p = Path(path)
    if p.exists():
        for line in p.read_text(encoding="utf-8-sig", errors="replace").splitlines():
            rule = parse_rule(line)
            if rule and rule.host == "*":
                return rule
    return SiteRule(host="*")


def save_site_destination(
    path: str | Path, host: str, dest_name: str, *, create: bool = False,
) -> bool:
    """Set ``dest=NAME`` on one host's ``sites.txt`` line; return True if changed.

    ``default`` (or an empty name) removes the ``dest=`` token, since a rule
    without one already goes to the default destination. Inline ``#`` comments
    and the rest of the rule are preserved. With ``create=True`` a missing host
    appends a new rule line.
    """
    normalized = host.strip().lower().removeprefix("www.")
    dest = dest_name.strip().lower()
    if not normalized or " " in normalized or "/" in normalized:
        raise ValueError("invalid site host")
    if dest and dest != "default" and not re.fullmatch(r"[a-z0-9][a-z0-9._-]*", dest):
        raise ValueError("invalid destination name")
    p = Path(path)
    try:
        raw = p.read_bytes()
    except OSError:
        raw = b""
    newline = "\r\n" if b"\r\n" in raw else "\n"
    text = raw.decode("utf-8-sig", errors="replace")
    lines = text.splitlines()
    found = False
    for index, line in enumerate(lines):
        rule = parse_rule(line)
        if rule is None or rule.host != normalized:
            continue
        found = True
        cut = line.find(" #")
        code = line[:cut] if cut >= 0 else line
        comment = line[cut:] if cut >= 0 else ""
        tokens = code.split()
        if not tokens:
            break
        rest = [tok for tok in tokens[1:] if not tok.startswith("dest=")]
        if dest and dest != "default":
            rest.append(f"dest={dest}")
        replacement = " ".join([tokens[0], *rest]) + comment
        if replacement == line:
            return False
        lines[index] = replacement
        body = newline.join(lines) + (newline if lines else "")
        try:
            p.write_text(body, encoding="utf-8", newline="")
        except OSError:
            return False
        return True
    if not found and create:
        new_rule = normalized if dest in ("", "default") else f"{normalized} dest={dest}"
        lines.append(new_rule)
        body = newline.join(lines) + (newline if lines else "")
        try:
            p.write_text(body, encoding="utf-8", newline="")
        except OSError:
            return False
        return True
    return False


def find_rule(rules: dict[str, SiteRule], hostname: str) -> SiteRule | None:
    """Most specific match wins (``ecchi.iwara.tv`` over ``iwara.tv``)."""
    best: SiteRule | None = None
    best_len = -1
    for key, rule in rules.items():
        if rule.matches(hostname) and len(key) > best_len:
            best, best_len = rule, len(key)
    return best


@dataclass(frozen=True)
class MirrorTable:
    """Host substitutions from ``config/mirrors.txt``.

    ``mirrors``: fetch the same path from a working host (kemono -> pawchive).
    ``aliases``: the same site under another name; also the same download.
    ``lang``:    bare domains whose two-letter subdomains are the same site.
    """

    mirrors: dict[str, str] = field(default_factory=dict)
    aliases: dict[str, str] = field(default_factory=dict)
    lang: tuple[str, ...] = ()

    def lang_host(self, hostname: str) -> str:
        h = hostname.lower()
        bits = h.split(".")
        if len(bits) < 3 or len(bits[0]) != 2:
            return h
        parent = ".".join(bits[1:])
        return parent if parent in self.lang else h


def load_mirrors(path: str | Path) -> MirrorTable:
    mirrors: dict[str, str] = {}
    aliases: dict[str, str] = {}
    lang: list[str] = []
    p = Path(path)
    if not p.exists():
        return MirrorTable()
    for line in p.read_text(encoding="utf-8-sig", errors="replace").splitlines():
        text = line.strip()
        if not text or text.startswith("#"):
            continue
        parts = text.split()
        if len(parts) < 2:
            continue
        first = parts[0].lower()
        if first == "lang":
            lang.append(parts[1].lower().removeprefix("www."))
        elif first == "alias" and len(parts) >= 3:
            aliases[parts[1].lower().removeprefix("www.")] = parts[2].lower().removeprefix("www.")
        else:
            mirrors[first.removeprefix("www.")] = parts[1].lower().removeprefix("www.")
    return MirrorTable(mirrors=mirrors, aliases=aliases, lang=tuple(lang))
