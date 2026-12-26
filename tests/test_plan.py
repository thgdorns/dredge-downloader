from dredge.plan import build_plan, prefilter_duplicates, split_line, with_spec
from dredge.sites import MirrorTable, SiteRule, parse_rule
from dredge.urls import Knowledge


def knowledge() -> Knowledge:
    return Knowledge(
        rules={"example.com": parse_rule("example.com id=[0-9]{6,}")},
        global_rule=SiteRule(host="*"),
        mirrors=MirrorTable(),
    )


def test_two_pages_of_one_post_are_not_duplicates():
    """The ident must carry the page, or the second page is dropped as seen."""
    knowledge = Knowledge(
        rules={"pixiv.net": parse_rule("pixiv.net id=\\d{6,}")},
        global_rule=SiteRule(host="*"),
        mirrors=MirrorTable(),
    )
    plan = build_plan(
        [
            "https://www.pixiv.net/artworks/151761889#ppixiv?page=5",
            "https://www.pixiv.net/artworks/151761889#ppixiv?page=3",
        ],
        seen=set(), failed=set(), skip_always=set(), knowledge=knowledge,
    )

    assert plan.urls == [
        "https://www.pixiv.net/artworks/151761889#ppixiv?page=5",
        "https://www.pixiv.net/artworks/151761889#ppixiv?page=3",
    ]
    assert plan.duplicates == 0

    # ... and the same page twice is still one download.
    again = build_plan(
        [
            "https://www.pixiv.net/artworks/151761889#ppixiv?page=5",
            "https://www.pixiv.net/artworks/151761889#ppixiv?page=5",
        ],
        seen=set(), failed=set(), skip_always=set(), knowledge=knowledge,
    )
    assert len(again.urls) == 1 and again.duplicates == 1


def test_each_page_of_a_kemono_post_is_its_own_record():
    """One record per page link: a page is not covered by the post's row."""
    kemono = Knowledge(
        rules={"pawchive.pw": parse_rule("pawchive.pw playlist=user")},
        global_rule=SiteRule(host="*"),
        mirrors=MirrorTable(),
    )
    page1 = "https://pawchive.pw/patreon/user/70440969/post/138892693#?page=1"
    page9 = "https://pawchive.pw/patreon/user/70440969/post/138892693#?page=9"

    # the page in the query and in the fragment is one key
    assert kemono.keys(page1) == kemono.keys(
        "pawchive.pw/patreon/user/70440969/post/138892693?page=1"
    )

    # page 1 recorded: page 9 is still a different download
    seen = set(kemono.keys(page1))
    plan = build_plan(
        [page9], seen=seen, failed=set(), skip_always=set(), knowledge=kemono,
    )
    assert plan.urls == [page9]

    # ... and page 1 itself is the duplicate
    again = build_plan(
        [page1], seen=seen, failed=set(), skip_always=set(), knowledge=kemono,
    )
    assert again.urls == []
    assert again.downloaded == 1


def test_a_queued_whole_post_covers_its_page_links():
    """A page of a post queued in the same plan is the same download.

    A recorded whole-post row is deliberately not enough (it can be partial),
    but a whole-post *link* in this plan will fetch every attachment.
    """
    kemono = Knowledge(
        rules={"pawchive.pw": parse_rule("pawchive.pw playlist=user")},
        global_rule=SiteRule(host="*"),
        mirrors=MirrorTable(),
    )
    page = "https://pawchive.pw/patreon/user/70440969/post/138892693#?page=1"
    post = "https://pawchive.pw/patreon/user/70440969/post/138892693"

    for urls in ([page, post], [post, page]):
        plan = build_plan(
            urls, seen=set(), failed=set(), skip_always=set(), knowledge=kemono,
        )
        assert plan.urls == [post]
        assert plan.duplicates == 1

    # with no whole-post link in the plan the page is still its own download
    plan = build_plan(
        [page], seen=set(), failed=set(), skip_always=set(), knowledge=kemono,
    )
    assert plan.urls == [page]
    assert plan.duplicates == 0


def test_a_recorded_whole_post_does_not_cover_a_page():
    """Only a queued whole-post link supersedes a page, never a record row."""
    kemono = Knowledge(
        rules={"pawchive.pw": parse_rule("pawchive.pw playlist=user")},
        global_rule=SiteRule(host="*"),
        mirrors=MirrorTable(),
    )
    page = "https://pawchive.pw/patreon/user/70440969/post/138892693#?page=1"
    post = "https://pawchive.pw/patreon/user/70440969/post/138892693"
    seen = set(kemono.keys(post))

    plan = build_plan(
        [page], seen=seen, failed=set(), skip_always=set(), knowledge=kemono,
    )
    assert plan.urls == [page]
    assert plan.downloaded == 0


def test_a_parked_whole_post_does_not_hide_a_page():
    """A post that is dropped from this plan cannot cover the page either."""
    kemono = Knowledge(
        rules={"pawchive.pw": parse_rule("pawchive.pw playlist=user")},
        global_rule=SiteRule(host="*"),
        mirrors=MirrorTable(),
    )
    page = "https://pawchive.pw/patreon/user/70440969/post/138892693#?page=1"
    post = "https://pawchive.pw/patreon/user/70440969/post/138892693"

    plan = build_plan(
        [page, post],
        seen=set(),
        failed=set(),
        skip_always=set(kemono.keys(post)),
        knowledge=kemono,
    )
    assert plan.urls == [page]
    assert plan.marked_skip == 1


def test_a_whole_post_archive_row_does_not_cover_a_single_page():
    knowledge = Knowledge(
        rules={"pixiv.net": parse_rule("pixiv.net id=\\d{6,}")},
        global_rule=SiteRule(host="*"),
        mirrors=MirrorTable(),
    )
    seen = set(knowledge.keys("https://www.pixiv.net/artworks/151761889"))
    seen.add(knowledge.seen_id("https://www.pixiv.net/artworks/151761889"))

    plan = build_plan(
        ["https://www.pixiv.net/artworks/151761889#ppixiv?page=5"],
        seen=seen, failed=set(), skip_always=set(), knowledge=knowledge,
    )

    assert plan.downloaded == 0
    assert plan.urls == ["https://www.pixiv.net/artworks/151761889#ppixiv?page=5"]


def test_the_same_post_queued_in_two_shapes_is_one_download():
    """pixiv links arrive as /artworks/<id> and /en/artworks/<id>.

    Canon keeps the language prefix, so only the site id can tell that they are
    the same post - without it the pass downloads it twice.
    """
    knowledge = Knowledge(
        rules={"pixiv.net": parse_rule("pixiv.net id=\\d{6,}")},
        global_rule=SiteRule(host="*"),
        mirrors=MirrorTable(),
    )
    plan = build_plan(
        [
            "https://www.pixiv.net/artworks/151639756",
            "https://www.pixiv.net/en/artworks/151639756",
        ],
        seen=set(), failed=set(), skip_always=set(), knowledge=knowledge,
    )

    assert plan.urls == ["https://www.pixiv.net/artworks/151639756"]
    assert plan.duplicates == 1


def test_a_site_home_page_is_not_a_download():
    """A bare host is a front page: the engines would list the whole feed.

    A stray "youtu.be" line queued the YouTube home page; a fragment
    (mega.nz/#!KEY) or a query (?p=123) can still carry the identity and is kept.
    """
    plan = build_plan(
        [
            "https://youtu.be",
            "https://www.youtube.com",
            "https://e-hentai.org/",
            "https://mega.nz/#!abc",
            "https://example.com/?p=123",
        ],
        seen=set(), failed=set(), skip_always=set(), knowledge=knowledge(),
    )

    assert plan.urls == ["https://mega.nz/#!abc", "https://example.com/?p=123"]
    assert plan.unusable == 3


def test_drops_unusable_lines():
    plan = build_plan(
        ["not a url", "ftp://example.com/x", "https://example.com/a"],
        seen=set(), failed=set(), skip_always=set(), knowledge=knowledge(),
    )
    assert plan.unusable == 2
    assert plan.urls == ["https://example.com/a"]
    assert [url for url, _ in plan.dropped] == ["not a url", "ftp://example.com/x"]
    assert all(reason == "not a usable http(s) URL" for _, reason in plan.dropped)


def test_skips_downloaded_by_canonical_form():
    plan = build_plan(
        ["https://www.example.com/a/?utm_source=x"],
        seen={"example.com/a"}, failed=set(), skip_always=set(), knowledge=knowledge(),
    )
    assert plan.downloaded == 1
    assert plan.urls == []


def test_skips_downloaded_by_site_id():
    plan = build_plan(
        ["https://example.com/post/1234567"],
        seen={"id:example.com:1234567"}, failed=set(), skip_always=set(),
        knowledge=knowledge(),
    )
    assert plan.downloaded == 1


def test_skip_txt_beats_retry_failed():
    plan = build_plan(
        ["https://example.com/post/1234567"],
        seen=set(), failed=set(),
        skip_always={"id:example.com:1234567"},
        knowledge=knowledge(), retry_failed=True,
    )
    assert plan.marked_skip == 1
    assert plan.urls == []


def test_known_failed_is_skipped_unless_retrying():
    url = "https://example.com/post/1234567"
    failed = {"example.com/post/1234567"}
    off = build_plan([url], seen=set(), failed=failed, skip_always=set(), knowledge=knowledge())
    on = build_plan(
        [url], seen=set(), failed=failed, skip_always=set(), knowledge=knowledge(),
        retry_failed=True,
    )
    assert off.failed_skip == 1 and off.urls == []
    assert on.failed_skip == 0 and on.urls == [url]


def test_a_recorded_post_that_failed_is_retried_as_a_partial():
    """Some attachments saved (row) and the rest in fail.txt: fetch only the gap."""
    url = "https://example.com/post/1234567"
    keys = {"example.com/post/1234567"}
    plan = build_plan(
        [url], seen=keys, failed=keys, skip_always=set(), knowledge=knowledge(),
    )
    assert plan.downloaded == 0
    assert plan.failed_skip == 0
    assert plan.urls == [url]


def test_a_recorded_post_parked_in_skip_txt_is_retried_as_a_partial():
    """Locked/partial post: row saved, URL in later.txt, queued for a retry."""
    url = "https://example.com/post/1234567"
    keys = {"example.com/post/1234567"}
    plan = build_plan(
        [url], seen=keys, failed=set(), skip_always=keys, knowledge=knowledge(),
    )
    assert plan.downloaded == 0
    assert plan.marked_skip == 0
    assert plan.urls == [url]


def test_an_expandable_creator_url_is_relisted_even_when_recorded():
    """A fanclub/creator row must not block the per-post update expansion."""
    creator = Knowledge(
        rules={"fantia.jp": parse_rule(
            "fantia.jp expand=^/fanclubs/(\\d+)/?$ "
            "pageurl=https://{host}/fanclubs/{id}/posts?page={page} "
            "itemlink=/posts/(\\d+) posturl=https://{host}/posts/{id}"
        )},
        global_rule=SiteRule(host="*"), mirrors=MirrorTable(),
    )
    url = "https://fantia.jp/fanclubs/7"
    plan = build_plan(
        [url], seen={"fantia.jp/fanclubs/7"}, failed=set(), skip_always=set(),
        knowledge=creator,
    )
    assert plan.urls == [url]
    assert plan.downloaded == 0


def test_a_list_expanded_url_is_relisted_even_when_recorded():
    """A recorded playlist/channel row must not block flat-list expansion."""
    creator = Knowledge(
        rules={"youtube.com": parse_rule(
            "youtube.com key=v list=^/(?:playlist|@[^/]+(?:/videos)?)/?$"
        )},
        global_rule=SiteRule(host="*"), mirrors=MirrorTable(),
    )
    for url in (
        "https://www.youtube.com/playlist?list=PL123",
        "https://www.youtube.com/@rkmmd39/videos",
    ):
        seen = set(creator.keys(url))
        plan = build_plan(
            [url], seen=seen, failed=set(), skip_always=set(), knowledge=creator,
        )
        assert plan.urls == [url]
        assert plan.downloaded == 0


def test_duplicate_lines_are_kept_once_in_order():
    plan = build_plan(
        ["https://example.com/b", "https://example.com/a/", "https://www.example.com/a"],
        seen=set(), failed=set(), skip_always=set(), knowledge=knowledge(),
    )
    assert plan.urls == ["https://example.com/b", "https://example.com/a/"]
    assert plan.duplicates == 1


def test_prefilter_duplicates_matches_the_plan_and_keeps_a_later_destination():
    kept, dropped = prefilter_duplicates(
        [
            "https://example.com/a",
            "https://example.com/a\tSome Author",
            "junk",
        ],
        knowledge(),
    )

    assert kept == ["https://example.com/a\tSome Author", "junk"]
    assert dropped == [("https://example.com/a", "duplicate queue line")]


def test_records_check_off_ignores_every_record():
    url = "https://example.com/post/1234567"
    plan = build_plan(
        [url],
        seen={"example.com/post/1234567"},
        failed={"example.com/post/1234567"},
        skip_always={"example.com/post/1234567"},
        knowledge=knowledge(),
        archive_check=False,
    )
    assert plan.urls == [url]
    assert plan.skipped == 0


def test_summary_names_the_reason():
    plan = build_plan(
        ["https://example.com/post/1234567", "junk"],
        seen={"example.com/post/1234567"}, failed=set(), skip_always=set(),
        knowledge=knowledge(),
    )
    assert "1 already downloaded" in plan.summary()
    assert "1 unusable" in plan.summary()


def test_split_line_reads_a_tab_destination():
    assert split_line("https://example.com/a") == ("https://example.com/a", "")
    assert split_line("https://example.com/a\tSome Author") == (
        "https://example.com/a", "Some Author",
    )
    assert split_line("  https://example.com/a\tG:\\Where  ") == (
        "https://example.com/a", "G:\\Where",
    )
    assert with_spec("https://example.com/a", "") == "https://example.com/a"
    assert with_spec("https://example.com/a", "x") == "https://example.com/a\tx"


def test_a_queued_line_keeps_its_destination():
    plan = build_plan(
        ["https://example.com/a\tSome Author"],
        seen=set(), failed=set(), skip_always=set(), knowledge=knowledge(),
    )
    assert plan.urls == ["https://example.com/a\tSome Author"]


def test_the_same_url_with_two_destinations_is_one_line():
    plan = build_plan(
        [
            "https://example.com/a\tfirst",
            "https://example.com/a\tsecond",
        ],
        seen=set(), failed=set(), skip_always=set(), knowledge=knowledge(),
    )
    assert plan.urls == ["https://example.com/a\tfirst"]
    assert plan.duplicates == 1


def test_a_later_destination_upgrades_its_plain_duplicate():
    """A plain copy first must not hide the author folder on a second line."""
    plain_first = build_plan(
        [
            "https://example.com/a",
            "https://example.com/a\tSome Author",
        ],
        seen=set(), failed=set(), skip_always=set(), knowledge=knowledge(),
    )
    assert plain_first.urls == ["https://example.com/a\tSome Author"]
    assert plain_first.duplicates == 1

    destination_first = build_plan(
        [
            "https://example.com/a\tSome Author",
            "https://example.com/a",
        ],
        seen=set(), failed=set(), skip_always=set(), knowledge=knowledge(),
    )
    assert destination_first.urls == ["https://example.com/a\tSome Author"]


def test_a_plain_retry_uses_the_failed_lines_destination():
    """A copied URL with no folder retries the author folder from fail.txt."""
    plan = build_plan(
        ["https://example.com/a"],
        seen={"https://example.com/a"},
        failed={"https://example.com/a"},
        skip_always=set(),
        knowledge=knowledge(),
        failed_specs={"https://example.com/a": "Hurry-Workshop"},
    )

    assert plan.urls == ["https://example.com/a\tHurry-Workshop"]
    assert plan.downloaded == 0


def test_the_destination_is_not_part_of_the_archive_key():
    plan = build_plan(
        ["https://example.com/a\tSome Author"],
        seen={"example.com/a"}, failed=set(), skip_always=set(),
        knowledge=knowledge(),
    )
    assert plan.downloaded == 1
    assert plan.urls == []
