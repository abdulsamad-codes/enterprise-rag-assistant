"""Urdu words find their plural and other forms, and different words stay apart.

Someone who reads Urdu checked the endings and the pairs. Every search here also has hidden pages
with the same words (see _found).
"""

import pytest

from src.retrieval.tokenizer import tokenize, word_form
from tests.test_urdu_search import _found

OTHER = "سفر کے اخراجات"

# --- The six endings ---

SAME_WORD = [
    # -yan and -yon become -i.
    ("چھٹیاں", "چھٹی"),
    ("کمپنیاں", "کمپنی"),
    ("چھٹیوں", "چھٹی"),
    ("کمپنیوں", "کمپنی"),
    # -aen becomes -a.
    ("سزائیں", "سزا"),
    # -en, -on and -in go away.
    ("تنخواہیں", "تنخواہ"),
    ("رسیدیں", "رسید"),
    ("بینکوں", "بینک"),
    ("ٹیکسوں", "ٹیکس"),
    ("ملازمین", "ملازم"),
    ("صارفین", "صارف"),
    # Two forms of one word, without the word itself.
    ("چھٹیاں", "چھٹیوں"),
    ("رسیدیں", "رسیدوں"),
]


@pytest.mark.parametrize(("form", "word"), SAME_WORD)
def test_two_forms_of_a_word_find_each_other(form, word):
    assert _found(word, OTHER, form) == [form]
    assert _found(form, OTHER, word) == [word]


def test_a_question_with_one_form_finds_the_page_with_the_other_first():
    leave = "ملازمین کی سالانہ چھٹیاں بیس دن ہیں۔"
    travel = "سفر کی رسید جمع کروائیں۔"

    assert _found("ملازم کی چھٹی", travel, leave)[0] == leave


def test_an_ending_typed_on_an_arabic_keyboard_is_the_same():
    # U+064A for yeh and U+0647 for heh, as an Arabic keyboard types them.
    typed = "چھٹیاں".replace("\u06cc", "\u064a").replace("\u06be", "\u0647")
    assert typed != "چھٹیاں"

    assert _found(typed, OTHER, "چھٹی") == ["چھٹی"]


def test_an_ending_is_found_when_a_number_touches_the_word():
    assert _found("رسید", OTHER, "5رسیدیں") == ["5رسیدیں"]


# --- Words that must stay apart ---

DIFFERENT_WORDS = [
    ("نہیں", "نہ"),  # not, no
    ("کیوں", "کی"),  # why, of
    ("کہیں", "کہ"),  # somewhere, that
    ("زمین", "زم"),  # land, no word
    ("تعینات", "تعین"),  # posted, determination
    ("راستوں", "راست"),  # ways, direct
]


@pytest.mark.parametrize(("first", "second"), DIFFERENT_WORDS)
def test_different_words_do_not_find_each_other(first, second):
    assert _found(first, second) == []
    assert _found(second, first) == []


# The word before its ending would be too short to be sure: three letters must remain, and four
# before -in.
@pytest.mark.parametrize("word", ["میں", "ہیں", "کریں", "جائیں", "یقین", "قالین", "تحسین", "دنوں"])
def test_a_short_word_keeps_its_ending(word):
    [token] = tokenize(word)

    assert word_form(token) == token


def test_ways_finds_way():
    # Cutting -on would leave the word for "direct", so this noun needs a rule of its own.
    assert _found("راستوں", OTHER, "راستہ") == ["راستہ"]
    assert _found("راستہ", OTHER, "راستوں") == ["راستوں"]


# --- The endings -a (heh) and -e: ending 15 of the list ---

E_AND_HEH = [
    ("راستے", "راستہ"),  # way
    ("راستے", "راستوں"),
    ("طریقے", "طریقہ"),  # method
    ("ادارے", "ادارہ"),  # organisation
    ("معاہدے", "معاہدہ"),  # agreement
]


@pytest.mark.parametrize(("form", "word"), E_AND_HEH)
def test_a_noun_with_e_finds_the_same_noun_with_heh(form, word):
    assert _found(word, OTHER, form) == [form]
    assert _found(form, OTHER, word) == [word]


# Cutting the heh as well would be simpler, but it makes these the same word.
HEH_MATTERS = [
    ("راستہ", "راست"),  # way, direct
    ("راستے", "راست"),
    ("درجہ", "درج"),  # grade, entered
    ("عملہ", "عمل"),  # staff, action
    ("واقعہ", "واقع"),  # event, located
    ("مقدمہ", "مقدم"),  # court case, prior
]


@pytest.mark.parametrize(("noun", "other"), HEH_MATTERS)
def test_a_noun_with_heh_is_not_the_word_without_it(noun, other):
    assert _found(noun, other) == []
    assert _found(other, noun) == []


@pytest.mark.parametrize(("first", "second"), [("کے", "کہ"), ("نے", "نہ"), ("یے", "یہ")])
def test_the_shortest_words_keep_their_e(first, second):
    assert _found(first, second) == []
