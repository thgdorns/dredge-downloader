"""The automatic sidecar scan: links, the three-column clipboard, cleanup."""

import json
from pathlib import Path

from dredge import scan
from dredge.config import Paths, Settings


def root(tmp_path: Path) -> Paths:
    paths = Paths(tmp_path)
    paths.ensure()
    return paths


def test_extract_links_keeps_http_and_trims_punctuation():
    text = (
        "look https://example.com/a). and https://example.com/b?x=1, "
        "twice https://example.com/a; mailto:nope@example.com"
    )

    assert scan.extract_links(text) == [
        "https://example.com/a",
        "https://example.com/b?x=1",
    ]


def test_extract_links_decodes_html_entities():
    text = '<a href="https://example.com/a?x=1&amp;y=2">x</a>'

    assert scan.extract_links(text) == ["https://example.com/a?x=1&y=2"]


def test_extract_links_keeps_a_fragment_outside_the_anchor_tag():
    """Patreon's rich editor renders a pasted MEGA key after the closing tag."""
    text = (
        '<p><a href="https://mega.nz/file/OVxknYzY" target="_blank">'
        "https://mega.nz/file/OVxknYzY</a>"
        "#FiR_HIJqwxHPz5xOOr4BfAr2x_hNQyVTaVnKIq8eVEk</p>"
    )

    assert scan.extract_links(text) == [
        "https://mega.nz/file/OVxknYzY#FiR_HIJqwxHPz5xOOr4BfAr2x_hNQyVTaVnKIq8eVEk",
    ]


def test_extract_links_drops_the_fragmentless_copy_of_a_fragment_link():
    text = (
        '<a href="https://mega.nz/file/OVxknYzY">https://mega.nz/file/OVxknYzY</a> '
        "https://mega.nz/file/OVxknYzY#key_123 other "
        "https://example.com/page"
    )

    assert scan.extract_links(text) == [
        "https://mega.nz/file/OVxknYzY#key_123",
        "https://example.com/page",
    ]


def test_extract_links_accepts_bare_domains_and_adds_https():
    text = (
        "look mega.nz/folder/rUtWgSyT#key). and "
        "mediafire.com/folder/kyd995ipbxa7i, mailto:nope@example.com"
    )

    assert scan.extract_links(text) == [
        "https://mega.nz/folder/rUtWgSyT#key",
        "https://mediafire.com/folder/kyd995ipbxa7i",
    ]


def test_extract_links_keeps_a_fragment_after_a_bare_anchor_text():
    text = (
        '<p><a href="https://mega.nz/file/OVxknYzY" target="_blank">'
        "mega.nz/file/OVxknYzY</a>#FiR_HIJqwxHPz5xOOr4BfAr2x_hNQyVTaVnKIq8eVEk</p>"
    )

    assert scan.extract_links(text) == [
        "https://mega.nz/file/OVxknYzY#FiR_HIJqwxHPz5xOOr4BfAr2x_hNQyVTaVnKIq8eVEk",
    ]


def test_bare_links_in_json_and_description_are_staged(tmp_path):
    paths = root(tmp_path)
    dest = tmp_path / "dest"
    folder = dest / "creator" / "1"
    folder.mkdir(parents=True)
    sidecar = folder / "photo.jpg.json"
    sidecar.write_text(
        json.dumps({"content": "<p>mega.nz/folder/abc#key</p>"}),
        encoding="utf-8",
    )
    description = folder / "post.description"
    description.write_text(
        "Post mediafire.com/folder/xyz\n", encoding="utf-8"
    )

    result = scan.consume(
        paths, [(sidecar, True), (description, True)],
        dest_root=dest, referrer="https://example.com/post/1",
        remove=lambda _paths: (0, []),
    )

    assert result.scanned == 2
    assert result.links == 2
    relative = str(Path("creator") / "1")
    assert set(paths.clipboard.read_text(encoding="utf-8").splitlines()) == {
        f"https://mega.nz/folder/abc#key\t{relative}\thttps://example.com/post/1",
        f"https://mediafire.com/folder/xyz\t{relative}\thttps://example.com/post/1",
    }


def test_json_body_reads_content_or_description():
    assert scan.json_body('{"content": "<p>one</p>"}') == "<p>one</p>"
    assert scan.json_body('{"description": "two"}') == "two"
    assert scan.json_body('{"comment": "<p>three</p>"}') == "<p>three</p>"
    assert scan.json_body('{"attachments": [{"url": "https://x/a.jpg"}]}') is None
    assert scan.json_body("not json") is None


def test_json_dump_bodies_reads_post_content_not_attachments():
    dump = (
        "[pawchive][warning] something\n"
        + json.dumps([
            [2, {
                "content": "<p>https://example.com/a</p>",
                "description": "stale duplicate",
                "attachments": [{"url": "https://file.pawchive.pw/a.jpg"}],
            }],
            [3, {"url": "https://file.pawchive.pw/a.jpg"}],
        ])
    )

    assert scan.json_dump_bodies(dump) == ["<p>https://example.com/a</p>"]
    assert scan.json_dump_bodies("no json here") == []


def test_json_dump_folder_reads_the_kemono_creator_and_post_id():
    dump = (
        "[pawchive][warning] 139612144: Incomplete/Missing file import\n"
        + json.dumps([
            [2, {
                "id": "139612144",
                "category": "pawchive",
                "username": "7pupu",
                "content": "<p>https://mega.nz/file/x</p>",
            }],
            [3, {"id": "139612144", "category": "pawchive",
                 "url": "https://file.pawchive.pw/a.jpg"}],
        ])
    )

    assert scan.json_dump_folder(dump) == "7pupu\\139612144"
    other = json.dumps([[2, {
        "id": "1", "category": "twitter", "username": "x",
        "content": "<p>https://example.com/a</p>",
    }]])
    assert scan.json_dump_folder(other) == ""
    assert scan.json_dump_folder("no json here") == ""


def test_consume_bodies_stages_links_without_a_sidecar(tmp_path):
    paths = root(tmp_path)
    result = scan.consume_bodies(
        paths,
        ["<p>https://example.com/a and https://example.com/post/1</p>"],
        referrer="https://example.com/post/1",
        exclude=("https://mirror.example/post/1",),
    )

    assert result.links == 1
    assert result.scanned == 1
    assert result.removed == 0
    assert paths.clipboard.read_text(encoding="utf-8").splitlines() == [
        "https://example.com/a\t\thttps://example.com/post/1"
    ]


def test_sidecar_candidates_are_only_engine_sidecars(tmp_path):
    folder = tmp_path / "creator" / "1"
    media = folder / "photo.jpg"

    candidates = set(scan.sidecar_candidates([media]))

    assert media.with_name("photo.jpg.json") in candidates
    assert media.with_suffix(".description") in candidates
    assert media.with_suffix(".info.json") in candidates
    assert folder / "info.json" in candidates
    assert folder / "post.json" in candidates
    # An unrelated JSON in the same folder is never a candidate.
    assert folder / "Marika.upgrades.json" not in candidates


def test_is_sidecar_accepts_engine_metadata_only():
    assert scan.is_sidecar(Path("photo.jpg.json"))
    assert scan.is_sidecar(Path("post.description"))
    assert scan.is_sidecar(Path("info.json"))
    assert scan.is_sidecar(
        Path("FeminizationModSFW.jar.json"), {"FeminizationModSFW.jar"}
    )
    assert not scan.is_sidecar(Path("Marika.upgrades.json"))
    assert not scan.is_sidecar(
        Path("Marika.upgrades.json"), {"Marika.upgrades.json"}
    )
    assert not scan.is_sidecar(Path("notes.txt"))


def test_a_description_is_not_its_own_sidecar(tmp_path):
    media = tmp_path / "creator" / "notes.description"

    assert media not in set(scan.sidecar_candidates([media]))


def test_a_scan_stages_link_folder_and_referrer_then_recycles(tmp_path):
    paths = root(tmp_path)
    dest = tmp_path / "dest"
    folder = dest / "Hurry-Workshop" / "119545702"
    folder.mkdir(parents=True)
    post = "https://pawchive.pw/patreon/user/1/post/119545702"
    sidecar = folder / "photo.jpg.json"
    sidecar.write_text(json.dumps({
        "content": "<p>https://example.com/one and https://example.com/two</p>",
        "attachments": [{"url": "https://file.pawchive.pw/data/a.jpg"}],
        "file": {"url": "https://file.pawchive.pw/data/b.jpg"},
    }), encoding="utf-8")
    description = folder / "post.description"
    description.write_text(
        "A post\n"
        f"{post}\n"
        "2026-01-01\n\n"
        "https://example.com/three\n",
        encoding="utf-8",
    )
    removed: list[Path] = []

    def remove(paths_to_remove: list[Path]) -> tuple[int, list[str]]:
        for path in paths_to_remove:
            path.unlink()
            removed.append(path)
        return len(paths_to_remove), []

    result = scan.consume(
        paths,
        [(sidecar, False), (description, False)],
        dest_root=dest,
        referrer=post,
        remove=remove,
    )

    assert result.scanned == 2
    assert result.removed == 2
    assert result.failed == 0
    assert set(removed) == {sidecar, description}
    assert not sidecar.exists() and not description.exists()
    relative = str(Path("Hurry-Workshop") / "119545702")
    assert set(paths.clipboard.read_text(encoding="utf-8").splitlines()) == {
        f"https://example.com/one\t{relative}\t{post}",
        f"https://example.com/two\t{relative}\t{post}",
        f"https://example.com/three\t{relative}\t{post}",
    }
    # attachment/file URLs are the files already on disk, never links to queue
    assert "file.pawchive.pw" not in paths.clipboard.read_text(encoding="utf-8")
    # the .description header is the referrer, not a link it hands out
    assert "https://pawchive.pw/patreon/user/1/post/119545702\t" not in (
        paths.clipboard.read_text(encoding="utf-8")
    )


def test_a_kept_description_is_read_but_stays_on_disk(tmp_path):
    paths = root(tmp_path)
    dest = tmp_path / "dest"
    folder = dest / "creator" / "1"
    folder.mkdir(parents=True)
    description = folder / "1_post.description"
    description.write_text(
        "A text-only post\nhttps://example.com/post/1\n\n"
        "https://example.com/more\n",
        encoding="utf-8",
    )

    result = scan.consume(
        paths, [(description, True)],
        dest_root=dest, referrer="https://example.com/post/1",
        remove=lambda _paths: (0, []),     # must not be called
    )

    assert result.scanned == 1
    assert result.kept == 1
    assert result.removed == 0
    assert description.exists()
    line = paths.clipboard.read_text(encoding="utf-8").strip()
    assert line == (
        f"https://example.com/more\t{Path('creator') / '1'}\t"
        "https://example.com/post/1"
    )


def test_the_same_link_and_context_is_one_clipboard_line(tmp_path):
    paths = root(tmp_path)
    dest = tmp_path / "dest"
    folder = dest / "creator" / "1"
    folder.mkdir(parents=True)
    first = folder / "a.jpg.json"
    second = folder / "b.jpg.json"
    body = json.dumps({"content": "<p>https://example.com/a</p>"})
    first.write_text(body, encoding="utf-8")
    second.write_text(body, encoding="utf-8")

    result = scan.consume(
        paths, [(first, True), (second, True)],
        dest_root=dest, referrer="https://example.com/post/1",
        remove=lambda _paths: (0, []),
    )

    assert result.scanned == 2
    assert result.links == 1
    lines = paths.clipboard.read_text(encoding="utf-8").splitlines()
    assert lines == [
        (
            f"https://example.com/a\t{Path('creator') / '1'}\t"
            "https://example.com/post/1"
        )
    ]

    # A second scan finds nothing new, even if the sidecars were kept.
    again = scan.consume(
        paths, [(first, True)],
        dest_root=dest, referrer="https://example.com/post/1",
        remove=lambda _paths: (0, []),
    )
    assert again.scanned == 1
    assert again.links == 0


def test_the_mirror_url_is_not_staged_as_a_link(tmp_path):
    """A queued kemono URL downloads from pawchive; neither is a handed-out link."""
    paths = root(tmp_path)
    dest = tmp_path / "dest"
    folder = dest / "creator" / "1"
    folder.mkdir(parents=True)
    sidecar = folder / "a.jpg.json"
    sidecar.write_text(json.dumps({
        "content": (
            "<p>https://mirror.example/post/1 and "
            "https://queued.example/post/1 and https://example.com/more</p>"
        ),
    }), encoding="utf-8")

    scan.consume(
        paths, [(sidecar, True)],
        dest_root=dest,
        referrer="https://queued.example/post/1",
        exclude=("https://mirror.example/post/1",),
        remove=lambda _paths: (0, []),
    )

    lines = paths.clipboard.read_text(encoding="utf-8").splitlines()
    assert lines == [
        (
            f"https://example.com/more\t{Path('creator') / '1'}\t"
            "https://queued.example/post/1"
        )
    ]


def test_scan_links_is_off_by_default(tmp_path):
    paths = root(tmp_path)
    settings = Settings.load(paths)

    assert scan.enabled(settings) is False
    settings.scan_links = "on"
    assert scan.enabled(settings) is True
    settings.scan_links = "off"
    assert scan.enabled(settings) is False
