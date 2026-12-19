"""Additional contracts for chunk identifiers and Markdown boundaries."""

import pytest

from src.ingestion.chunking import chunk_document, split_into_sections, split_long_section


@pytest.mark.parametrize("hashes", ["#######", "########"])
def test_heading_markers_above_six_levels_remain_in_the_section(hashes):
    text = f"# Policy\n{hashes} not a heading\nDetails"

    assert split_into_sections(text) == [text]


def test_windows_line_endings_produce_the_same_sections_as_unix():
    text = "# First\r\nBody\r\n## Second\r\nMore"

    # Section boundaries use normalized newlines after splitting into lines.
    assert split_into_sections(text) == ["# First\nBody", "## Second\nMore"]


def test_short_headings_merge_and_ids_remain_contiguous():
    text = "\n".join(f"## Section {number}" for number in range(1001))

    chunks = chunk_document("company/policy.md", "general", text)

    # Seven three-word headings reach the minimum size in each chunk.
    assert len(chunks) == 143
    assert chunks[0].chunk_id == "company/policy.md#000"
    assert chunks[-1].chunk_id == "company/policy.md#142"
    assert "## Section 1000" in chunks[-1].text


def test_chunk_ids_continue_past_three_digits():
    # Each section must meet the minimum to remain a separate chunk.
    text = "\n".join(f"## Section {number}\n" + "word " * 20 for number in range(1001))

    chunks = chunk_document("company/policy.md", "general", text)

    assert chunks[999].chunk_id == "company/policy.md#999"
    # Three digits are a minimum width, so IDs remain unique after 999.
    assert chunks[1000].chunk_id == "company/policy.md#1000"


def test_a_single_long_line_remains_whole():
    line = "word " * 50

    assert split_long_section(line, max_words=5) == [line]
