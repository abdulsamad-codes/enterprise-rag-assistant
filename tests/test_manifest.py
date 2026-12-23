import csv
import re
from collections import Counter
from pathlib import Path

import pytest

from src.ingestion.departments import department_for

from src.ingestion.manifest import (
    PageCandidate,
    DEFAULT_SELECTION_TARGETS,
    build_manifest,
    file_sha256,
    real_word_count,
    select_pages,
    write_manifest,
)


@pytest.mark.parametrize(
    "text, expected",
    [
        ("", 0),
        ("one two three", 3),
    ],
)
def test_counts_plain_text(text, expected):
    assert real_word_count(text) == expected


@pytest.mark.parametrize(
    "text, expected",
    [
        ("---\ntitle: X\n---\nhello world", 2),
        ("hello\n---\nworld", 2),
        ("---\ntitle: x\nhello", 3),
    ],
)
def test_front_matter_and_horizontal_rules_are_handled(text, expected):
    assert real_word_count(text) == expected


@pytest.mark.parametrize(
    "text, expected",
    [
        ("[Docs](https://x.com)", 0),
        ("- [Docs](https://x.com)", 0),
        ("See [Docs](https://x.com) for more", 4),
    ],
)
def test_links_are_counted_only_when_part_of_real_text(text, expected):
    assert real_word_count(text) == expected


@pytest.mark.parametrize(
    "text, expected",
    [
        ("{{< note >}}\nreal text", 2),
        ("## Title\nsome text", 3),
        ("a\r\nb", 2),
    ],
)
def test_templates_markdown_symbols_and_line_endings_are_handled(text, expected):
    assert real_word_count(text) == expected


@pytest.mark.parametrize(
    "text, expected",
    [
        ("one  two\tthree\n", 3),
        ("- item one", 2),
        ("   \n\n", 0),
        ("| a | b |\n| --- | --- |", 2),
    ],
)
def test_whitespace_markers_and_tables_are_handled(text, expected):
    assert real_word_count(text) == expected


@pytest.mark.parametrize(
    "text, expected",
    [
        ("---\r\ntitle: x\r\n---\r\nhello", 1),
        ("---\na: b\n---\nhello\n---\nworld", 2),
        ("---\n---\ntext", 1),
    ],
)
def test_front_matter_edge_cases_are_handled(text, expected):
    assert real_word_count(text) == expected


@pytest.mark.parametrize(
    "text, expected",
    [
        ("[Docs](https://x.com) and [More](https://y.com)", 3),
        ("[A](x) real sentence follows [B](y)", 5),
        ("+ [Docs](https://x.com)", 0),
    ],
)
def test_link_lines_with_real_text_are_counted(text, expected):
    assert real_word_count(text) == expected


@pytest.mark.parametrize(
    "text, expected",
    [
        ("don't stop", 2),
        ("visit https://handbook.gitlab.com/handbook/ today", 3),
        ("use my_var_name here", 3),
        ("well-known fact", 2),
    ],
)
def test_words_are_whitespace_separated(text, expected):
    assert real_word_count(text) == expected


@pytest.mark.parametrize(
    "text, expected",
    [
        ("[](https://x.com/page) word", 1),
        ("[→](https://x.com/page) next", 1),
    ],
)
def test_link_urls_never_count_as_words(text, expected):
    assert real_word_count(text) == expected


def test_sha256_of_known_text(tmp_path):
    file = tmp_path / "a.md"
    file.write_bytes(b"hello")

    assert file_sha256(file) == "2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824"


def test_sha256_normalizes_line_endings(tmp_path):
    unix_file = tmp_path / "unix.md"
    windows_file = tmp_path / "windows.md"
    unix_file.write_bytes(b"a\nb\n")
    windows_file.write_bytes(b"a\r\nb\r\n")

    assert file_sha256(unix_file) == file_sha256(windows_file)


def test_sha256_differs_for_different_text(tmp_path):
    first_file = tmp_path / "first.md"
    second_file = tmp_path / "second.md"
    first_file.write_bytes(b"first")
    second_file.write_bytes(b"second")

    assert file_sha256(first_file) != file_sha256(second_file)


def test_sha256_handles_utf8_text(tmp_path):
    file = tmp_path / "cafe.md"
    file.write_bytes("café".encode("utf-8"))

    assert file_sha256(file) == "850f7dc43910ff890f8879c0ed26fe697c93a067ad93a7d50f466a7028a9bf4e"
    assert file_sha256(file) == file_sha256(file)


def test_sha256_missing_file_raises_file_not_found(tmp_path):
    with pytest.raises(FileNotFoundError):
        file_sha256(tmp_path / "missing.md")


def test_select_pages_filters_short_pages_and_sorts_deterministically():
    candidates = [
        PageCandidate("people/z.md", "people", 200, "z"),
        PageCandidate("people/short.md", "people", 149, "short"),
        PageCandidate("finance/f.md", "finance", 180, "f"),
        PageCandidate("people/a.md", "people", 180, "a"),
    ]

    selected = select_pages(candidates, targets={"people": 2, "finance": 1})

    assert [candidate.source_path for candidate in selected] == [
        "finance/f.md",
        "people/a.md",
        "people/z.md",
    ]


def test_select_pages_is_independent_of_input_order():
    candidates = [
        PageCandidate("people/b.md", "people", 180, "b"),
        PageCandidate("people/a.md", "people", 180, "a"),
    ]

    forward = select_pages(candidates, targets={"people": 1})
    reversed_order = select_pages(reversed(candidates), targets={"people": 1})

    assert forward == reversed_order
    assert forward[0].source_path == "people/a.md"


def test_select_pages_rejects_insufficient_eligible_pages():
    candidates = [PageCandidate("people/a.md", "people", 149, "a")]

    with pytest.raises(ValueError):
        select_pages(candidates, targets={"people": 1})


def test_write_manifest_writes_sorted_csv(tmp_path):
    output_path = tmp_path / "data-manifest.csv"
    rows = [
        PageCandidate("people/z.md", "people", 200, "z"),
        PageCandidate("finance/a.md", "finance", 200, "a"),
    ]

    write_manifest(rows, output_path)

    assert b"\r\n" not in output_path.read_bytes()
    assert output_path.read_text(encoding="utf-8") == (
        "source_path,department,sha256\n"
        "finance/a.md,finance,a\n"
        "people/z.md,people,z\n"
    )


def test_build_manifest_uses_mapped_eligible_pages(tmp_path):
    source_root = tmp_path / "handbook"
    output_path = tmp_path / "docs" / "data-manifest.csv"
    eligible_page = source_root / "people-group" / "page.md"
    short_page = source_root / "people-group" / "short.md"
    unmapped_page = source_root / "security" / "page.md"
    eligible_page.parent.mkdir(parents=True)
    unmapped_page.parent.mkdir(parents=True)
    eligible_page.write_text("word " * 150, encoding="utf-8")
    short_page.write_text("short", encoding="utf-8")
    unmapped_page.write_text("word " * 200, encoding="utf-8")

    selected = build_manifest(
        source_root,
        output_path,
        targets={"people": 1, "engineering": 0, "finance": 0, "general": 0, "onboarding": 0},
    )

    assert [candidate.source_path for candidate in selected] == ["people-group/page.md"]
    assert output_path.read_text(encoding="utf-8").startswith("source_path,department,sha256\n")


@pytest.mark.parametrize("reverse", [False, True])
def test_select_pages_spreads_picks_across_subfolders(reverse):
    paths = ["a/x1.md", "a/x2.md", "a/x3.md", "b/y1.md"]
    candidates = [PageCandidate(path, "engineering", 150, "hash") for path in paths]
    if reverse:
        candidates.reverse()

    selected = select_pages(candidates, targets={"engineering": 2})

    assert [page.source_path for page in selected] == ["a/x1.md", "b/y1.md"]


def test_select_pages_spreads_nested_topics_and_continues_after_small_groups():
    paths = [
        "engineering/a/one/1.md", "engineering/a/one/2.md",
        "engineering/a/two/1.md", "engineering/b/1.md",
    ]
    candidates = [PageCandidate(path, "engineering", 150, "hash") for path in paths]

    selected = select_pages(candidates, targets={"engineering": 3})

    assert [page.source_path for page in selected] == [paths[0], paths[2], paths[3]]
    assert len(select_pages(candidates, targets={"engineering": 4})) == 4


def test_select_pages_keeps_root_pages_and_filters_before_spreading():
    candidates = [
        PageCandidate("_index.md", "general", 150, "root"),
        PageCandidate("a/short.md", "general", 149, "short"),
        PageCandidate("b/page.md", "general", 150, "page"),
    ]
    assert select_pages(candidates, targets={"general": 2}) == (candidates[0], candidates[2])
    assert select_pages(candidates, targets={"general": 0}) == ()
    with pytest.raises(ValueError):
        select_pages(candidates, targets={"general": -1})


def _committed_manifest_rows():
    # Locate the committed fixture relative to this file, independent of the shell directory.
    manifest = Path(__file__).resolve().parents[1] / "docs" / "data-manifest.csv"
    with manifest.open(encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        assert reader.fieldnames == ["source_path", "department", "sha256"]
        return list(reader)


def test_committed_manifest_has_valid_unique_sorted_rows_and_department_counts():
    rows = _committed_manifest_rows()
    paths = [row["source_path"] for row in rows]
    assert paths == sorted(set(paths))
    assert Counter(row["department"] for row in rows) == dict(DEFAULT_SELECTION_TARGETS)
    for row in rows:
        assert department_for(row["source_path"]) == row["department"]
        assert re.fullmatch(r"[0-9a-f]{64}", row["sha256"])


def test_committed_manifest_matches_copied_data_when_present():
    data_root = Path(__file__).resolve().parents[1] / "data"
    # A clean clone has no ignored dataset; row validation above must still run there.
    if not data_root.exists():
        pytest.skip("Local data/ dataset is absent")
    for row in _committed_manifest_rows():
        # The department is an access boundary; retain the original path below it.
        path = data_root / row["department"] / row["source_path"]
        assert path.is_file(), f"Missing manifest file: {path}"
        assert file_sha256(path) == row["sha256"], f"Hash mismatch: {path}"
        assert real_word_count(path.read_text(encoding="utf-8")) >= 150
