"""Chunk sizes for languages that put no spaces between words.

In these scripts two characters count as one word, so 300 words are 600 characters.
"""

import random

import pytest

from src.ingestion.chunking import chunk_document, count_words

# A few characters of each script. The marks belong to the letter before them.
SCRIPTS = {
    "chinese": list("员工请假政策公司说明年度"),
    "japanese": list("休暇申請のルール") + ["か\u3099"],
    "thai": ["น", "โ", "ย", "บ", "า", "ที่", "กั", "พ"],
}


def _text(script, characters, seed=1):
    return "".join(random.Random(seed).choices(SCRIPTS[script], k=characters))


def _chunks(text):
    return [chunk.text for chunk in chunk_document("a.md", "general", text)]


@pytest.mark.parametrize("script", SCRIPTS)
def test_paragraphs_without_spaces_respect_the_word_limit(script):
    # Ten paragraphs of 100 words: three fit in a chunk of 300.
    paragraphs = [_text(script, 200, seed) for seed in range(10)]

    chunks = _chunks("\n\n".join(paragraphs))

    assert len(chunks) == 4
    assert "\n\n".join(chunks) == "\n\n".join(paragraphs)


@pytest.mark.parametrize("script", SCRIPTS)
def test_a_line_without_spaces_over_the_hard_limit_is_cut(script):
    # 10,000 words in one line. Today it counts as one word and stays whole.
    text = _text(script, 20_000)

    chunks = _chunks(text)

    assert len(chunks) == 34
    assert "".join(chunks) == text


def test_a_cut_never_separates_a_mark_from_its_letter():
    text = "ที่" * 5_000

    for chunk in _chunks(text):
        assert chunk.replace("ที่", "") == ""


def test_a_line_without_spaces_at_the_hard_limit_stays_whole():
    assert len(_chunks(_text("chinese", 2_000))) == 1
    assert len(_chunks(_text("chinese", 2_002))) > 1


def test_long_unspaced_sections_are_not_joined():
    # Each section counts as two words today, too short to stand alone, so a whole page
    # becomes one chunk.
    sections = [
        f"# {_text('chinese', 4)}\n{_text('chinese', 100, seed)}" for seed in range(6)
    ]

    assert _chunks("\n".join(sections)) == sections


def test_mixed_text_counts_both_kinds_of_words():
    # 100 English words and 200 Chinese characters are 200 words, so no two fit together.
    paragraph = "word " * 100 + _text("chinese", 200)

    assert _chunks(f"{paragraph}\n\n{paragraph}") == [paragraph, paragraph]


def test_scripts_with_spaces_are_counted_by_spaces():
    # Urdu and French put spaces between words, so they follow the same rule as English.
    for word in ("چھٹی", "règlement"):
        paragraph = " ".join([word] * 150)

        assert len(_chunks(f"{paragraph}\n\n{paragraph}")) == 1
        assert len(_chunks(f"{paragraph}\n\n{paragraph} {word}")) == 2


@pytest.mark.parametrize(
    ("text", "words"),
    [
        ("", 0),
        ("  \n ", 0),
        ("Expense policy, 2026 - v2", 5),
        ("چھٹی کی پالیسی", 3),
        ("请", 1),
        ("请假政策", 2),
        ("请假政策说", 3),
        # Punctuation is not a word, and it does not join the letters around it.
        ("「请假」，政策。", 2),
        ("使用GitLab申请", 3),
        ("ที่ที่", 1),
        ("휴가를 신청", 3),
    ],
)
def test_count_words(text, words):
    assert count_words(text) == words
