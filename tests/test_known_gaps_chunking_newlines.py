"""Record paragraph packing differences between Windows and Unix text."""

import pytest

from src.ingestion.chunking import split_long_section


@pytest.mark.xfail(strict=True, reason="CRLF paragraph breaks are not recognized by split_long_section")
def test_windows_paragraphs_respect_the_word_limit():
    pieces = split_long_section("one two\r\n\r\nthree four", max_words=2)

    # Compare words so the test does not require a particular output newline style.
    assert [piece.split() for piece in pieces] == [["one", "two"], ["three", "four"]]
