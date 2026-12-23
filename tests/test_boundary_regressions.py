"""Regression cases for boundaries and interactions between project components."""

import csv
import sqlite3

import pytest

from src import cli
from src.core.chunk_store import ChunkStore
from src.core.config import KNOWN_DEPARTMENTS, ROLE_DEPARTMENTS
from src.ingestion.chunking import (
    Chunk,
    chunk_document,
    extract_title,
    split_into_sections,
    split_long_section,
    strip_front_matter,
)
from src.ingestion.ingest import ingest
from src.ingestion.manifest import PageCandidate, build_manifest, select_pages
from src.retrieval.bm25 import BM25Index


def _chunk(chunk_id, document_id, department, text):
    return Chunk(chunk_id, document_id, department, text)


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_removing_front_matter_preserves_body_line_endings(newline):
    body = f"# Policy{newline}First line{newline}Second line{newline}"
    text = f"---{newline}title: Policy{newline}---{newline}{body}"

    assert strip_front_matter(text) == body
    assert extract_title(text) == "Policy"


@pytest.mark.parametrize("level", range(1, 7))
def test_each_supported_heading_level_starts_a_section(level):
    heading = "#" * level + " Policy"

    assert split_into_sections(f"Intro\n{heading}\nDetails") == [
        "Intro",
        f"{heading}\nDetails",
    ]


def test_heading_after_fenced_example_starts_a_new_section():
    example = "# Setup\n```shell\n# command comment\necho hi\n```"

    assert split_into_sections(f"{example}\n## Next\nMore") == [
        example,
        "## Next\nMore",
    ]


def test_unclosed_fence_keeps_following_hash_lines_in_example():
    text = "# Example\n```python\n# comment\n## still code"

    assert split_into_sections(text) == [text]


@pytest.mark.parametrize(
    "limit, expected",
    [
        (2, ["one two", "three four"]),
        (3, ["one two", "three four"]),
        (4, ["one two\n\nthree four"]),
    ],
)
def test_paragraph_packing_respects_exact_word_boundary(limit, expected):
    assert split_long_section("one two\n\nthree four", limit) == expected


def test_document_numbers_only_nonblank_pieces():
    chunks = chunk_document(
        "people/page.md",
        "people",
        "---\ntitle: Leave\n---\n\n# First\ntext\n## Second\nmore",
    )

    assert [(chunk.chunk_id, chunk.title) for chunk in chunks] == [
        ("people/page.md#000", "Leave"),
    ]


def test_document_custom_limit_splits_between_paragraphs():
    chunks = chunk_document("a.md", "general", "one two\n\nthree four", max_words=2)

    # The minimum-size merge reunites these short paragraphs after splitting.
    assert [chunk.text for chunk in chunks] == ["one two\n\nthree four"]
    assert [chunk.chunk_id for chunk in chunks] == ["a.md#000"]


def test_selection_does_not_consume_quota_with_ineligible_pages():
    short = PageCandidate("people/a.md", "people", 149, "short")
    eligible = PageCandidate("people/b.md", "people", 150, "eligible")

    assert select_pages([short, eligible], {"people": 1}) == (eligible,)


def test_manifest_build_skips_excluded_paths_and_non_markdown_files(tmp_path):
    root = tmp_path / "handbook"
    for path in ["finance/readmes/person.md", "finance/valid.md", "finance/other.txt"]:
        page = root / path
        page.parent.mkdir(parents=True, exist_ok=True)
        page.write_text("word " * 150, encoding="utf-8")

    targets = {"finance": 1, "engineering": 0, "general": 0, "onboarding": 0, "people": 0}
    selected = build_manifest(root, tmp_path / "manifest.csv", targets=targets)

    assert [page.source_path for page in selected] == ["finance/valid.md"]


def test_manifest_build_does_not_write_when_quota_cannot_be_met(tmp_path):
    output = tmp_path / "manifest.csv"

    targets = {"finance": 1, "engineering": 0, "general": 0, "onboarding": 0, "people": 0}
    with pytest.raises(ValueError, match="Not enough eligible pages"):
        build_manifest(tmp_path / "missing", output, targets=targets)

    assert not output.exists()


def test_store_rolls_back_when_replacement_collides_with_another_document():
    store = ChunkStore(":memory:")
    first = _chunk("a#000", "a", "finance", "original")
    second = _chunk("b#000", "b", "people", "other")
    collision = _chunk("b#000", "a", "finance", "replacement")
    try:
        store.replace_document("a", [first])
        store.replace_document("b", [second])

        with pytest.raises(sqlite3.IntegrityError):
            store.replace_document("a", [collision])

        assert store.count() == 2
        assert store.get_chunks(KNOWN_DEPARTMENTS) == [first, second]
    finally:
        store.close()


def test_store_treats_sql_metacharacters_as_document_data():
    store = ChunkStore(":memory:")
    document_id = "x' OR 1=1 --"
    original = _chunk("normal#000", "normal", "finance", "keep")
    special = _chunk("special#000", document_id, "finance", "first")
    replacement = _chunk("special#001", document_id, "finance", "second")
    try:
        store.replace_document("normal", [original])
        store.replace_document(document_id, [special])
        store.replace_document(document_id, [replacement])

        assert store.get_chunks(frozenset({"finance"})) == [original, replacement]
    finally:
        store.close()


def test_store_rejects_mixed_valid_and_invalid_chunks_without_changes():
    store = ChunkStore(":memory:")
    original = _chunk("a#000", "a", "finance", "original")
    replacement = [
        _chunk("a#001", "a", "finance", "valid"),
        _chunk("a#002", "a", "unknown", "invalid"),
    ]
    try:
        store.replace_document("a", [original])

        with pytest.raises(ValueError):
            store.replace_document("a", replacement)

        assert store.get_chunks(KNOWN_DEPARTMENTS) == [original]
    finally:
        store.close()


@pytest.mark.parametrize("role", ROLE_DEPARTMENTS)
def test_search_results_follow_each_role_policy(role):
    chunks = [
        _chunk(f"{department}#000", department, department, "shared policy")
        for department in sorted(KNOWN_DEPARTMENTS)
    ]
    index = BM25Index(chunks)

    results = index.search("shared", ROLE_DEPARTMENTS[role], k=len(chunks))

    assert {chunk_id for chunk_id, _ in results} == {
        f"{department}#000" for department in ROLE_DEPARTMENTS[role]
    }


def test_bm25_without_length_penalty_scores_equal_term_counts_equally():
    index = BM25Index(
        [
            _chunk("short", "a", "general", "leave"),
            _chunk("long", "b", "general", "leave one two three"),
        ],
        b=0,
    )

    assert index.score("leave", "short") == pytest.approx(index.score("leave", "long"))


def test_bm25_combines_distinct_query_term_scores():
    index = BM25Index(
        [
            _chunk("a", "a", "general", "leave policy"),
            _chunk("b", "b", "general", "expense policy"),
        ]
    )

    expected = index.score("leave", "a") + index.score("policy", "a")
    assert index.score("leave policy", "a") == pytest.approx(expected)


def test_unknown_department_is_rejected_even_with_an_empty_index():
    with pytest.raises(ValueError):
        BM25Index([]).search("", frozenset({"unknown"}))


def test_cli_rejects_unknown_role_before_opening_database(tmp_path, monkeypatch):
    def unexpected_store(_path):
        pytest.fail("Database must not be opened for an unknown role")

    monkeypatch.setattr(cli, "ChunkStore", unexpected_store)

    assert cli.main(["ask", "--role", "admin", "--db", str(tmp_path / "db"), "policy"]) == 2


def _manifest_with_page(tmp_path, source_path, department):
    data_root = tmp_path / "data"
    page = data_root / department / source_path
    page.parent.mkdir(parents=True, exist_ok=True)
    page.write_text("Private content", encoding="utf-8")
    manifest = tmp_path / "manifest.csv"
    with manifest.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["source_path", "department", "sha256"])
        writer.writerow([source_path, department, "unused"])
    return manifest, data_root


@pytest.mark.parametrize(
    "source_path, department",
    [
        ("security/private.md", "general"),
        ("finance/expenses.md", "general"),
        ("finance/../private.md", "general"),
    ],
)
def test_ingest_rejects_unmapped_mismatched_or_traversing_manifest_paths(
    tmp_path, source_path, department
):
    # A real file ensures rejection comes from path policy rather than a missing file.
    manifest, data_root = _manifest_with_page(tmp_path, source_path, department)
    store = ChunkStore(":memory:")
    try:
        with pytest.raises(ValueError):
            ingest(manifest, data_root, store)

        assert store.count() == 0
    finally:
        store.close()
