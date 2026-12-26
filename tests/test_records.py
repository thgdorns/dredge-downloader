from dredge.records import (
    append_unique_lines,
    clipboard_queue_line,
    read_lines,
    replace_line,
    split_fields,
    write_lines,
)


def test_read_lines_handles_bom_comments_and_blanks(tmp_path):
    path = tmp_path / "later.txt"
    path.write_text("\ufeff# comment\n\nhttps://example.com/a\n  https://example.com/b  \n",
                    encoding="utf-8")
    assert read_lines(path) == ["https://example.com/a", "https://example.com/b"]


def test_missing_file_is_empty(tmp_path):
    assert read_lines(tmp_path / "nope.txt") == []


def test_write_lines_replaces_atomically_and_leaves_no_temp(tmp_path):
    target = tmp_path / 'queue.txt'
    write_lines(target, ['https://example.com/a', 'https://example.com/b'])

    assert target.read_bytes() == b'https://example.com/a\r\nhttps://example.com/b\r\n'
    assert not (tmp_path / 'queue.txt.tmp').exists()


def test_split_fields_reads_the_three_clipboard_columns():
    line = "https://example.com/a\tauthor\\post\thttps://example.com/post/1"

    assert split_fields(line) == (
        "https://example.com/a", "author\\post", "https://example.com/post/1",
    )
    assert split_fields("https://example.com/a") == ("https://example.com/a", "", "")
    assert split_fields("https://example.com/a\tSome Author") == (
        "https://example.com/a", "Some Author", "",
    )


def test_clipboard_queue_line_drops_the_referrer():
    line = "https://example.com/a\tauthor\\post\thttps://example.com/post/1"

    assert clipboard_queue_line(line) == "https://example.com/a\tauthor\\post"
    assert clipboard_queue_line(
        "https://example.com/a\t\thttps://example.com/post/1"
    ) == "https://example.com/a"
    assert clipboard_queue_line("https://example.com/a") == "https://example.com/a"


def test_replace_line_swaps_one_line_and_keeps_tabs(tmp_path):
    target = tmp_path / "queue.txt"
    write_lines(target, ["https://example.com/a", "https://example.com/b"])

    assert replace_line(
        target,
        "https://example.com/a",
        "https://example.com/a\tauthor\\post",
    ) is True

    assert read_lines(target) == [
        "https://example.com/a\tauthor\\post",
        "https://example.com/b",
    ]
    assert target.read_bytes().endswith(b"\r\n")
    assert not (tmp_path / "queue.txt.tmp").exists()


def test_replace_line_refuses_missing_or_multiline_edits(tmp_path):
    target = tmp_path / "fail.txt"
    write_lines(target, ["https://example.com/a"])

    assert replace_line(target, "https://example.com/gone", "https://example.com/b") is False
    assert replace_line(target, "https://example.com/a", "https://example.com/b\nc") is False
    assert replace_line(target, "https://example.com/a", "   ") is False
    assert read_lines(target) == ["https://example.com/a"]


def test_append_unique_lines_skips_what_the_file_already_has(tmp_path):
    target = tmp_path / "clipboard.txt"
    write_lines(target, ["https://example.com/a"])

    added = append_unique_lines(
        target,
        ["https://example.com/a", "https://example.com/b", "https://example.com/b"],
    )

    assert added == 1
    assert read_lines(target) == [
        "https://example.com/a", "https://example.com/b",
    ]

