from dredge.sites import find_rule, parse_rule


def test_parse_full_line():
    rule = parse_rule(
        "iwara.tv  keep=all min=0 id=[A-Za-z0-9]{10,20} also=youtu.be native "
        "itemurl=https://{host}/video/{id}/{slug} engine=gdl author=yt-dlp "
        "yt=--write-description  # a comment"
    )
    assert rule is not None
    assert rule.host == "iwara.tv"
    assert rule.keep == 0
    assert rule.native is True
    assert rule.engine == "gdl"
    assert rule.author == "yt-dlp"
    assert rule.yt == ("--write-description",)
    assert rule.also == ("youtu.be",)


def test_comment_and_blank_lines():
    assert parse_rule("# comment") is None
    assert parse_rule("   ") is None


def test_most_specific_rule_wins():
    rules = {
        "iwara.tv": parse_rule("iwara.tv keep=all"),
        "ecchi.iwara.tv": parse_rule("ecchi.iwara.tv keep=all engine=gdl"),
    }
    assert find_rule(rules, "www.ecchi.iwara.tv").engine == "gdl"
    assert find_rule(rules, "www.iwara.tv").engine == ""


def test_rewrite_key_is_kept_verbatim():
    rule = parse_rule(
        r"ecchi.example rewrite=^https?://ecchi\.example/videos/(.*)$=>https://www.example/video/\1"
    )
    assert rule is not None
    assert rule.rewrite == (
        r"^https?://ecchi\.example/videos/(.*)$=>https://www.example/video/\1"
    )


def test_the_ipv4_token_asks_gallery_dl_to_skip_ipv6():
    rule = parse_rule("pawchive.pw serial ipv4")
    assert rule is not None
    assert rule.ipv4 is True
    other = parse_rule("pawchive.pw serial")
    assert other is not None
    assert other.ipv4 is False


def test_an_offline_regex_is_kept_verbatim():
    rule = parse_rule(
        r"iwara.tv engine=yt-dlp offline=\[iwara\].*(?:errors\.notfound|"
        r"video\s+may\s+need\s+login)"
    )
    assert rule is not None
    assert rule.offline == (
        r"\[iwara\].*(?:errors\.notfound|video\s+may\s+need\s+login)"
    )


def test_locked_and_paginated_listing_keys_are_parsed():
    rule = parse_rule(
        r"fantia.jp serial gdl=skip=true locked=Unable\s+to\s+download "
        r"expand=^/fanclubs/(\d+)/?$ "
        r"pageurl=https://{host}/fanclubs/{id}/posts?page={page} "
        r"itemlink=/posts/(\d+) posturl=https://{host}/posts/{id}"
    )
    assert rule is not None
    assert rule.serial is True
    assert rule.locked == r"Unable\s+to\s+download"
    assert rule.expand == r"^/fanclubs/(\d+)/?$"
    assert rule.pageurl == "https://{host}/fanclubs/{id}/posts?page={page}"
    assert rule.itemlink == r"/posts/(\d+)"
    assert rule.posturl == "https://{host}/posts/{id}"
