"""Long paragraphs, code blocks and Windows line endings in split_long_section."""

import itertools
import random

import pytest

from src.ingestion.chunking import chunk_document, split_into_sections, split_long_section


def test_lines_of_a_long_paragraph_are_packed_up_to_the_limit():
    # Lines are grouped like paragraphs are: one piece per line would make tiny chunks.
    assert split_long_section("a b\nc d\ne f\ng h", max_words=4) == ["a b\nc d", "e f\ng h"]


def test_a_paragraph_that_fits_keeps_its_lines_together():
    # Only an oversized paragraph is cut, so a short list never loses its introduction.
    text = "one two three\n\nfour five\nsix seven"

    assert split_long_section(text, max_words=4) == ["one two three", "four five\nsix seven"]


def test_a_long_line_stays_whole_between_split_neighbours():
    text = "a b\none two three four five\nc d"

    assert split_long_section(text, max_words=3) == ["a b", "one two three four five", "c d"]


def test_a_code_block_is_not_cut_at_its_lines():
    block = "```\none two\nthree four\n```"

    assert split_long_section(f"a b\n\n{block}\n\nc d", max_words=3) == ["a b", block, "c d"]


def test_text_touching_a_long_code_block_is_split_but_the_block_is_not():
    # Without a blank line the text and the block are one paragraph.
    text = "a b\nc d\n```\none two\n\nthree four\n```"

    pieces = split_long_section(text, max_words=2)

    assert pieces[:2] == ["a b", "c d"]
    assert pieces[2:] == ["```\none two\n\nthree four\n```"]


def test_an_unclosed_code_block_is_split_like_ordinary_text():
    # Real pages contain unmatched fences. Treating the rest of the page as code would put
    # all of it in one enormous chunk.
    text = "```\none two\n\nthree four\n\nfive six"

    pieces = split_long_section(text, max_words=3)

    assert len(pieces) == 3


def test_every_word_of_a_code_block_counts_toward_the_limit():
    # Two fences and three words fill the limit, so nothing more fits beside the block.
    block = "```\na\nb\nc\n```"

    assert split_long_section(f"{block}\n\nd", max_words=5) == [block, "d"]


def test_windows_line_endings_do_not_change_the_pieces():
    text = "a b\n\nc d\ne f\ng h\n\n```\ni\n\nj\n```"

    assert split_long_section(text.replace("\n", "\r\n"), max_words=4) == split_long_section(
        text, max_words=4
    )


def test_windows_text_gives_the_same_chunks_as_unix_text():
    text = "# A\n" + "word word\n" * 30 + "\n```\n" + "x y\n\n" * 20 + "```\n\n" + "end " * 25

    unix = chunk_document("a.md", "general", text, max_words=25)
    windows = chunk_document("a.md", "general", text.replace("\n", "\r\n"), max_words=25)

    assert windows == unix
    assert len(unix) > 1


@pytest.mark.parametrize("seed", range(20))
def test_splitting_loses_nothing_and_only_blocks_or_single_lines_exceed_the_limit(seed):
    rng = random.Random(seed)
    # Numbered words show at once whether any word was lost, repeated or reordered.
    numbers = iter(range(10_000))

    def line():
        return " ".join(f"w{next(numbers)}" for _ in range(rng.randint(1, 14)))

    def paragraph():
        lines = [line() for _ in range(rng.randint(1, 6))]
        if rng.random() < 0.3:
            lines = ["```", *lines, "", line(), "```"]
        return "\n".join(lines)

    text = "\n\n".join(paragraph() for _ in range(12))

    pieces = split_long_section(text, max_words=10)

    assert " ".join(pieces).split() == text.split()
    for piece in pieces:
        assert piece.count("```") % 2 == 0
        is_one_line = "\n" not in piece
        is_one_block = piece.startswith("```") and piece.endswith("```") and piece.count("```") == 2
        assert len(piece.split()) <= 10 or is_one_line or is_one_block


def _numbered(name, count):
    return " ".join(f"{name}{number}" for number in range(count))


# Each line opens and closes its own backticks, so it starts no code block.
@pytest.mark.parametrize("marker", ["```a```", "  ```a```", "```a``` and text", "````a````"])
# 500 words would stay whole as a code block; 2,000 would pass the hard limit.
@pytest.mark.parametrize("paragraphs", [5, 20])
def test_a_line_that_closes_its_own_backticks_is_not_a_fence(marker, paragraphs):
    prose = "\n\n".join(_numbered(f"p{number}x", 100) for number in range(paragraphs))
    text = f"{marker}\n\n{prose}\n\n{marker}"

    pieces = split_long_section(text, max_words=300)

    assert max(len(piece.split()) for piece in pieces) <= 300
    assert " ".join(pieces).split() == text.split()


def test_a_heading_after_a_self_closing_line_starts_a_section():
    text = "# One\n```a```\n# Two\ntext"

    assert split_into_sections(text) == ["# One\n```a```", "# Two\ntext"]


def test_a_self_closing_line_inside_a_block_does_not_end_the_block():
    text = "```\n```a```\n# comment\n```\n# Two"

    assert split_into_sections(text) == ["```\n```a```\n# comment\n```", "# Two"]


def _code_block(words):
    # The two fences count as words; ten words a line, with blank lines between them.
    lines = [_numbered(f"c{start}x", min(10, words - 2 - start)) for start in range(0, words - 2, 10)]
    return "```\n" + "\n\n".join(lines) + "\n```"


def test_a_code_block_at_the_hard_limit_stays_whole():
    block = _code_block(1000)
    assert len(block.split()) == 1000

    assert split_long_section(block, max_words=300) == [block]


@pytest.mark.parametrize("words", [1001, 18_000])
def test_a_code_block_over_the_hard_limit_is_cut_between_lines(words):
    block = _code_block(words)

    pieces = split_long_section(block, max_words=300)

    assert max(len(piece.split()) for piece in pieces) <= 300
    # Every line survives whole and in order.
    lines = [line for piece in pieces for line in piece.split("\n") if line]
    assert lines == [line for line in block.split("\n") if line]


def test_a_line_at_the_hard_limit_stays_whole():
    line = _numbered("w", 1000)

    assert split_long_section(line, max_words=300) == [line]


@pytest.mark.parametrize("template", ["{}", "```\n{}\n```", "before\n{}\nafter"])
def test_a_line_over_the_hard_limit_is_cut_between_words(template):
    text = template.format(_numbered("w", 20_000))

    pieces = split_long_section(text, max_words=300)

    assert max(len(piece.split()) for piece in pieces) <= 300
    assert " ".join(pieces).split() == text.split()


def test_cutting_a_long_line_keeps_its_spacing():
    line = "  " + "\t ".join(f"w{number}" for number in range(1500)) + "  "

    pieces = split_long_section(line, max_words=300)

    assert len(pieces) == 5
    assert "".join(pieces) == line


def test_an_indented_code_block_stays_whole():
    # Code inside a list item is indented.
    block = "  ```\n  one two\n\n  three four\n  ```"

    assert split_long_section(block, max_words=3) == [block]


@pytest.mark.parametrize("block_words, sizes", [(995, [1000]), (996, [5, 996])])
def test_a_short_first_section_joins_only_up_to_the_hard_limit(block_words, sizes):
    # The two headings, five words together, join first. Then the code block may join them.
    text = f"# Short start\n# Code\n{_code_block(block_words)}"

    chunks = chunk_document("a.md", "general", text)

    assert [len(chunk.text.split()) for chunk in chunks] == sizes


def test_a_short_piece_does_not_push_a_chunk_over_the_hard_limit():
    text = f"# Short\n# Code\n{_code_block(995)}\n# End\nlast words"

    chunks = chunk_document("a.md", "general", text)

    assert max(len(chunk.text.split()) for chunk in chunks) <= 1000
    assert " ".join(chunk.text for chunk in chunks).split() == text.split()


@pytest.mark.parametrize("text", ["a\x00b c", "```\na\x00b\n\nc\n```", "a\x00\n\n\x00b"])
def test_a_null_character_is_ordinary_text(text):
    assert split_long_section(text, max_words=300) == [text]


@pytest.mark.parametrize("text", ["\n".join(lines) for lines in itertools.product(["", "a"], repeat=6)])
def test_blank_lines_at_any_position_are_kept(text):
    # Every arrangement of six empty and filled lines, all within the limit.
    assert split_long_section(text, max_words=300) == [text]
