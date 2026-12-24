import pytest

from src.ingestion.chunking import (
    Chunk,
    chunk_document,
    extract_title,
    split_into_sections,
    split_long_section,
    strip_front_matter,
)


def test_each_heading_starts_a_new_section():
    # Each heading starts a new section because a section is a natural unit of meaning.
    text = "# Title\nintro\n## A\ntext a\n## B\ntext b"

    assert split_into_sections(text) == [
        "# Title\nintro",
        "## A\ntext a",
        "## B\ntext b",
    ]


def test_hash_lines_inside_code_blocks_are_not_headings():
    # Shell comments inside a code fence belong to the example, not a new section.
    text = "# Setup\n\n```\n# install dependencies\npip install x\n```\ndone"

    assert split_into_sections(text) == [text]


def test_hash_without_a_space_is_not_a_heading():
    # A hashtag is plain text, so it must not split the current section.
    text = "# A\n#hashtag\ntext"

    assert split_into_sections(text) == [text]


def test_paragraphs_are_packed_until_the_word_limit():
    # Keep whole paragraphs together while preventing the next one from exceeding the limit.
    section = (
        "one two three four five\n\n"
        "six seven eight nine ten\n\n"
        "eleven twelve thirteen fourteen fifteen"
    )

    assert split_long_section(section, max_words=10) == [
        "one two three four five\n\nsix seven eight nine ten",
        "eleven twelve thirteen fourteen fifteen",
    ]


def test_a_paragraph_longer_than_the_limit_is_kept_whole():
    # Preserve a paragraph's meaning even when it exceeds the soft word limit.
    section = "one two three four five six seven eight nine ten eleven twelve"

    assert split_long_section(section, max_words=5) == [section]


def test_chunk_document_labels_every_piece():
    # Preserve source identity and department labels for citations and access filtering.
    chunks = chunk_document(
        source_path="finance/expenses.md",
        department="finance",
        text="# Expenses\n" + "expense " * 20 + "\n## Travel\n" + "travel " * 20,
    )

    assert len(chunks) == 2
    assert [chunk.chunk_id for chunk in chunks] == [
        "finance/expenses.md#000",
        "finance/expenses.md#001",
    ]
    assert all(chunk.department == "finance" for chunk in chunks)
    assert all(chunk.document_id == "finance/expenses.md" for chunk in chunks)
    assert [chunk.text for chunk in chunks] == [
        "# Expenses\n" + "expense " * 20,
        "## Travel\n" + "travel " * 20,
    ]


@pytest.mark.parametrize("department", ["", "Finance", "hr", "unknown"])
def test_chunk_document_rejects_unknown_departments(department):
    # Reject invalid labels before they can enter storage and break access filtering.
    with pytest.raises(ValueError):
        chunk_document("a/b.md", department, "# T\ntext")


def test_front_matter_is_removed():
    # Page metadata must not become searchable answer text; preserve the actual body.
    text = '---\ntitle: "Expenses"\n---\n# Expenses\nintro'

    assert strip_front_matter(text) == "# Expenses\nintro"


def test_text_without_front_matter_is_unchanged():
    # Ordinary document content must pass through without alteration.
    text = "# Expenses\nintro"

    assert strip_front_matter(text) == text


def test_unclosed_front_matter_is_left_alone():
    # Without a closing delimiter, removing the opening block could destroy real content.
    text = "---\nsome text\n# Heading\nmore"

    assert strip_front_matter(text) == text


def test_only_the_first_closing_delimiter_ends_front_matter():
    # A later horizontal rule belongs to the body and must not extend the metadata block.
    text = '---\ntitle: "Expenses"\n---\n# Expenses\nintro\n---\nmore'

    assert strip_front_matter(text) == "# Expenses\nintro\n---\nmore"


def test_empty_text_is_unchanged():
    # An empty page has no front matter or body to remove.
    assert strip_front_matter("") == ""


def test_delimiter_with_extra_text_does_not_close_front_matter():
    # A delimiter prefix is not a whole delimiter line, so preserve the unclosed input.
    text = "---\ntitle: x\n--- not a delimiter\nmore"

    assert strip_front_matter(text) == text


def test_horizontal_rule_without_opening_front_matter_is_unchanged():
    # A delimiter later in ordinary content cannot make the page start with metadata.
    text = "# Expenses\nintro\n---\nmore"

    assert strip_front_matter(text) == text


def test_chunk_document_excludes_front_matter_from_chunk_text():
    # The pipeline must use the stripper so metadata never becomes a searchable chunk.
    chunks = chunk_document(
        source_path="finance/expenses.md",
        department="finance",
        text='---\ntitle: "Expenses"\n---\n# Expenses\nintro',
    )

    assert [chunk.text for chunk in chunks] == ["# Expenses\nintro"]


def test_chunk_document_skips_blank_line_after_front_matter():
    # Real handbook pages leave a blank line after front matter; it must not become an empty chunk.
    chunks = chunk_document(
        source_path="finance/expenses.md",
        department="finance",
        text='---\ntitle: "Expenses"\n---\n\n# Expenses\nintro',
    )

    # Numbering must start at #000 on the first real content, not on the skipped blank text.
    assert [(chunk.chunk_id, chunk.text) for chunk in chunks] == [
        ("finance/expenses.md#000", "# Expenses\nintro")
    ]


def test_chunk_document_returns_no_chunks_for_whitespace_only_body():
    # A page with nothing but metadata has no searchable content, so no chunk should exist.
    chunks = chunk_document(
        source_path="finance/expenses.md",
        department="finance",
        text='---\ntitle: "Expenses"\n---\n\n  \n',
    )

    assert chunks == []


def test_chunk_document_copies_front_matter_title_to_every_chunk():
    # Use multiple headings to verify the title is copied to every generated chunk.
    text = '---\ntitle: "Expenses"\n---\n# Expenses\n' + "expense " * 20 + "\n## Travel\n" + "travel " * 20

    chunks = chunk_document("finance/expenses.md", "finance", text)

    assert len(chunks) == 2
    assert all(chunk.title == "Expenses" for chunk in chunks)


def test_chunk_document_uses_the_main_heading_without_front_matter():
    # A citation must name its document, so a page without metadata still gets a title.
    text = "# Expenses\n" + "expense " * 20 + "\n## Travel\n" + "travel " * 20

    chunks = chunk_document("finance/expenses.md", "finance", text)

    assert len(chunks) == 2
    assert all(chunk.title == "Expenses" for chunk in chunks)


def test_chunk_document_uses_the_main_heading_when_front_matter_has_no_title():
    # Other metadata must not be taken for a title.
    text = "---\nweight: 10\n---\n# Expenses\n" + "expense " * 20 + "\n## Travel\n" + "travel " * 20

    chunks = chunk_document("finance/expenses.md", "finance", text)

    assert len(chunks) == 2
    assert all(chunk.title == "Expenses" for chunk in chunks)


def test_chunk_defaults_title_to_none():
    # Direct callers may omit optional page metadata when constructing a chunk.
    chunk = Chunk("a.md#000", "a.md", "finance", "text")

    assert chunk.title is None


def test_extract_title_removes_surrounding_quotes():
    # Citation titles should contain the value, not its YAML quote markers.
    text = '---\ntitle: "Expenses"\n---\n# Expenses\nintro'
    assert extract_title(text) == "Expenses"


def test_extract_title_accepts_an_unquoted_title():
    # Plain scalar titles are valid metadata too.
    text = "---\ntitle: Expenses\n---\n# Expenses\nintro"
    assert extract_title(text) == "Expenses"


def test_extract_title_without_front_matter_returns_none():
    # A body heading must not be guessed to be the metadata title.
    assert extract_title("# Expenses\nintro") is None


def test_extract_title_without_a_title_field_returns_none():
    # Other metadata does not establish a page title.
    assert extract_title("---\nweight: 10\n---\nintro") is None


def test_extract_title_ignores_title_lines_in_the_body():
    # Search only the closed metadata block so body text cannot supply a fake title.
    assert extract_title("---\nweight: 10\n---\ntitle: Fake") is None


def test_extract_title_from_empty_text_returns_none():
    # An empty document has no title to report.
    assert extract_title("") is None


def test_extract_title_ignores_subtitle_metadata():
    # Only the exact title key defines the citation title.
    text = "---\nsubtitle: Nope\n---\nbody"
    assert extract_title(text) is None


def test_extract_title_removes_single_quotes():
    # Single-quoted YAML scalars should behave like double-quoted titles.
    assert extract_title("---\ntitle: 'Expenses'\n---\nbody") == "Expenses"


def test_extract_title_preserves_colons_in_quoted_titles():
    # A colon inside a quoted title belongs to the title value.
    text = '---\ntitle: "Time off: policy"\n---\nbody'
    assert extract_title(text) == "Time off: policy"


def test_extract_title_rejects_unclosed_front_matter():
    # An opening delimiter without a closing delimiter is ordinary document text.
    text = "---\ntitle: Expenses\nbody with no closing line"
    assert extract_title(text) is None


def test_extract_title_rejects_empty_title():
    # An empty metadata value is not a usable citation title.
    assert extract_title('---\ntitle: ""\n---\nbody') is None

def test_short_chunk_merges_into_the_next_chunk():
    # A long first chunk distinguishes forward merging from backward merging.
    text = "# First\n" + "first " * 20 + "\n## Brief\nnote\n## Next\n" + "next " * 20

    chunks = chunk_document("policy.md", "general", text)

    assert len(chunks) == 2
    assert "Brief" not in chunks[0].text
    assert chunks[1].text.index("Brief") < chunks[1].text.index("Next")


def test_trailing_short_chunk_merges_into_the_previous_chunk():
    text = "# Policy\n" + "policy " * 20 + "\n## End\nNote"

    chunks = chunk_document("policy.md", "general", text)

    assert len(chunks) == 1
    assert chunks[0].text.index("Policy") < chunks[0].text.index("End")


def test_a_document_of_only_short_chunks_keeps_all_content_in_order():
    text = "# First\nOne\n## Second\nTwo\n## Third\nThree"

    chunks = chunk_document("policy.md", "general", text)

    # Repeated forward merges must not discard intermediate sections.
    assert len(chunks) == 1
    assert chunks[0].text.split() == text.split()


def test_a_single_short_chunk_is_kept_without_a_neighbour():
    text = "# Policy\nBrief"

    chunks = chunk_document("policy.md", "general", text)

    assert [(chunk.chunk_id, chunk.text) for chunk in chunks] == [("policy.md#000", text)]


def test_chunk_ids_are_contiguous_after_merging():
    text = (
        "# First\n" + "first " * 20
        + "\n## Brief\nnote\n## Next\n" + "next " * 20
        + "\n## Last\n" + "last " * 20
    )

    chunks = chunk_document("policy.md", "general", text)

    # Number the final chunks so citations have no gaps after merging.
    assert [chunk.chunk_id for chunk in chunks] == [
        "policy.md#000", "policy.md#001", "policy.md#002"
    ]


def test_merged_chunk_keeps_the_document_title_and_department():
    text = '---\ntitle: "Expense Policy"\n---\n# Intro\nBrief\n## Rules\n' + "rule " * 20

    chunks = chunk_document("finance/expenses.md", "finance", text)

    assert len(chunks) == 1
    assert chunks[0].title == "Expense Policy"
    assert chunks[0].department == "finance"
    assert chunks[0].document_id == "finance/expenses.md"


def test_a_chunk_at_twenty_words_is_not_merged():
    # The threshold is strictly below twenty whitespace-separated words.
    text = "# First\n" + "first " * 18 + "\n## Second\n" + "second " * 18

    chunks = chunk_document("policy.md", "general", text)

    assert len(chunks) == 2

def test_repeated_chunking_produces_the_same_ids_for_the_same_content():
    text = "# Intro\nBrief\n## Rules\n" + "rule " * 20

    first = chunk_document("policy.md", "general", text)
    # Another document between runs must not affect this document's IDs.
    chunk_document("other.md", "general", "# Other\n" + "other " * 20)
    second = chunk_document("policy.md", "general", text)

    assert [(chunk.chunk_id, chunk.text) for chunk in first] == [
        (chunk.chunk_id, chunk.text) for chunk in second
    ]
