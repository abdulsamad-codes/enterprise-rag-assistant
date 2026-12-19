"""Record how numbered link lists affect page selection."""

import pytest

from src.ingestion.manifest import real_word_count


@pytest.mark.xfail(strict=True, reason="Numbered link-only lines are counted as real words")
def test_numbered_link_only_line_does_not_count_toward_page_minimum():
    # Numbered lists contain navigation links in the handbook too.
    assert real_word_count("1. [Leave policy](https://example.test/leave)") == 0
