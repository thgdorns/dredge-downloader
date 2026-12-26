import re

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


def test_save_site_destination_updates_rule_and_adds_new_host(tmp_path):
    from dredge.sites import load_rules, save_site_destination

    path = tmp_path / "sites.txt"
    path.write_text(
        "example.com keep=all dest=porn # keep this comment\n"
        "other.com\n",
        encoding="utf-8",
    )
    assert save_site_destination(path, "example.com", "music") is True
    line = path.read_text(encoding="utf-8").splitlines()[0]
    assert line == "example.com keep=all dest=music # keep this comment"
    assert save_site_destination(path, "example.com", "music") is False
    assert save_site_destination(path, "example.com", "default") is True
    assert path.read_text(encoding="utf-8").splitlines()[0] == (
        "example.com keep=all # keep this comment"
    )
    assert save_site_destination(path, "new.example", "porn") is False
    assert save_site_destination(path, "new.example", "porn", create=True) is True
    rules = load_rules(path)
    assert rules["new.example"].dest == "porn"
    assert rules["other.com"].dest == ""
    # A site-named destination (n.sfw.video) keeps its dots in sites.txt.
    assert save_site_destination(path, "new.example", "n.sfw.video") is True
    assert load_rules(path)["new.example"].dest == "n.sfw.video"


def test_retry_filter_key_is_parsed():
    rule = parse_rule("fantia.jp retryfilter=post_file")
    assert rule is not None
    assert rule.retryfilter == "post_file"


def test_json_api_expansion_keys_are_parsed():
    rule = parse_rule(
        r"iwara.ai keep=all min=0 engine=gdl id=[A-Za-z0-9]{14} "
        r"expand=^/profile/([^/]+)(?:/videos)?/?$ "
        r"profileurl=https://apiq.iwara.tv/profile/{user} profilekey=user.id "
        r"listurl=https://apiq.iwara.tv/videos?user={id}&rating=all&page={page}&limit=50 "
        r"listkey=results idkey=id itemurl=https://{host}/video/{id} "
        r"apiheaders=X-Site:www.iwara.ai,Referer:https://www.iwara.ai/"
    )
    assert rule is not None
    assert rule.expand == r"^/profile/([^/]+)(?:/videos)?/?$"
    assert rule.profileurl == "https://apiq.iwara.tv/profile/{user}"
    assert rule.profilekey == "user.id"
    assert rule.listurl == (
        "https://apiq.iwara.tv/videos?user={id}&rating=all&page={page}&limit=50"
    )
    assert rule.listkey == "results"
    assert rule.idkey == "id"
    assert rule.itemurl == "https://{host}/video/{id}"
    assert rule.apiheaders == "X-Site:www.iwara.ai,Referer:https://www.iwara.ai/"


def test_youtube_list_pattern_matches_playlists_and_channels_only():
    rule = parse_rule(
        "youtube.com keep=all min=0 key=v also=youtu.be native "
        r"list=^/(?:playlist|(?:@[^/]+|channel/[^/]+|c/[^/]+|user/[^/]+)"
        r"(?:/(?:videos|shorts|streams|live|playlists))?)/?$"
    )
    assert rule is not None
    for path in (
        "/playlist",
        "/@rkmmd39",
        "/@rkmmd39/videos",
        "/@rkmmd39/shorts",
        "/channel/UCBX0mP3d_JtPQnTKK75ii6g",
        "/channel/UCBX0mP3d_JtPQnTKK75ii6g/videos",
        "/c/name/videos",
        "/user/name",
    ):
        assert re.search(rule.list, path), path
    for path in (
        "/watch",
        "/shorts/nmXmtYZFp1k",
        "/live/abcdefghijk",
        "/embed/abcdefghijk",
        "/",
    ):
        assert not re.search(rule.list, path), path
