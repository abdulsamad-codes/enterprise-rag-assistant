"""Additional boundary checks for contracts not covered by the original test files."""

import pytest

from src.core.chunk_store import ChunkStore
from src.core.config import KNOWN_DEPARTMENTS, ROLE_DEPARTMENTS
from src.ingestion.chunking import Chunk, chunk_document, extract_title
from src.ingestion.departments import DEPARTMENT_MAPPINGS, department_for
from src.ingestion.ingest import ingest
from src.ingestion.manifest import (
    PageCandidate,
    real_word_count,
    select_pages,
    write_manifest,
)
from src.retrieval.bm25 import BM25Index
from src.retrieval.tokenizer import tokenize


def _chunk(chunk_id: str, text: str, department: str = "engineering") -> Chunk:
    return Chunk(chunk_id, chunk_id, department, text)


@pytest.mark.parametrize("role", ROLE_DEPARTMENTS)
def test_every_role_policy_contains_only_known_departments(role):
    # Typed out on purpose: KNOWN_DEPARTMENTS is built from the role table, so
    # comparing the table with it would pass even for a made-up department.
    documented = {"onboarding", "general", "people", "finance", "engineering"}

    assert ROLE_DEPARTMENTS[role] <= documented


def test_role_department_values_cannot_be_mutated():
    with pytest.raises(AttributeError):
        ROLE_DEPARTMENTS["hr"].add("finance")


def test_department_mapping_is_read_only():
    with pytest.raises(TypeError):
        DEPARTMENT_MAPPINGS[("new-section",)] = "general"


def test_file_specific_department_mapping_overrides_its_parent():
    assert department_for("people-group/general-onboarding/tanewki-tips.md") == "people"


@pytest.mark.parametrize("path", ["finance/READMES/x.md", "finance/Jihu-Support/x.md"])
def test_excluded_department_paths_are_case_insensitive(path):
    with pytest.raises(ValueError):
        department_for(path)


@pytest.mark.parametrize("text", ["!!! ???", "---", "🙂 🚀"])
def test_word_count_ignores_pieces_without_alphanumeric_characters(text):
    assert real_word_count(text) == 0


def test_word_count_counts_non_ascii_alphanumeric_text():
    assert real_word_count("café 東京 42") == 3


def test_page_candidate_is_immutable():
    page = PageCandidate("people/page.md", "people", 150, "abc")

    with pytest.raises(AttributeError):
        page.words = 151


def test_selection_includes_page_exactly_at_minimum_word_limit():
    page = PageCandidate("people/page.md", "people", 150, "abc")

    assert select_pages([page], targets={"people": 1}, minimum_words=150) == (page,)


def test_selection_with_zero_quota_returns_no_pages():
    page = PageCandidate("people/page.md", "people", 150, "abc")

    assert select_pages([page], targets={"people": 0}) == ()


def test_write_manifest_rejects_duplicate_source_paths_before_creating_output(tmp_path):
    output_path = tmp_path / "nested" / "manifest.csv"
    duplicate = PageCandidate("people/page.md", "people", 150, "abc")

    with pytest.raises(ValueError, match="unique source paths"):
        write_manifest([duplicate, duplicate], output_path)

    assert not output_path.exists()


def test_chunk_is_immutable():
    chunk = _chunk("engineering/page.md#000", "text")

    with pytest.raises(AttributeError):
        chunk.text = "changed"


def test_extract_title_only_accepts_title_key_at_line_start():
    assert extract_title("---\n title: Indented\n---\nbody") is None


def test_chunk_document_repeats_ids_and_content_for_same_input():
    arguments = ("people/page.md", "people", "# Heading\nfirst\n## Next\nsecond")

    assert chunk_document(*arguments) == chunk_document(*arguments)


@pytest.mark.parametrize(
    "text, expected",
    [
        ("!!!", []),
        ("under_score", ["under", "score"]),
        ("can't", ["can", "t"]),
        ("café", ["cafe"]),
    ],
)
def test_tokenize_treats_punctuation_as_separators_and_ignores_accents(text, expected):
    assert tokenize(text) == expected


def test_chunk_store_reads_union_of_departments_in_stable_order():
    store = ChunkStore(":memory:")
    finance = _chunk("finance/a.md#000", "money", "finance")
    engineering = _chunk("engineering/b.md#000", "code")
    try:
        store.replace_document(finance.document_id, [finance])
        store.replace_document(engineering.document_id, [engineering])

        assert store.get_chunks(frozenset({"finance", "engineering"})) == [
            engineering,
            finance,
        ]
    finally:
        store.close()


def test_ingest_of_header_only_manifest_is_refused_and_stores_nothing(tmp_path):
    manifest = tmp_path / "manifest.csv"
    manifest.write_text("source_path,department,sha256\n", encoding="utf-8")
    store = ChunkStore(":memory:")
    try:
        # Refused since FR-14: unlisted pages are removed, so this would empty the store.
        with pytest.raises(ValueError, match="lists no pages"):
            ingest(manifest, tmp_path / "data", store)
        assert store.count() == 0
    finally:
        store.close()


def test_bm25_empty_corpus_has_no_search_results():
    index = BM25Index([])

    assert index.search("anything", KNOWN_DEPARTMENTS) == []


def test_bm25_scores_empty_chunk_as_zero_without_dividing_by_zero():
    index = BM25Index([_chunk("empty", "")])

    assert index.score("anything", "empty") == 0.0


def test_bm25_repeated_query_terms_do_not_increase_score():
    index = BM25Index([_chunk("a", "leave policy"), _chunk("b", "other words")])

    assert index.score("leave", "a") == index.score("leave leave leave", "a")


def test_bm25_search_returns_every_positive_match_when_k_exceeds_corpus_size():
    index = BM25Index([_chunk("a", "leave policy"), _chunk("b", "leave request")])

    results = index.search("leave", KNOWN_DEPARTMENTS, k=100)

    assert {chunk_id for chunk_id, _score in results} == {"a", "b"}
