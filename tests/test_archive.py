from dredge.archive import Row, append_row, parse_row, read_rows


def test_parse_round_trip():
    row = parse_row("2026-01-01 00:00:00\texample.com/a\tA.mp4;B.mp4\t10;20")
    assert row == Row("2026-01-01 00:00:00", "example.com/a", ("A.mp4", "B.mp4"), (10, 20))


def test_legacy_three_column_row():
    row = parse_row("2026-01-01 00:00:00\texample.com/a\tA.mp4")
    assert row is not None and row.sizes == ()


def test_append_and_read(tmp_path):
    path = tmp_path / "downloads.tsv"
    append_row(path, Row("2026-01-01 00:00:00", "example.com/a", ("A.mp4",), (10,)))
    rows = list(read_rows(path))
    assert rows[0].names == ("A.mp4",)


def test_a_stored_mega_key_still_matches_its_keyless_seen_key(tmp_path):
    from dredge.archive import load_sets
    from dredge.sites import MirrorTable, SiteRule
    from dredge.urls import Knowledge

    path = tmp_path / "downloads.tsv"
    append_row(
        path,
        Row("2026-01-01 00:00:00", "mega.nz/file/abc#KEY", ("a.mp4",), (10,)),
    )
    knowledge = Knowledge({}, SiteRule(host="*"), MirrorTable())

    seen, _ = load_sets(path, knowledge)

    assert "mega.nz/file/abc#KEY" in seen      # the stored row as-is
    assert "mega.nz/file/abc" in seen           # the duplicate key


def test_a_manual_note_round_trips_in_the_sixth_column():
    from dredge.archive import format_row

    row = Row(
        "2026-01-01 00:00:00", "example.com/a", (), (), "Author",
        "Marked as done by the user",
    )
    line = format_row(row)

    assert line.split("\t")[5] == "Marked as done by the user"
    assert parse_row(line) == row
    assert format_row(parse_row(
        "2026-01-01 00:00:00\texample.com/a\tA.mp4\t10\tAuthor"
    )) == "2026-01-01 00:00:00\texample.com/a\tA.mp4\t10\tAuthor"
