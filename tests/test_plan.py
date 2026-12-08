from dredge.plan import build_plan, split_line, with_spec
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


def test_a_page_link_of_a_recorded_kemono_post_is_a_duplicate():
    """The kemono archive keeps one row per post, so its pages are not new."""
    kemono = Knowledge(
        rules={"pawchive.pw": parse_rule("pawchive.pw playlist=user")},
        global_rule=SiteRule(host="*"),
        mirrors=MirrorTable(),
    )
    link = "https://pawchive.pw/patreon/user/70440969/post/138892693#?page=9"

    # a page row covers the other pages of the same post
    seen = set(kemono.keys("pawchive.pw/patreon/user/70440969/post/138892693?page=1"))
    plan = build_plan(
        [link], seen=seen, failed=set(), skip_always=set(), knowledge=kemono,
    )
    assert plan.urls == []
    assert plan.downloaded == 1

    # a whole-post row covers them too
    seen = set(kemono.keys("pawchive.pw/patreon/user/70440969/post/138892693"))
    plan = build_plan(
        [link], seen=seen, failed=set(), skip_always=set(), knowledge=kemono,
    )
    assert plan.urls == []
    assert plan.downloaded == 1

    # and nothing recorded still downloads it
    plan = build_plan(
        [link], seen=set(), failed=set(), skip_always=set(), knowledge=kemono,
    )
    assert plan.urls == [link]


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


def test_drops_unusable_lines():
    plan = build_plan(
        ["not a url", "ftp://example.com/x", "https://example.com/a"],
        seen=set(), failed=set(), skip_always=set(), knowledge=knowledge(),
    )
    assert plan.unusable == 2
    assert plan.urls == ["https://example.com/a"]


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


def test_duplicate_lines_are_kept_once_in_order():
    plan = build_plan(
        ["https://example.com/b", "https://example.com/a/", "https://www.example.com/a"],
        seen=set(), failed=set(), skip_always=set(), knowledge=knowledge(),
    )
    assert plan.urls == ["https://example.com/b", "https://example.com/a/"]
    assert plan.duplicates == 1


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


def test_the_destination_is_not_part_of_the_archive_key():
    plan = build_plan(
        ["https://example.com/a\tSome Author"],
        seen={"example.com/a"}, failed=set(), skip_always=set(),
        knowledge=knowledge(),
    )
    assert plan.downloaded == 1
    assert plan.urls == []
