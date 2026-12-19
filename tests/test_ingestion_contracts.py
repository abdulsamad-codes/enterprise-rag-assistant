"""Contracts for mapping paths and preparing manifest data."""

import csv
import hashlib
from pathlib import Path

import pytest

from src.core.chunk_store import ChunkStore
from src.ingestion.departments import department_for
from src.ingestion.ingest import ingest
from src.ingestion.manifest import PageCandidate, file_sha256, real_word_count, select_pages


@pytest.mark.parametrize(
    "path",
    ["finance/readmes-archive/page.md", "finance/jihu-support-tools/page.md"],
)
def test_exclusions_apply_to_whole_path_segments(path):
    assert department_for(path) == "finance"


def test_indented_template_lines_do_not_count_as_words():
    assert real_word_count("  {{< note >}}\nReal words") == 2


def test_inline_link_counts_its_label_without_its_url():
    assert real_word_count("Read [the guide](https://example.test/path) today") == 4


def test_hash_normalizes_mixed_windows_and_unix_line_endings(tmp_path):
    page = tmp_path / "page.md"
    page.write_bytes(b"one\r\ntwo\nthree\r\n")

    expected = hashlib.sha256(b"one\ntwo\nthree\n").hexdigest()
    assert file_sha256(page) == expected


def test_custom_minimum_word_count_controls_eligibility():
    short = PageCandidate("people/a.md", "people", 9, "a")
    eligible = PageCandidate("people/b.md", "people", 10, "b")

    assert select_pages([short, eligible], {"people": 1}, minimum_words=10) == (eligible,)


def test_selection_returns_sorted_paths_even_when_targets_are_reversed():
    finance = PageCandidate("finance/a.md", "finance", 150, "a")
    people = PageCandidate("people/b.md", "people", 150, "b")

    assert select_pages([people, finance], {"people": 1, "finance": 1}) == (finance, people)


@pytest.mark.parametrize(
    "source, department",
    [
        ("finance/../private.md", "finance"),
        ("security/private.md", "general"),
        ("finance/expenses.md", "general"),
        ("finance/expenses.md", "../outside"),
    ],
)
def test_unsafe_manifest_rows_are_rejected_before_page_access(
    tmp_path, monkeypatch, source, department
):
    manifest = tmp_path / "manifest.csv"
    with manifest.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["source_path", "department", "sha256"])
        writer.writerow([source, department, "unused"])

    def forbid_page_read(_path, *args, **kwargs):
        # The manifest is opened separately. Any page read here is already too late.
        raise AssertionError("Unsafe page was read")

    monkeypatch.setattr(Path, "read_text", forbid_page_read)
    store = ChunkStore(":memory:")
    try:
        with pytest.raises(ValueError):
            ingest(manifest, tmp_path / "data", store)
        assert store.count() == 0
    finally:
        store.close()
