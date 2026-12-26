from dredge.config import Paths
from dredge.engines import Engines
from dredge.expand import expand_line
from dredge.sites import MirrorTable, SiteRule, parse_rule
from dredge.urls import Knowledge

KEY = "0123456789abcdefghijkl"
ROOT = f"https://mega.nz/folder/AbCdEf12#{KEY}"
SUB = f"{ROOT}/folder/Sub12345"
FILE = f"{ROOT}/file/JoMmDbwD"
ROOT_LISTING = "\n".join([
    "NOTICE: Using the configuration in ./mega.ini",
    f"{ROOT} who is she/",
    f"{SUB} who is she/Extras/",
    f"{FILE} who is she/Extras/clip.mp4",
    f"{ROOT}/file/AbCdEf13 who is she/root.png",
]) + "\n"


def mega_knowledge() -> Knowledge:
    return Knowledge(
        rules={"mega.nz": parse_rule("mega.nz engine=megadl")},
        global_rule=SiteRule(host="*"),
        mirrors=MirrorTable(),
    )


def test_mega_root_probe_expands_with_server_directories_and_paths(tmp_path):
    calls: list[list[str]] = []

    def runner(args, cwd):
        calls.append(list(args))
        return 0, ROOT_LISTING

    rows = expand_line(
        Paths(tmp_path),
        mega_knowledge(),
        Engines(megadl="megatools"),
        f"{ROOT}\tSome Author\thttps://example.com/post/1",
        runner=runner,
    )

    assert calls == [[
        "megatools", "dl", "--list", "--no-ask-password", ROOT,
    ]]
    assert rows == [
        f"{SUB}\tSome Author/who is she [AbCdEf12]/Extras/",
        (
            f"{FILE}\tSome Author/who is she [AbCdEf12]/Extras\t"
            "clip.mp4"
        ),
        f"{ROOT}/file/AbCdEf13\tSome Author/who is she [AbCdEf12]\troot.png",
    ]


def test_a_mega_probe_does_not_repeat_a_server_directory_already_in_the_destination(
    tmp_path,
):
    def runner(args, cwd):
        return 0, ROOT_LISTING

    rows = expand_line(
        Paths(tmp_path),
        mega_knowledge(),
        Engines(megadl="megatools"),
        f"{SUB}\tSome Author/who is she [AbCdEf12]/Extras/\tpost",
        runner=runner,
    )

    assert rows == [
        (
            f"{FILE}\tSome Author/who is she [AbCdEf12]/Extras\t"
            "clip.mp4"
        ),
    ]


def test_a_mega_subfolder_probe_uses_root_name_and_handle_and_caches_listing(
    tmp_path,
):
    calls: list[str] = []

    def runner(args, cwd):
        calls.append(args[-1])
        return 0, ROOT_LISTING

    cache: dict = {}
    paths = Paths(tmp_path)
    knowledge = mega_knowledge()
    engines = Engines(megadl="megatools")

    first = expand_line(
        paths, knowledge, engines, f"{ROOT}\tfoos423\tpost",
        runner=runner, cache=cache,
    )
    second = expand_line(
        paths, knowledge, engines, f"{SUB}\tfoos423\tpost",
        runner=runner, cache=cache,
    )

    assert calls == [ROOT]
    assert first and second
    assert second == [
        f"{FILE}\tfoos423/who is she [AbCdEf12]/Extras\tclip.mp4",
    ]


def test_mega_file_link_is_a_leaf_and_does_not_call_megatools(tmp_path):
    def runner(args, cwd):
        raise AssertionError("leaf file links must not be probed")

    assert expand_line(
        Paths(tmp_path),
        mega_knowledge(),
        Engines(megadl="megatools"),
        FILE,
        runner=runner,
    ) == []


def test_gallery_dl_probe_emits_direct_file_urls_with_existing_folder_prefix(
    tmp_path,
):
    def runner(args, cwd):
        assert "-g" in args
        return 0, "https://file.example/a.jpg\n| https://mirror.example/a.jpg\n"

    rows = expand_line(
        Paths(tmp_path),
        Knowledge(
            rules={}, global_rule=SiteRule(host="*"), mirrors=MirrorTable()
        ),
        Engines(gdl="gallery-dl", yt="yt-dlp"),
        "https://example.com/post/1\tAuthor\\Post\thttps://example.com/post/1",
        runner=runner,
    )

    assert rows == ["https://file.example/a.jpg\tAuthor/Post\ta.jpg"]


def test_ytdlp_probe_lists_playlist_video_links_with_titles(tmp_path):
    calls: list[list[str]] = []

    def runner(args, cwd):
        calls.append(list(args))
        assert "--flat-playlist" in args
        return 0, (
            "https://www.youtube.com/watch?v=a\tChannel\tFirst video\n"
            "https://www.youtube.com/watch?v=b\tChannel\tSecond video\n"
        )

    knowledge = Knowledge(
        rules={"youtube.com": parse_rule("youtube.com list=^/playlist/?$")},
        global_rule=SiteRule(host="*"),
        mirrors=MirrorTable(),
    )
    rows = expand_line(
        Paths(tmp_path),
        knowledge,
        Engines(yt="yt-dlp"),
        "https://www.youtube.com/playlist?list=PL1\t\tpost",
        runner=runner,
    )

    assert len(calls) == 1
    assert rows == [
        "https://www.youtube.com/watch?v=a\tChannel\tFirst video",
        "https://www.youtube.com/watch?v=b\tChannel\tSecond video",
    ]


def test_ytdlp_probe_fills_titles_the_flat_listing_left_empty(tmp_path):
    playlist = "https://www.iwara.tv/profile/someone/videos"
    calls: list[str] = []

    def runner(args, cwd):
        calls.append(args[-1])
        if args[-1] == playlist:
            assert "--flat-playlist" in args
            return 0, (
                "https://iwara.tv/video/aaa\t\t\n"
                "https://iwara.tv/video/bbb\t\t\n"
            )
        assert "--no-playlist" in args
        title = "Title A" if args[-1].endswith("/aaa") else "Title B"
        return 0, f"{title}\tUploader\n"

    knowledge = Knowledge(
        rules={"iwara.tv": parse_rule("iwara.tv engine=yt-dlp list=^/profile/[^/]+")},
        global_rule=SiteRule(host="*"),
        mirrors=MirrorTable(),
    )
    rows = expand_line(
        Paths(tmp_path),
        knowledge,
        Engines(yt="yt-dlp"),
        f"{playlist}\t\tpost",
        runner=runner,
    )

    assert sorted(calls) == sorted([
        playlist,
        "https://iwara.tv/video/aaa",
        "https://iwara.tv/video/bbb",
    ])
    assert rows == [
        "https://iwara.tv/video/aaa\tUploader\tTitle A",
        "https://iwara.tv/video/bbb\tUploader\tTitle B",
    ]


def test_ytdlp_single_video_page_is_a_leaf_and_does_not_call_engines(tmp_path):
    def runner(args, cwd):
        raise AssertionError("leaf page must not be crawled")

    knowledge = Knowledge(
        rules={"youtube.com": parse_rule("youtube.com list=^/playlist/?$")},
        global_rule=SiteRule(host="*"),
        mirrors=MirrorTable(),
    )
    assert expand_line(
        Paths(tmp_path),
        knowledge,
        Engines(yt="yt-dlp"),
        "https://www.youtube.com/watch?v=abc\t\tpost",
        runner=runner,
    ) == []


def test_ytdlp_probe_uses_title_as_referrer_and_author_when_no_folder_is_present(
    tmp_path,
):
    def runner(args, cwd):
        assert "--print" in args
        return 0, "https://example.com/watch/2\tSomeOne\tClip\n"

    rows = expand_line(
        Paths(tmp_path),
        Knowledge(
            rules={}, global_rule=SiteRule(host="*"), mirrors=MirrorTable()
        ),
        Engines(yt="yt-dlp"),
        "https://example.com/watch/1",
        runner=runner,
    )

    assert rows == ["https://example.com/watch/2\tSomeOne\tClip"]


def test_an_unexpandable_url_returns_no_rows(tmp_path):
    assert expand_line(
        Paths(tmp_path),
        Knowledge(
            rules={}, global_rule=SiteRule(host="*"), mirrors=MirrorTable()
        ),
        Engines(gdl="gallery-dl", yt="yt-dlp"),
        "https://example.com/post/1",
        runner=lambda args, cwd: (0, ""),
    ) == []
