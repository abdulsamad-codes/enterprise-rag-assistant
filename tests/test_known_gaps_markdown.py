"""Strict specifications for Markdown boundary gaps."""

import pytest

from src.ingestion.chunking import extract_title, split_into_sections, strip_front_matter
from src.ingestion.manifest import real_word_count


@pytest.mark.xfail(strict=True, reason="A quoted whitespace title is treated as a usable title")
def test_whitespace_only_quoted_title_is_missing():
    assert extract_title('---\ntitle: "   "\n---\nBody') is None


def test_indented_delimiter_is_not_treated_as_front_matter():
    text = " ---\ntitle: hidden\n---\nBody"

    # Both readers should agree that the first delimiter is not at column zero.
    assert strip_front_matter(text) == text
    assert real_word_count(text) == 3


@pytest.mark.xfail(strict=True, reason="A shorter fence closes a longer backtick fence")
def test_shorter_backtick_fence_inside_example_does_not_end_it():
    example = "# Example\n````markdown\n```python\n# code heading\n```\n````"

    assert split_into_sections(example + "\n## Next\nBody") == [example, "## Next\nBody"]


@pytest.mark.xfail(strict=True, reason="A fence with an info string is mistaken for a closing fence")
def test_fence_with_info_string_does_not_close_an_open_example():
    example = "# Example\n```python\n```not-a-close\n# code heading\n```"

    assert split_into_sections(example + "\n## Next\nBody") == [example, "## Next\nBody"]
