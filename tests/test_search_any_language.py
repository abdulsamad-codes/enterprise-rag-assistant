"""Search finds pages in any language. These tests say nothing about the answers given."""

import unicodedata

import pytest

from src.core.config import KNOWN_DEPARTMENTS
from src.ingestion.chunking import Chunk
from src.retrieval.bm25 import BM25Index
from src.retrieval import tokenizer
from src.retrieval.tokenizer import tokenize


def _found(question, *texts, departments=KNOWN_DEPARTMENTS):
    """The texts a question finds, best first."""
    chunks = [Chunk(str(n), "page.md", "general", text) for n, text in enumerate(texts)]
    results = BM25Index(chunks).search(question, departments)
    return [texts[int(chunk_id)] for chunk_id, _ in results]


# --- Accents ---


@pytest.mark.parametrize("form", ["NFC", "NFD"])
def test_an_accented_word_stays_one_word_in_both_unicode_forms(form):
    # NFC stores "è" as one character, NFD as "e" followed by a separate accent.
    assert tokenize(unicodedata.normalize(form, "Règlement intérieur")) == [
        "reglement",
        "interieur",
    ]


@pytest.mark.parametrize(
    "question", ["Règlement", "reglement", "RÈGLEMENT", "Re\u0300glement"]
)
@pytest.mark.parametrize("page", ["Règlement", "reglement", "Re\u0300glement"])
def test_a_word_is_found_with_or_without_its_accents(question, page):
    assert _found(question, page, "autre page") == [page]


@pytest.mark.parametrize(
    ("question", "page"),
    [
        ("strasse", "Straße"),
        ("lodz", "Łódź"),
        ("kobenhavn", "København"),
        ("istanbul", "İstanbul"),
        ("oeuvre", "œuvre"),
        ("nghi phep", "nghỉ phép"),
        ("еще", "ещё"),
        ("αδεια", "Άδεια"),
        ("policy", "Ｐｏｌｉｃｙ"),
    ],
)
def test_letters_with_a_plain_spelling_match_it(question, page):
    assert _found(question, page, "zzz") == [page]


def test_a_soft_hyphen_does_not_split_a_word():
    # Word processors leave this invisible mark where a word may break at a line end.
    assert tokenize("Regle\u00adment") == ["reglement"]


@pytest.mark.parametrize(
    ("text", "tokens"),
    [
        ("GitLab™ don’t – “plan”", ["gitlab", "don", "t", "plan"]),
        ("policy² ½ ①", ["policy"]),
        ("under_score 😀 a\u00a0b", ["under", "score", "a", "b"]),
    ],
)
def test_symbols_still_separate_words(text, tokens):
    assert tokenize(text) == tokens


# --- Urdu and Arabic ---


@pytest.mark.parametrize(
    ("typed", "written"),
    [
        # An Arabic keyboard gives other characters than an Urdu one for the same letters.
        (
            "\u067e\u0627\u0644\u064a\u0633\u064a",
            "\u067e\u0627\u0644\u06cc\u0633\u06cc",
        ),  # policy: yeh
        (
            "\u0643\u0645\u067e\u0646\u06cc",
            "\u06a9\u0645\u067e\u0646\u06cc",
        ),  # company: kaf
        (
            "\u062a\u0646\u062e\u0648\u0627\u0647",
            "\u062a\u0646\u062e\u0648\u0627\u06c1",
        ),  # salary: heh
        # Arabic pages often leave these signs out.
        (
            "\u0627\u062c\u0627\u0632\u0647",
            "\u0625\u062c\u0627\u0632\u0629",
        ),  # leave: alef, teh marbuta
        (
            "\u0645\u0633\u062a\u0634\u0641\u064a",
            "\u0645\u0633\u062a\u0634\u0641\u0649",
        ),  # hospital
        # Vowel marks, and the line that stretches a word.
        (
            "\u0645\u062f\u0631\u0633\u0629",
            "\u0645\u064e\u062f\u0652\u0631\u064e\u0633\u064e\u0629",
        ),
        (
            "\u0633\u064a\u0627\u0633\u0629",
            "\u0633\u064a\u0640\u0640\u0627\u0633\u0629",
        ),
        # The joined shapes that text copied from a PDF can contain.
        ("\u0633\u0644\u0627\u0645", "\ufeb3\ufefc\ufee1"),
    ],
)
def test_letters_that_look_alike_match(typed, written):
    assert _found(typed, written, "zzz") == [written]
    assert _found(written, typed, "zzz") == [typed]


def test_urdu_words_that_differ_only_in_their_h_count_as_one():
    # "kaha" (said) and "khaa" (eat). Accepted, because many people type one "h" for both.
    assert tokenize("\u06a9\u06c1\u0627") == tokenize("\u06a9\u06be\u0627")


def test_a_zero_width_non_joiner_does_not_split_a_word():
    # U+200C only changes how the letters are drawn, so many people leave it out.
    joined = "\u062e\u0648\u0628\u0635\u0648\u0631\u062a"
    with_mark = "\u062e\u0648\u0628\u200c\u0635\u0648\u0631\u062a"

    assert tokenize(with_mark) == tokenize(joined)
    assert len(tokenize(joined)) == 1


@pytest.mark.parametrize("digits", ["۲۰۲۶", "٢٠٢٦", "२०२६", "２０２６"])
def test_digits_of_any_script_match(digits):
    assert tokenize(digits) == ["2026"]


def test_an_urdu_question_finds_the_right_page():
    leave = "سالانہ چھٹی کی پالیسی: ہر ملازم کو بیس دن کی چھٹی ملتی ہے۔"
    travel = "سفر کے اخراجات کی رسید جمع کروائیں۔"

    assert _found("چھٹی کی پالیسی کیا ہے؟", travel, leave)[0] == leave


# --- Other scripts that join marks to letters ---


@pytest.mark.parametrize("word", ["हिन्दी", "বাংলা", "தமிழ்", "नीति"])
def test_vowel_signs_do_not_split_a_word(word):
    assert len(tokenize(word)) == 1


# --- Languages without spaces between words ---


@pytest.mark.parametrize(
    ("question", "page"),
    [
        ("请假", "员工请假政策如下。"),  # Chinese: leave
        ("休暇", "従業員の休暇申請について"),  # Japanese: leave
        ("ลาพักร้อน", "นโยบายการลาพักร้อนของพนักงาน"),  # Thai: annual leave
        ("ច្បាប់", "គោលការណ៍ច្បាប់ឈប់សម្រាក"),  # Khmer
        ("휴가", "직원은 휴가를 신청합니다"),  # Korean joins particles to its words
    ],
)
def test_a_word_is_found_inside_unspaced_text(question, page):
    assert _found(question, "other page", page) == [page]


def test_the_page_with_the_whole_word_comes_first():
    # Both pages contain the same characters, so only their order can tell them apart.
    right, wrong = "公司政策说明", "策政司公明说"

    assert _found("公司政策", wrong, right)[0] == right


def test_a_single_character_page_and_question_match():
    assert _found("假", "假", "工") == ["假"]


def test_other_words_inside_unspaced_text_are_kept_whole():
    text = "使用GitLab申请2026年假期"

    assert {"gitlab", "2026"} <= set(tokenize(text))
    assert _found("gitlab", text, "其他") == [text]


def test_punctuation_separates_unspaced_text():
    # Otherwise the end of one sentence and the start of the next would form a word.
    assert "策员" not in tokenize("政策。员工")


# --- What must not change ---


def test_a_hidden_page_in_another_language_is_never_returned():
    hidden = [Chunk(f"a{n}", "a.md", "finance", "请假政策", "请假") for n in range(30)]
    visible = [
        Chunk(f"b{n}", "b.md", "general", "公司请假说明以及其他内容") for n in range(2)
    ]

    results = BM25Index(hidden + visible).search(
        "请假政策", frozenset({"general"}), k=2
    )

    assert [chunk_id for chunk_id, _ in results] == ["b0", "b1"]


def test_a_non_english_title_is_searched():
    chunks = [
        Chunk("a", "a.md", "general", "Ask your manager.", "Règlement"),
        Chunk("b", "b.md", "general", "Ask Finance."),
    ]

    results = BM25Index(chunks).search("reglement", KNOWN_DEPARTMENTS)

    assert [chunk_id for chunk_id, _ in results] == ["a"]


def test_plain_english_never_reaches_the_rules_for_other_languages(monkeypatch):
    # Without these patterns, any other text raises an error.
    monkeypatch.setattr(tokenizer, "_RUN", None)
    monkeypatch.setattr(tokenizer, "_PART", None)

    assert tokenize("Expense-Policy 2026") == ["expense", "policy", "2026"]


def test_a_mark_that_selects_a_drawing_variant_does_not_split_a_word():
    # Japanese names can carry one of these invisible marks after a character.
    assert tokenize("\u845b\U000e0100\u57ce\u5e02") == tokenize("\u845b\u57ce\u5e02")
    assert tokenize("\u845b\ufe00\u57ce\u5e02") == tokenize("\u845b\u57ce\u5e02")


@pytest.mark.parametrize(
    ("text", "tokens"),
    [
        ("请假政策", ["请假", "假政", "政策"]),
        # A Thai letter keeps its vowel and tone marks, so a pair is two whole letters.
        ("ที่นี่กัน", ["ที่นี่", "นี่กั", "กัน"]),
    ],
)
def test_unspaced_text_becomes_overlapping_pairs_of_letters(text, tokens):
    assert tokenize(text) == tokens


@pytest.mark.parametrize(
    ("marked", "plain"),
    [
        ("\u05e9\u05b8\u05c1\u05dc\u05d5\u05b9\u05dd", "\u05e9\u05dc\u05d5\u05dd"),  # Hebrew
        ("\u0631\u062d\u0645\u0670\u0646", "\u0631\u062d\u0645\u0646"),  # Arabic small alef
    ],
)
def test_optional_vowel_marks_are_ignored(marked, plain):
    assert tokenize(marked) == tokenize(plain)


def test_plain_words_beside_accented_ones_ignore_case():
    assert tokenize("RÈGLEMENT INTERNE") == ["reglement", "interne"]
