"""Record a word-count gap for Markdown link destinations."""

import pytest

from src.ingestion.manifest import real_word_count


@pytest.mark.xfail(strict=True, reason="A link-only line with parentheses in its URL is counted as text")
def test_link_only_line_with_parentheses_in_url_has_no_real_words():
    # Balanced parentheses are valid in Markdown URLs, so the entire line is a link.
    assert real_word_count("[Guide](https://example.test/policy_(draft))") == 0
