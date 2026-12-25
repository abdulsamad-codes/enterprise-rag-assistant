"""Urdu text as people write it: joined to numbers and Latin words, and typed on any keyboard.

The example texts are made up. Every search here also has hidden pages with the same words.
"""

import pytest

from src.ingestion.chunking import Chunk
from src.retrieval.bm25 import BM25Index
from src.retrieval.tokenizer import tokenize


def _found(question, *texts):
    """The texts a reader of "general" finds, best first, among better placed hidden pages."""
    visible = [Chunk(f"v{n}", "v.md", "general", text) for n, text in enumerate(texts)]
    # More than k copies, with IDs that sort first: cutting before hiding would leave nothing.
    hidden = [
        Chunk(f"a{n}-{copy}", "a.md", "finance", text)
        for n, text in enumerate([*texts, question])
        for copy in range(12)
    ]
    results = BM25Index(hidden + visible).search(question, frozenset({"general"}), k=10)
    ids = [chunk_id for chunk_id, _ in results]

    assert [chunk_id for chunk_id in ids if not chunk_id.startswith("v")] == []
    return [texts[int(chunk_id[1:])] for chunk_id in ids]


# --- A number or a Latin word joined to an Urdu word ---

JOINED = [
    # Urdu writes a year with a hamza and usually no space: "2026" + "ء".
    ("2026", "یہ پالیسی ۲۰۲۶ء میں منظور ہوئی"),
    ("2026", "یہ پالیسی 2026ء میں منظور ہوئی"),
    ("۲۰۲۶", "یہ پالیسی 2026ء میں منظور ہوئی"),
    ("۲۰۲۶ء", "The policy was approved in 2026."),
    # The number comes after the word, and between two words.
    ("2000", "آرڈیننس2000 کے تحت"),
    ("آرڈیننس", "آرڈیننس2000 کے تحت"),
    ("کسٹم", "ایکٹ1969کسٹم"),
    ("1969", "ایکٹ1969کسٹم"),
    # Latin words, on both sides.
    ("hr", "HRپالیسی سب کے لیے ہے"),
    ("پالیسی", "HRپالیسی سب کے لیے ہے"),
    ("hr", "پالیسیHR سب کے لیے ہے"),
    ("HRپالیسی", "ہماری پالیسی"),
    # Invisible marks that editors put between the two scripts: U+200C and U+200F.
    ("2026", "یہ پالیسی 2026\u200cء میں منظور ہوئی"),
    ("hr", "HR\u200fپالیسی سب کے لیے ہے"),
]


@pytest.mark.parametrize(("question", "page"), JOINED)
def test_a_number_or_latin_word_joined_to_urdu_is_found(question, page):
    assert _found(question, "سفر کے اخراجات", page) == [page]


def test_the_page_of_the_right_year_comes_first():
    # Both pages have the hamza that follows a year, so only the number tells them apart.
    old, new = "بجٹ 2025ء کا خلاصہ", "بجٹ 2026ء کا خلاصہ"

    assert _found("بجٹ ۲۰۲۶ء", old, new)[0] == new


@pytest.mark.parametrize(
    ("code", "text"),
    [
        ("pkr5000", "PKR5000ہے"),
        ("401k", "401kپلان"),
        ("401k", "پلان401k"),
        # Urdu digits in a code.
        ("401k", "۴۰۱kپلان"),
    ],
)
def test_a_code_joined_to_urdu_is_found_whole(code, text):
    assert code in tokenize(text)
    assert _found(code, text) == [text]
    # Only the letters or the digits of a code are something else.
    for part in ("pkr", "5000", "401", "k"):
        assert _found(part, text) == []


@pytest.mark.parametrize(
    ("text", "tokens"),
    [
        ("401k", ["401k"]),
        ("PKR5000", ["pkr5000"]),
        ("۴۰۱k", ["401k"]),
        # The accent makes this text leave the short way for plain English.
        ("Café2", ["cafe2"]),
        ("ملازم", ["ملازم"]),
        # Vowel marks and U+200C stand inside a word and do not end it.
        ("مُلازِم", ["ملازم"]),
        ("ملا\u200cزم", ["ملازم"]),
    ],
)
def test_codes_and_urdu_words_stay_whole(text, tokens):
    assert tokenize(text) == tokens


# --- The letter U+06BE ---

# Escapes, because the three letters look alike: U+06BE is the letter of the correct spelling,
# U+0647 is on Arabic keyboards, and U+06C1 is the other Urdu "h".
TWO_EYED, ARABIC, GOAL = "\u06be", "\u0647", "\u06c1"
WORDS = [
    "\u0686\u06be\u0679\u06cc",  # leave (from work)
    "\u06af\u06be\u0646\u0679\u06d2",  # hours
    "\u0628\u06be\u0631\u062a\u06cc",  # hiring
    "\u0645\u062c\u06be\u06d2",  # to me
]


@pytest.mark.parametrize("typed_as", [ARABIC, GOAL], ids=["U+0647", "U+06C1"])
@pytest.mark.parametrize("word", WORDS)
def test_a_word_with_the_two_eyed_h_is_found_however_it_is_typed(word, typed_as):
    typed = word.replace(TWO_EYED, typed_as)
    assert typed != word

    assert _found(typed, "سفر کے اخراجات", word) == [word]
    assert _found(word, "سفر کے اخراجات", typed) == [typed]


def test_a_question_typed_with_one_h_finds_the_right_page_first():
    leave = "سالانہ چھٹی کی پالیسی: ہر ملازم کو بیس دن کی چھٹی ملتی ہے۔"
    travel = "سفر کی پالیسی: ہر ملازم رسید جمع کروائے۔"
    question = "چھٹی کی پالیسی کیا ہے؟"
    assert TWO_EYED in question
    typed = question.replace(TWO_EYED, ARABIC).replace(GOAL, ARABIC)

    assert _found(typed, travel, leave)[0] == leave
    assert _found("چھٹی".replace(TWO_EYED, ARABIC), travel, leave) == [leave]
