import urllib.error

from dredge.urls import (
    canon,
    host,
    is_shortener,
    resolve_short_url,
    seen_id,
)


def test_host_strips_www_and_scheme():
    assert host("https://www.Example.com/a") == "example.com"
    assert host("example.com/a") == "example.com"


def test_canon_drops_tracking_and_trailing_slash():
    assert canon("https://www.example.com/Path/?utm_source=x&v=1") == "example.com/Path?v=1"


def test_canon_keeps_path_case():
    assert canon("https://example.com/Video/AbC") == "example.com/Video/AbC"


def test_archive_url_keeps_a_mega_passkey():
    from dredge.sites import MirrorTable, SiteRule, parse_rule
    from dredge.urls import Knowledge

    knowledge = Knowledge(
        {
            "mega.nz": parse_rule("mega.nz fragment=keep"),
            "mega.io": parse_rule("mega.io fragment=keep"),
        },
        SiteRule(host="*"),
        MirrorTable(),
    )

    assert knowledge.archive_url(
        "https://mega.nz/file/abc#KEY"
    ) == "mega.nz/file/abc#KEY"
    assert knowledge.archive_url(
        "https://mega.nz/folder/abc#KEY"
    ) == "mega.nz/folder/abc#KEY"
    assert knowledge.archive_url("https://mega.nz/#!OLDKEY") == "mega.nz#!OLDKEY"
    assert knowledge.archive_url(
        "https://mega.io/file/abc#KEY"
    ) == "mega.io/file/abc#KEY"
    assert knowledge.archive_url("https://example.com/a#section") == "example.com/a"
    # The passkey must not become part of the duplicate key.
    assert "mega.nz/file/abc" in knowledge.keys("https://mega.nz/file/abc#KEY")


def test_a_rewritten_url_also_decides_identity():
    """A profile link carrying illust_id= is that artwork, not the user page."""
    from dredge.sites import MirrorTable, SiteRule, parse_rule
    from dredge.urls import Knowledge

    rule = parse_rule(
        r"pixiv.net id=\d{6,} "
        r"rewrite=^(https?://(?:www\.)?pixiv\.net/(?:[a-z]{2}/)?users/\d+[^#]*)#ppixiv\?"
        r"[^#]*illust_id=(\d+)&page=(\d+)=>https://www.pixiv.net/artworks/\2#ppixiv?page=\3"
    )
    knowledge = Knowledge(
        {"pixiv.net": rule}, SiteRule(host="*"), MirrorTable()
    )
    url = (
        "https://www.pixiv.net/en/users/77326823?p=9"
        "#ppixiv?view=illust&illust_id=139008520&page=3"
    )

    assert knowledge.dl_url(url) == (
        "https://www.pixiv.net/artworks/139008520#ppixiv?page=3"
    )
    assert knowledge.canon(url) == "pixiv.net/artworks/139008520?page=3"
    assert knowledge.seen_id(url) == "id:pixiv.net:139008520#p3"


def test_a_broken_rewrite_is_ignored():
    from dredge.urls import apply_rewrite

    assert apply_rewrite("https://example.com/a", "([=>x") == "https://example.com/a"
    assert apply_rewrite("https://example.com/a", "") == "https://example.com/a"


def test_the_drive_rewrite_normalizes_both_folder_shapes():
    from dredge.urls import apply_rewrite

    rewrite = (
        r"^https?://drive\.google\.com/(?:folderview\?id=|drive/u/[0-9]+/folders/)"
        r"([A-Za-z0-9_-]+).*$=>https://drive.google.com/drive/folders/\1"
    )
    assert apply_rewrite(
        "https://drive.google.com/folderview?id=AbCdEf12&usp=sharing", rewrite
    ) == "https://drive.google.com/drive/folders/AbCdEf12"
    assert apply_rewrite(
        "https://drive.google.com/drive/u/0/folders/AbCdEf12?resourcekey=KEY", rewrite
    ) == "https://drive.google.com/drive/folders/AbCdEf12"
    already = "https://drive.google.com/drive/folders/AbCdEf12?usp=sharing"
    assert apply_rewrite(already, rewrite) == already


def test_a_page_query_is_the_same_key_as_a_page_fragment():
    """?page=9 and #?page=9 name the same page: one record, one download."""
    assert canon("https://pawchive.pw/patreon/user/1/post/2?page=9") == (
        "pawchive.pw/patreon/user/1/post/2?page=9"
    )
    assert canon("https://pawchive.pw/patreon/user/1/post/2#?page=9") == (
        "pawchive.pw/patreon/user/1/post/2?page=9"
    )
    # a page range keeps its one spelling, like the fragment form
    assert canon("https://pawchive.pw/patreon/user/1/post/2?page=10,4") == (
        "pawchive.pw/patreon/user/1/post/2?page=4,10"
    )


def test_canon_keeps_the_viewer_page_from_the_fragment():
    """#ppixiv?page=5 selects one image, so pages are separate downloads."""
    assert canon("https://www.pixiv.net/artworks/151761889#ppixiv?page=5") == (
        "pixiv.net/artworks/151761889?page=5"
    )
    assert canon("https://www.pixiv.net/artworks/151761889#ppixiv?page=0") == (
        "pixiv.net/artworks/151761889?page=0"
    )
    assert canon("https://www.pixiv.net/artworks/151761889#ppixiv") == (
        "pixiv.net/artworks/151761889"
    )
    assert canon("https://www.pixiv.net/artworks/151761889") == (
        "pixiv.net/artworks/151761889"
    )


def test_canon_keeps_identity_fragments():
    assert canon("https://example.com/x#file=123") == "example.com/x#file=123"
    assert canon("https://example.com/x#comments") == "example.com/x"


def test_seen_id_matches_id_alone_or_after_slug():
    assert seen_id("iwara.tv/video/AbCdEf123456", "[A-Za-z0-9]{10,20}") == "abcdef123456"
    assert seen_id("iwara.tv/video/AbCdEf123456/some-slug", "[A-Za-z0-9]{10,20}") == "abcdef123456"
    assert seen_id("example.com/x", "[A-Za-z0-9]{10,20}") == ""


def test_host_strips_port_and_userinfo():
    assert host("http://127.0.0.1:8766/x") == "127.0.0.1"
    assert host("https://user:pass@www.example.com:443/a") == "example.com"


class _Response:
    def __init__(self, url: str) -> None:
        self.url = url

    def geturl(self) -> str:
        return self.url

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def test_shortener_hosts_match_subdomains():
    assert is_shortener("https://goo.gl/jkGHi0", ("goo.gl",))
    assert is_shortener("https://www.goo.gl/x", ("goo.gl",))
    assert not is_shortener("https://example.com/x", ("goo.gl",))


def test_resolve_short_url_follows_the_redirect():
    def opener(request, timeout):
        assert request.get_method() == "HEAD"
        return _Response("https://drive.google.com/drive/folders/abc")

    assert resolve_short_url(
        "https://goo.gl/jkGHi0", ("goo.gl",), opener=opener
    ) == "https://drive.google.com/drive/folders/abc"


def test_resolve_short_url_falls_back_to_get():
    methods = []

    def opener(request, timeout):
        methods.append(request.get_method())
        if request.get_method() == "HEAD":
            raise urllib.error.URLError("HEAD refused")
        return _Response("https://example.com/final")

    assert resolve_short_url(
        "https://bit.ly/x", ("bit.ly",), opener=opener
    ) == "https://example.com/final"
    assert methods == ["HEAD", "GET"]


def test_resolve_short_url_falls_back_to_plain_get():
    methods = []

    def opener(request, timeout):
        methods.append((request.get_method(), request.get_header("Range")))
        if request.get_method() == "HEAD" or request.get_header("Range"):
            raise urllib.error.URLError("refused")
        return _Response("https://example.com/final")

    assert resolve_short_url(
        "https://bit.ly/x", ("bit.ly",), opener=opener
    ) == "https://example.com/final"
    assert methods == [("HEAD", None), ("GET", "bytes=0-0"), ("GET", None)]


def test_resolve_short_url_rejects_a_non_http_target():
    def opener(request, timeout):
        return _Response("ftp://example.com/file")

    assert resolve_short_url(
        "https://goo.gl/x", ("goo.gl",), opener=opener
    ) == "https://goo.gl/x"


def test_resolve_short_url_keeps_a_final_4xx_target():
    def opener(request, timeout):
        raise urllib.error.HTTPError(
            "https://drive.google.com/final", 404, "Not Found", {}, None
        )

    assert resolve_short_url(
        "https://goo.gl/x", ("goo.gl",), opener=opener
    ) == "https://drive.google.com/final"


def test_resolve_short_url_returns_the_original_on_failure():
    def opener(request, timeout):
        raise urllib.error.URLError("offline")

    assert resolve_short_url("https://goo.gl/x", ("goo.gl",), opener=opener) == (
        "https://goo.gl/x"
    )


def test_resolve_short_url_ignores_unlisted_hosts():
    def opener(request, timeout):
        raise AssertionError("should not be called")

    assert resolve_short_url(
        "https://example.com/x", ("goo.gl",), opener=opener
    ) == "https://example.com/x"


def test_a_page_selection_is_part_of_the_identity():
    """Different pages of one gallery are different links, not duplicates."""
    base = "https://e-hentai.org/g/4282853/054646411b/"

    assert canon(base + "#?page=4") == "e-hentai.org/g/4282853/054646411b?page=4"
    assert canon(base + "#?page=4") != canon(base + "#?page=4,10")
    assert canon(base + "#?page=4,10") != canon(base + "#?page=10")
    assert canon(base + "#?page=12,34-36") == "e-hentai.org/g/4282853/054646411b?page=12,34-36"
    # the same pages in another order are the same link
    assert canon(base + "#?page=10,4") == canon(base + "#?page=4,10")
