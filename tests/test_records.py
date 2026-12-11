from dredge.records import read_lines, write_lines


def test_read_lines_handles_bom_comments_and_blanks(tmp_path):
    path = tmp_path / "skip.txt"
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

