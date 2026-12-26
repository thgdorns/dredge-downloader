"""The panel model: parsing Dredge's files into a snapshot (no UI involved)."""

import os
from pathlib import Path

from dredge.config import Destination, Paths, Settings
from dredge.panel import model
from dredge.sites import MirrorTable, SiteRule, parse_rule
from dredge.urls import Knowledge


def root(tmp_path: Path) -> Paths:
    paths = Paths(tmp_path)
    paths.ensure()
    return paths


def test_number_reads_plain_and_suffixed_values():
    assert model.number("600492900") == 600492900
    assert model.number("1.83M") == 1.83 * 1024**2
    assert model.number("388.75K") == 388.75 * 1024
    assert model.number("2G") == 2 * 1024**3
    assert model.number("100%") == 100
    assert model.number("") == 0
    assert model.number("n/a") == 0


def test_lane_reads_yt_progress_target_and_verdict(tmp_path):
    paths = root(tmp_path)
    (paths.logs / "lane2.log").write_text(
        "[12:00:00] [yt-dlp] https://example.com/v/1\n"
        "dredge-yt 500 1000 2048\n"
        "dredge-yt 750 1000 4096\n",
        encoding="utf-8",
    )
    paths.lane_target(2).write_text(r"E:\Downloads\creator\clip.mp4", encoding="utf-8")
    paths.lane_result(2).write_text("OK|yt-dlp\n", encoding="utf-8")

    lane = model.read_lane(paths, 2)
    assert lane is not None
    assert lane.engine == "yt-dlp"
    assert lane.url == "https://example.com/v/1"
    assert (lane.done, lane.total, lane.speed) == (750, 1000, 4096)
    assert lane.percent == 75
    assert lane.target == "clip.mp4"
    assert lane.verdict == "OK|yt-dlp"


def test_a_destination_line_is_not_a_lane_url(tmp_path):
    """Only an http(s) announcement is the lane's link; engine noise is not."""
    paths = root(tmp_path)
    (paths.logs / "lane1.log").write_text(
        "[12:00:00] [download] Destination: E:\\Downloads\\clip.mp4\n"
        "dredge-yt 1 2 3\n",
        encoding="utf-8",
    )

    lane = model.read_lane(paths, 1)
    assert lane is not None
    assert lane.url == ""


def test_a_lane_is_active_only_while_it_writes(tmp_path):
    import os
    import time

    paths = root(tmp_path)
    log = paths.logs / "lane1.log"
    log.write_text("dredge-yt 1 2 3\n", encoding="utf-8")

    assert model.read_lane(paths, 1).active is True

    old = time.time() - 600
    os.utime(log, (old, old))
    assert model.read_lane(paths, 1).active is False


def test_a_lane_that_just_finished_is_not_active(tmp_path):
    """The verdict line is the finishing touch, not a timestamp comparison."""
    import time

    paths = root(tmp_path)
    log = paths.logs / "lane1.log"
    log.write_text(
        "dredge-yt 1 2 3\n[23:38:04] verdict: FAILED\n", encoding="utf-8"
    )
    now = time.time()
    os.utime(log, (now, now))

    lane = model.read_lane(paths, 1)
    assert lane is not None
    assert lane.active is False


def test_a_megadl_lane_shows_its_url_and_file(tmp_path):
    """megadl writes no progress marker, no target and no verdict until it ends."""
    import time

    paths = root(tmp_path)
    log = paths.logs / "lane1.log"
    log.write_text(
        "[00:51:39] [filehost] writing into 1080p\\\n"
        "[00:51:39] [megadl] https://mega.nz/folder/abc#key\n"
        "Ariake - Black Mamba HD (China Pink Ver.).mp4: 0.00% - 0 bytes of 595.5 MiB\n",
        encoding="utf-8",
    )
    now = time.time()
    os.utime(log, (now, now))

    lane = model.read_lane(paths, 1)
    assert lane is not None
    assert lane.active is True
    assert lane.engine == "megatools"
    assert lane.url == "https://mega.nz/folder/abc#key"
    assert lane.target.startswith("Ariake - Black Mamba")


def test_a_megadl_lane_shows_progress_and_speed(tmp_path):
    """megatools prints the percentage, exact bytes and speed on one line."""
    import time

    paths = root(tmp_path)
    log = paths.logs / "lane1.log"
    log.write_text(
        "[17:57:24] [megadl] https://mega.nz/file/abc#key\n"
        "Adios.rar: 0.02% - 522.8\u00a0KiB (535340 bytes) of 2.7\u00a0GiB "
        "(501.2\u00a0KiB/s)\n",
        encoding="utf-8",
    )
    now = time.time()
    os.utime(log, (now, now))

    lane = model.read_lane(paths, 1)

    assert lane is not None
    assert lane.engine == "megatools"
    assert lane.target == "Adios.rar"
    assert lane.percent_text == "0.02%"
    assert lane.done == 535340
    assert round(lane.total / 1024**3, 1) == 2.7
    assert round(lane.speed / 1024, 1) == 501.2
    assert lane.active is True


def test_an_onedrive_lane_shows_progress_target_and_speed(tmp_path):
    paths = Paths(tmp_path)
    paths.ensure()
    paths.lane_log(1).write_text(
        "[19:06:49] [onedrive] https://1drv.ms/f/c/abc\n"
        "To: E:\\Downloads\\Preview\\clip.mp4\n"
        "dredge-od 1048576 4194304 524288\n",
        encoding="utf-8",
    )

    lane = model.read_lane(paths, 1)

    assert lane is not None
    assert lane.engine == "onedrive"
    assert lane.target == "clip.mp4"
    assert lane.done == 1048576
    assert lane.total == 4194304
    assert lane.speed == 524288


def test_a_gdown_lane_shows_progress_target_and_speed(tmp_path):
    """gdown prints To: and a tqdm bar; the lane panel used to show neither."""
    import time

    paths = root(tmp_path)
    log = paths.logs / "lane1.log"
    log.write_text(
        "[19:06:49] [gdown] https://drive.google.com/drive/folders/abc\n"
        "Downloading...\n"
        "From: https://drive.google.com/uc?id=1HehGX\n"
        "To: E:\\Downloads\\Hurry-Workshop\\Yaoyorozu momo1\\38.png\n"
        " 20%|██        | 524k/2.57M [00:00<00:01, 1.91MB/s]\n",
        encoding="utf-8",
    )
    now = time.time()
    os.utime(log, (now, now))

    lane = model.read_lane(paths, 1)

    assert lane is not None
    assert lane.engine == "gdown"
    assert lane.target == "38.png"
    assert lane.target_path == r"E:\Downloads\Hurry-Workshop\Yaoyorozu momo1\38.png"
    assert lane.percent_text == "20%"
    assert lane.done == 524 * 1024
    assert lane.total == 2.57 * 1024**2
    assert round(lane.speed / 1e6, 2) == 1.91
    assert lane.active is True


def test_a_multi_file_lane_target_uses_the_last_path(tmp_path):
    """Gallery lanes list every file written so far; the lane link uses the last."""
    paths = root(tmp_path)
    (paths.logs / "lane1.log").write_text(
        "[12:00:00] [gallery-dl] https://example.com/post/1\n", encoding="utf-8"
    )
    (paths.logs / "lane1.target").write_text(
        "E:\\Downloads\\creator\\a.png\nE:\\Downloads\\creator\\b.png\n",
        encoding="utf-8",
    )

    lane = model.read_lane(paths, 1)

    assert lane is not None
    assert lane.target_path == r"E:\Downloads\creator\b.png"
    assert lane.target == "b.png"


def test_a_gdown_folder_resets_progress_for_each_file(tmp_path):
    paths = root(tmp_path)
    (paths.logs / "lane1.log").write_text(
        "[19:06:49] [gdown] https://drive.google.com/drive/folders/abc\n"
        "To: E:\\Downloads\\folder\\first.png\n"
        " 50%|█████     | 1.00M/2.00M [00:00<00:00, 1.00MB/s]\n"
        "To: E:\\Downloads\\folder\\second.png\n",
        encoding="utf-8",
    )

    lane = model.read_lane(paths, 1)

    assert lane is not None
    assert lane.target == "second.png"
    assert lane.percent_text == ""
    assert lane.done == lane.total == lane.speed == 0.0


def test_a_mdrs_lane_is_labelled_mdrs(tmp_path):
    paths = root(tmp_path)
    (paths.logs / "lane1.log").write_text(
        "[19:06:49] [mdrs] https://www.mediafire.com/file/abc/file.zip/file\n",
        encoding="utf-8",
    )

    lane = model.read_lane(paths, 1)

    assert lane is not None
    assert lane.engine == "mdrs"


def test_lane_reads_gallery_dl_field_order(tmp_path):
    """gallery-dl prints bytes, bytes/s, total (a different order from yt-dlp)."""
    paths = root(tmp_path)
    (paths.logs / "lane1.log").write_text(
        "dredge-gdl 1.83M 388.75K 1.83M 100\n", encoding="utf-8"
    )

    lane = model.read_lane(paths, 1)
    assert lane is not None
    assert lane.engine == "gallery-dl"
    assert round(lane.done / 1024**2, 2) == 1.83
    assert round(lane.speed / 1024, 2) == 388.75
    assert round(lane.total / 1024**2, 2) == 1.83
    assert lane.percent == 100


def test_an_unused_lane_is_not_reported(tmp_path):
    paths = root(tmp_path)
    (paths.logs / "lane3.log").write_text("", encoding="utf-8")

    assert model.lane_slots(paths) == [3]
    assert model.read_lane(paths, 3) is None


def test_lock_pid_and_running(tmp_path):
    paths = root(tmp_path)
    paths.lock.write_bytes(b"0" + str(os.getpid()).encode("ascii"))

    assert model.lock_pid(paths) == str(os.getpid())
    assert model.running(paths) is True

    paths.lock.write_bytes(b"0" + b"0")
    assert model.running(paths) is False


def test_read_run_counts_verdicts_and_detects_the_end(tmp_path):
    paths = root(tmp_path)
    run = paths.logs / "run-20261210-120000.log"
    run.write_text(
        "[2026-12-10 12:00:00] dredge run - 3 links queued\n"
        "[12:00:05] OK|yt-dlp  https://example.com/1  -> a.mp4\n"
        "[12:00:06] FAILED  https://example.com/2\n"
        "[12:00:07] OK|yt-dlp-generic  https://example.com/3  -> b.mp4\n"
        "[2026-12-10 12:00:09] Finished in 0:00:09. Ok\n",
        encoding="utf-8",
    )

    info = model.read_run(run)
    assert info.started == "2026-12-10 12:00:00"
    assert info.queued == 3
    assert info.counts == {"OK": 2, "FAILED": 1}
    assert info.finished is True
    assert any("OK|yt-dlp-generic" in line for line in info.tail)
    assert any("Finished in" in line for line in info.tail)


def test_read_run_keeps_warnings_and_drops_clipboard_noise(tmp_path):
    paths = root(tmp_path)
    run = paths.logs / "run-20261210-120000.log"
    run.write_text(
        "[2026-12-10 12:00:00] dredge run - 2 links queued\n"
        "[12:00:01] clipboard: +1 URL(s) queued: https://example.com/clip\n"
        "[12:00:02] QUOTA|mega.nz  https://mega.nz/file/abc#key\n"
        "[12:00:03] FAILED  https://example.com/f\n",
        encoding="utf-8",
    )

    info = model.read_run(run)
    assert info.counts == {"QUOTA": 1, "FAILED": 1}
    joined = "\n".join(info.tail)
    assert "QUOTA|mega.nz" in joined
    assert "clipboard:" not in joined


def test_read_run_keeps_the_whole_log(tmp_path):
    paths = root(tmp_path)
    run = paths.logs / "run-20261210-120000.log"
    body = [f"[12:00:{i % 60:02d}] line {i}" for i in range(40)]
    run.write_text(
        "[2026-12-10 12:00:00] dredge run - 40 links queued\n"
        + "\n".join(body) + "\n",
        encoding="utf-8",
    )

    info = model.read_run(run)

    assert len(info.tail) == 40
    assert info.tail[0].endswith("line 0")
    assert info.tail[-1].endswith("line 39")


def test_newest_run_is_the_last_written(tmp_path):
    paths = root(tmp_path)
    first = paths.logs / "run-20261210-100000.log"
    second = paths.logs / "run-20261210-120000.log"
    first.write_text("", encoding="utf-8")
    second.write_text("", encoding="utf-8")
    os.utime(first, (1, 1))
    os.utime(second, (2, 2))

    assert model.newest_run(paths) == second


def test_archive_rows_are_cached_by_mtime(tmp_path):
    paths = root(tmp_path)
    paths.archive.write_text(
        "2026-12-10 10:00:00\turl-a\ta.mp4\t10\t\n"
        "2026-12-10 09:00:00\turl-b\tb.mp4\t20\t\n",
        encoding="utf-8",
    )

    assert model.archive_rows(paths) == 2
    assert model.archive_last_row(paths) == "2026-12-10 10:00:00"

    paths.archive.write_text(
        "2026-12-10 11:00:00\turl-c\tc.mp4\t30\t\n", encoding="utf-8"
    )
    os.utime(paths.archive, (1_000_000, 1_000_000))
    assert model.archive_rows(paths) == 1
    assert model.archive_last_row(paths) == "2026-12-10 11:00:00"


def test_load_archive_keeps_raw_lines_until_a_page_is_shown(tmp_path):
    paths = root(tmp_path)
    paths.archive.write_text(
        "2026-12-10 10:00:00\turl-a\ta.mp4\t10\tAuthor\n"
        "2026-12-10 09:00:00\turl-b\tb.mp4\t20\n",
        encoding="utf-8",
    )

    rows = model.load_archive(paths)

    assert rows == [
        "2026-12-10 10:00:00\turl-a\ta.mp4\t10\tAuthor",
        "2026-12-10 09:00:00\turl-b\tb.mp4\t20",
    ]
    assert model.archive_fields(rows[0]) == (
        "2026-12-10 10:00:00", "url-a", "a.mp4", "10", "Author"
    )
    assert model.archive_fields(rows[1])[4] == ""


def test_archive_page_streams_a_page_and_counts_matches(tmp_path):
    paths = root(tmp_path)
    paths.archive.write_text(
        "2026-12-10 10:00:00\turl-a\ta.mp4\t10\tAuthor\n"
        "bad line without tabs\n"
        "2026-12-10 09:00:00\t\tmissing-url.mp4\t20\n"
        "2026-12-10 08:00:00\turl-b\tb.mp4\t20\tOther\n"
        "2026-12-10 07:00:00\turl-c\tc.mp4\t30\tAuthor\n",
        encoding="utf-8",
    )

    assert model.archive_page(paths, "", 0, 2) == (
        3,
        3,
        [
            "2026-12-10 10:00:00\turl-a\ta.mp4\t10\tAuthor",
            "2026-12-10 08:00:00\turl-b\tb.mp4\t20\tOther",
        ],
    )
    assert model.archive_page(paths, "", 1, 2) == (
        3,
        3,
        ["2026-12-10 07:00:00\turl-c\tc.mp4\t30\tAuthor"],
    )
    assert model.archive_page(paths, "author", 0, 30) == (
        3,
        2,
        [
            "2026-12-10 10:00:00\turl-a\ta.mp4\t10\tAuthor",
            "2026-12-10 07:00:00\turl-c\tc.mp4\t30\tAuthor",
        ],
    )
    assert model.archive_page(paths, "nothing", 0, 30) == (3, 0, [])


def test_archive_page_index_is_reused_invalidated_and_stays_in_file_order(tmp_path):
    paths = root(tmp_path)
    paths.archive.write_text(
        "2026-12-10 10:00:00\turl-a\ta.mp4\t10\tAuthor\n"
        "2026-12-10 09:00:00\turl-b\tb.mp4\t20\tOther\n",
        encoding="utf-8",
    )

    first = model.archive_index(paths)
    assert len(first) == 2
    assert model.archive_page(paths, "", 0, 1) == (
        2, 2, ["2026-12-10 10:00:00\turl-a\ta.mp4\t10\tAuthor"],
    )
    assert model.archive_index(paths) is first

    with paths.archive.open("a", encoding="utf-8", newline="") as handle:
        handle.write("2026-12-10 11:00:00\turl-c\tc.mp4\t30\tNew\n")
    assert model.archive_page(paths, "", 0, 2) == (
        3,
        3,
        [
            "2026-12-10 10:00:00\turl-a\ta.mp4\t10\tAuthor",
            "2026-12-10 09:00:00\turl-b\tb.mp4\t20\tOther",
        ],
    )
    assert model.archive_page(paths, "", 1, 2) == (
        3, 3, ["2026-12-10 11:00:00\turl-c\tc.mp4\t30\tNew"],
    )
    # The index obeys the file's physical order; it does not sort or reverse.
    assert model.archive_page(paths, "", 0, 3)[2][0].startswith("2026-12-10 10:00:00")
    assert model.archive_page(paths, "", 1, 30) == (3, 3, [])


def test_snapshot_collects_the_records_lanes_and_run(tmp_path):
    paths = root(tmp_path)
    paths.queue.write_text("https://example.com/q1\n", encoding="utf-8")
    paths.clipboard.write_text("https://example.com/i1\n", encoding="utf-8")
    paths.fail.write_text("https://example.com/f1\nhttps://example.com/f2\n", encoding="utf-8")
    paths.skip.write_text("https://example.com/s1\n", encoding="utf-8")
    paths.offline.write_text("https://example.com/o1\n", encoding="utf-8")
    paths.paused.touch()
    (paths.logs / "lane1.log").write_text("dredge-yt 10 20 30\n", encoding="utf-8")
    (paths.logs / "run-20261210-120000.log").write_text(
        "[2026-12-10 12:00:00] dredge run - 1 links queued\n"
        "[12:00:05] OK|yt-dlp  https://example.com/q1  -> a.mp4\n",
        encoding="utf-8",
    )

    snap = model.snapshot(paths)

    assert snap.paused is True
    assert snap.running is False
    assert snap.queue == ("https://example.com/q1",)
    assert snap.clipboard == ("https://example.com/i1",)
    assert len(snap.fail) == 2
    assert snap.skip == ("https://example.com/s1",)
    assert snap.offline == ("https://example.com/o1",)
    assert [lane.slot for lane in snap.lanes] == [1]
    assert snap.run is not None and snap.run.counts == {"OK": 1}


def test_snapshot_reports_planning_only_while_the_engine_runs(tmp_path, monkeypatch):
    paths = root(tmp_path)
    paths.planning.write_text("2026-12-16 01:00:00\n", encoding="utf-8")
    monkeypatch.setattr(model, "running", lambda paths: True)
    assert model.snapshot(paths).planning is True
    monkeypatch.setattr(model, "running", lambda paths: False)
    assert model.snapshot(paths).planning is False


def test_search_reads_every_record_and_log_case_insensitively(tmp_path):
    paths = root(tmp_path)
    paths.archive.write_text(
        "2026-12-10 10:00:00\thttps://example.com/needle\ta.mp4\t10\tAuthor\n"
        "2026-12-10 09:00:00\thttps://example.com/other\tb.mp4\t20\tOther\n",
        encoding="utf-8",
    )
    paths.fail.write_text("https://example.com/fail-NEEDLE\n", encoding="utf-8")
    paths.skip.write_text("https://example.com/later-needle\n", encoding="utf-8")
    paths.offline.write_text("https://example.com/offline-needle\n", encoding="utf-8")
    paths.queue.write_text(
        "https://example.com/queue-needle\tFolder\n", encoding="utf-8"
    )
    run_log = paths.logs / "run-20261210-120000.log"
    lane_log = paths.logs / "lane1.log"
    run_log.write_text(
        "[12:00:00] OK|yt-dlp  https://example.com/queue-needle -> a.mp4\n",
        encoding="utf-8",
    )
    lane_log.write_text("needle in a lane log\n", encoding="utf-8")
    os.utime(run_log, (100, 100))
    os.utime(lane_log, (200, 200))

    matches, counts = model.search_all(paths, "NEEDLE")

    assert counts == {
        "downloads.tsv": 1, "fail.txt": 1, "later.txt": 1,
        "offline.txt": 1, "queue.txt": 1, "logs": 2,
    }
    assert [(match.source, match.line) for match in matches] == [
        ("downloads.tsv", 1),
        ("fail.txt", 1),
        ("later.txt", 1),
        ("offline.txt", 1),
        ("queue.txt", 1),
        ("logs/lane1.log", 1),
        ("logs/run-20261210-120000.log", 1),
    ]
    assert matches[0].text == (
        "2026-12-10 10:00:00\thttps://example.com/needle\ta.mp4\t10\tAuthor"
    )


def test_search_of_a_blank_query_or_missing_files_finds_nothing(tmp_path):
    paths = root(tmp_path)

    blank, blank_counts = model.search_all(paths, "   ")
    missing, missing_counts = model.search_all(paths, "anything")

    assert blank == []
    assert all(count == 0 for count in blank_counts.values())
    assert missing == []
    assert all(count == 0 for count in missing_counts.values())


def settings_for(tmp_path: Path) -> Settings:
    return Settings(
        root=tmp_path,
        destinations={
            "default": Destination("default", Path("E:/Downloads"), "creator"),
            "porn": Destination("porn", Path("E:/OTR/porn"), "flat"),
        },
        default_dest="default",
    )


def knowledge_for() -> Knowledge:
    rule = parse_rule("example.com dest=porn")
    return Knowledge(
        rules={rule.host: rule}, global_rule=SiteRule(host="*"), mirrors=MirrorTable()
    )


def test_folder_label_names_the_destination_or_the_tab_suffix(tmp_path):
    settings = settings_for(tmp_path)
    knowledge = knowledge_for()

    assert model.folder_label("https://example.com/x", knowledge, settings) == "(porn)"
    assert model.folder_label("https://other.com/x", knowledge, settings) == "(default)"
    assert model.folder_label(
        "https://other.com/x\tRicerice", knowledge, settings
    ) == "Ricerice"
    assert model.folder_label(
        "https://other.com/x\tE:\\OTR\\porn", knowledge, settings
    ) == "E:\\OTR\\porn"
    # a URL in the suffix is not a folder (Dredge ignores it too)
    assert model.folder_label(
        "https://example.com/x\thttps://example.com/x", knowledge, settings
    ) == "(porn)"


def test_a_clipboard_lines_third_field_is_the_referrer_not_the_folder(tmp_path):
    settings = settings_for(tmp_path)
    knowledge = knowledge_for()
    line = (
        "https://example.com/x\tHurry-Workshop\\119545702\t"
        "https://example.com/post/1"
    )

    assert model.folder_label(line, knowledge, settings) == "Hurry-Workshop\\119545702"
    assert model.clipboard_fields(line) == (
        "https://example.com/x",
        "Hurry-Workshop\\119545702",
        "https://example.com/post/1",
    )
    assert model.clipboard_fields("https://example.com/x") == (
        "https://example.com/x", "", "",
    )


def test_folder_label_without_settings_is_blank():
    assert model.folder_label("https://example.com/x", None, None) == ""


def test_destination_name_maps_a_finished_folder_back_to_its_destination(tmp_path):
    settings = settings_for(tmp_path)

    assert model.destination_name(r"E:\OTR\porn", settings) == "(porn)"
    assert model.destination_name(r"E:\Downloads\creator", settings) == "(default)"
    assert model.destination_name(r"D:\Elsewhere\folder", settings) == "folder"
    assert model.destination_name("", settings) == ""


def test_destination_relative_is_the_folder_below_the_destination_root(tmp_path):
    settings = settings_for(tmp_path)

    assert model.destination_relative(
        r"E:\Downloads\Hurry-Workshop\Yaoyorozu momo1\38.png",
        settings,
        is_file=True,
    ) == r"Hurry-Workshop\Yaoyorozu momo1"
    assert model.destination_relative(r"E:\Downloads", settings) == "(default)"
    assert model.destination_relative(r"E:\OTR\porn", settings) == "(porn)"
    assert model.destination_relative(
        r"D:\Elsewhere\folder\file.mp4", settings, is_file=True
    ) == "folder"

