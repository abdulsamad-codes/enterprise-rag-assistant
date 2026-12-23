"""Search matches the ordinary endings of a word, and searches the page title."""

import pytest

from src.core.config import KNOWN_DEPARTMENTS
from src.ingestion.chunking import Chunk
from src.retrieval import bm25
from src.retrieval.bm25 import BM25Index
from src.retrieval.tokenizer import tokenize, word_form


@pytest.mark.parametrize(
    "words",
    [
        "vendor vendors",
        "policy policies",
        "apply applies applied applying",
        "approve approves approved approving",
        "plan plans planned planning",
        "process processes processed processing",
        "control controls",
        "bill bills billed billing",
        "staff staffed staffing",
        "add adds added adding",
        "ask asks asked asking",
        "come comes coming",
        "time times timed timing",
        "type types typed typing",
        "sla slas",
    ],
)
def test_endings_of_one_word_share_a_form(words):
    assert len({word_form(word) for word in words.split()}) == 1


@pytest.mark.parametrize(
    "word",
    # Codes, numbers, and words too short to have a safe ending.
    ["sox", "401k", "hr", "aws", "2022", "1000", "360s", "s3", "w2s", "c02ktp5qvjs", "its"]
    # Words that only look as if they had an ending.
    + ["access", "status", "analysis", "string", "speed", "need", "this"],
)
def test_words_without_an_ending_are_left_alone(word):
    assert word_form(word) == word


@pytest.mark.parametrize(
    ("one", "other"),
    [
        ("policy", "police"),
        ("dri", "dried"),
        ("pos", "posed"),
        ("com", "coming"),
        ("car", "caring"),
        ("us", "using"),
        ("hr", "hrs"),
        ("401", "401k"),
        ("2022", "202"),
        ("process", "procession"),
    ],
)
def test_different_words_keep_different_forms(one, other):
    assert word_form(one) != word_form(other)


@pytest.mark.parametrize("word", ["", "s", "ed", "ing", "ies", "sing", "used", "ssss"])
def test_a_form_is_never_empty_unless_the_word_is(word):
    assert bool(word_form(word)) == bool(word)


def _chunk(chunk_id, text, title=None, department="general"):
    return Chunk(chunk_id, "page.md", department, text, title)


def _ids(index, question, departments=KNOWN_DEPARTMENTS, k=20):
    return [chunk_id for chunk_id, _ in index.search(question, departments, k)]


def test_a_question_finds_another_form_of_its_word():
    index = BM25Index([_chunk("a", "Approved vendors"), _chunk("b", "Office plants")])

    assert _ids(index, "approving a vendor") == ["a"]
    assert index.score("vendor", "a") == index.score("vendors", "a") > 0


def test_two_forms_of_one_word_in_a_question_count_once():
    index = BM25Index([_chunk("a", "vendor list"), _chunk("b", "other words")])

    assert index.score("vendor vendors", "a") == index.score("vendor", "a")


def test_codes_and_numbers_match_only_themselves():
    index = BM25Index(
        [
            _chunk("sox", "SOX controls"),
            _chunk("sock", "socks"),
            _chunk("401k", "401k plan"),
            _chunk("401", "room 401"),
            _chunk("dri", "the DRI decides"),
            _chunk("dried", "dried fruit"),
        ]
    )

    assert _ids(index, "SOX") == ["sox"]
    assert _ids(index, "401k") == ["401k"]
    assert _ids(index, "DRI") == ["dri"]


def test_a_word_found_only_in_the_page_title_is_a_match():
    index = BM25Index(
        [_chunk("a", "Ask your manager.", "Parental Leave"), _chunk("b", "Ask Finance.")]
    )

    assert _ids(index, "parental leave") == ["a"]


def test_the_title_counts_like_the_same_words_at_the_start_of_the_text():
    others = [_chunk("b", "leave request form"), _chunk("c", "expense report", "Travel")]
    titled = BM25Index([_chunk("a", "ask your manager", "Leave Policy"), *others])
    written = BM25Index([_chunk("a", "Leave Policy ask your manager"), *others])

    # Equal for every chunk, so the title also counts towards length and rarity.
    question = "leave policy report travel"
    assert titled.search(question, KNOWN_DEPARTMENTS) == written.search(
        question, KNOWN_DEPARTMENTS
    )


@pytest.mark.parametrize("title", [None, "", "?!"])
def test_a_missing_or_empty_title_adds_nothing(title):
    index = BM25Index([_chunk("a", "leave policy", title), _chunk("b", "none")])
    plain = BM25Index([_chunk("a", "leave policy"), _chunk("b", "none")])

    assert index.score("leave none", "a") == plain.score("leave none", "a")


def test_a_hidden_page_matched_by_title_never_appears_or_takes_a_place():
    hidden = [
        _chunk(f"a{n:02d}", "budget", "Budget Planning", "finance") for n in range(50)
    ]
    visible = [
        _chunk(f"b{n}", "The office plan for next year", None, "general")
        for n in range(3)
    ]
    index = BM25Index(hidden + visible)

    # The hidden pages score higher and sort first, yet all three places are visible.
    assert index.score("budget plans", "a00") > index.score("budget plans", "b0")
    results = index.search("budget plans", frozenset({"general"}), k=3)
    assert [chunk_id for chunk_id, _ in results] == ["b0", "b1", "b2"]
    assert "budget" not in repr(results).lower()
    assert index.search("budget", frozenset({"general"}), k=3) == []


def test_each_distinct_word_and_title_is_worked_out_once_per_build(monkeypatch):
    formed, split = [], []

    def counting_form(word):
        formed.append(word)
        return word_form(word)

    def counting_split(text):
        split.append(text)
        return tokenize(text)

    monkeypatch.setattr(bm25, "word_form", counting_form)
    monkeypatch.setattr(bm25, "tokenize", counting_split)
    BM25Index([_chunk(str(n), f"vendors {n}", "Buying Things") for n in range(50)])

    # Counting work instead of time, because a timing check fails at random.
    assert formed.count("vendors") == formed.count("buying") == 1
    assert split.count("Buying Things") == 1
