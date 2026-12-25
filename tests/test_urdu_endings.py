"""Urdu words find their plural and other forms, and different words stay apart.

Someone who reads Urdu checked the endings and the pairs. Every search here also has hidden pages
with the same words (see _found).
"""

import pytest

from src.retrieval.tokenizer import read_word_list, tokenize, word_form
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
    ("انہیں", "انہوں"),  # they
    ("جنہیں", "جنہوں"),  # who
    ("بنائیں", "بنا"),  # make
    ("کرائیں", "کرا"),  # have done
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
    ("وقفوں", "وقف"),  # intervals, endowment
    ("سودوں", "سود"),  # deals, interest
    ("معاہدوں", "معاہد"),  # agreements, a party to one
    ("دستوں", "دست"),  # squads, hand
    ("طریقوں", "طریق"),
    ("گوشواروں", "گوشوار"),
    ("بہترین", "بہتر"),  # best, better
    ("والدین", "والد"),  # parents, father
    ("مقررہیں", "مقررہ"),  # "are fixed" without its space, fixed
    ("تکہیں", "تکہ"),  # "are up to" without its space, no word
    # Endings -a (heh) and -e are not matched by a rule, because it would join these.
    ("کردے", "کردہ"),  # may do, done
    ("تیرے", "تیرہ"),  # your, thirteen
    ("لاکے", "لاکھ"),  # having brought, a hundred thousand
    ("جانے", "جانہ"),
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


# --- Words on the list ---

# An ending does not show that the word for "ways" comes from "way" and not from "direct". Only a
# list can tell, so each group here is one line of urdu_words.txt.
GROUPS = """
راستہ راستے راستوں
وقفہ وقفے وقفوں
سودا سودے سودوں
معاہدہ معاہدے معاہدوں
دستہ دستے دستوں
طریقہ طریقے طریقوں
گوشوارہ گوشوارے گوشواروں
قرض قرضوں قرضہ قرضے
مقرر مقررہیں
کرایہ کرائے کرایوں
اثاثہ اثاثے اثاثوں
ادارہ ادارے اداروں
اشاریہ اشاریے اشاریوں
اظہاریہ اظہاریے اظہاریوں
تخمینہ تخمینے تخمینوں
تقاضا تقاضے تقاضوں
جائزہ جائزے جائزوں
خانہ خانے خانوں
دعویٰ دعوے دعووں
روپیہ روپے روپوں
زمانہ زمانے زمانوں
سامانخانے سامانخانوں
سلسلہ سلسلے سلسلوں
سمجھوتہ سمجھوتے سمجھوتوں
شعبہ شعبے شعبوں
علاقہ علاقے علاقوں
عہدہ عہدے عہدوں
فاصلہ فاصلے فاصلوں
فیصلہ فیصلے فیصلوں
محکمہ محکمے محکموں
مشارکہ مشارکے مشارکوں
مضاربہ مضاربے مضاربوں
معاوضہ معاوضے معاوضوں
منصوبہ منصوبے منصوبوں
مہینہ مہینے مہینوں
نمونہ نمونے نمونوں
والا والے والوں
وسیلہ وسیلے وسیلوں
پیپا پیپے پیپوں
کارندہ کارندے کارندوں
کھاتہ کھاتے کھاتوں
ہندسہ ہندسے ہندسوں
درجہ درجے درجوں
حملہ حملے حملوں
مقدمہ مقدمے مقدموں
واقعہ واقعے واقعوں
احاطہ احاطے
ارادہ ارادے
استغاثہ استغاثے
اضافہ اضافے
تبادلہ تبادلے
تسویہ تسویے
تصفیہ تصفیے
تنازعہ تنازعے
جملہ جملے
حوالہ حوالے
خاتمہ خاتمے
خاکہ خاکے
خطرہ خطرے
دورہ دورے
ذائقہ ذائقے
ذخیرہ ذخیرے
ذریعہ ذریعے
طبقہ طبقے
عرصہ عرصے
عملہ عملے
فائدہ فائدے
قاعدہ قاعدے
قبضہ قبضے
مرحلہ مرحلے
مسئلہ مسئلے
مطالبہ مطالبے
معائنہ معائنے
معاملہ معاملے
نتیجہ نتیجے
نقشہ نقشے
نمائندہ نمائندے
نکتہ نکتے
واسطہ واسطے
پرزہ پرزے
پیسہ پیسے
کارخانہ کارخانے
""".strip().splitlines()


@pytest.mark.parametrize("group", GROUPS)
def test_every_word_of_a_group_finds_the_others(group):
    words = group.split()
    for asked in words:
        for written in words:
            assert _found(asked, OTHER, written) == [written]


# A reader checked each plural here, because some could also belong to another word.
PLURALS = """
تبادلہ تبادلے تبادلوں
تنازعہ تنازعے تنازعوں
جملہ جملے جملوں
خاتمہ خاتمے خاتموں
خاکہ خاکے خاکوں
خطرہ خطرے خطروں
دورہ دورے دوروں
طبقہ طبقے طبقوں
قبضہ قبضے قبضوں
نقشہ نقشے نقشوں
احاطہ احاطے احاطوں
ارادہ ارادے ارادوں
استغاثہ استغاثے استغاثوں
اضافہ اضافے اضافوں
تسویہ تسویے تسویوں
تصفیہ تصفیے تصفیوں
حوالہ حوالے حوالوں
ذائقہ ذائقے ذائقوں
ذخیرہ ذخیرے ذخیروں
ذریعہ ذریعے ذریعوں
عرصہ عرصے عرصوں
فائدہ فائدے فائدوں
قاعدہ قاعدے قاعدوں
مرحلہ مرحلے مرحلوں
مسئلہ مسئلے مسئلوں
مطالبہ مطالبے مطالبوں
معائنہ معائنے معائنوں
معاملہ معاملے معاملوں
نتیجہ نتیجے نتیجوں
نمائندہ نمائندے نمائندوں
نکتہ نکتے نکتوں
واسطہ واسطے واسطوں
پرزہ پرزے پرزوں
پیسہ پیسے پیسوں
کارخانہ کارخانے کارخانوں
""".strip().splitlines()


@pytest.mark.parametrize("group", PLURALS)
def test_a_checked_plural_finds_its_noun(group):
    singular, with_e, plural = group.split()
    for noun in (singular, with_e):
        assert _found(noun, OTHER, plural) == [plural]
        assert _found(plural, OTHER, noun) == [noun]


# The plural of the first is written like a plural of the second, which it no longer finds.
@pytest.mark.parametrize(
    ("plural", "other"),
    [
        ("دوروں", "دور"),  # visits, era
        ("خاکوں", "خاک"),  # sketches, dust
        ("قبضوں", "قبض"),  # possessions, constipation
        ("نقشوں", "نقش"),  # maps, mark
        ("خاتموں", "خاتم"),  # endings, seal
        ("طبقوں", "طبق"),  # classes, tray
        ("جملوں", "جمل"),  # sentences, camel
    ],
)
def test_a_checked_plural_does_not_find_the_other_word(plural, other):
    assert _found(plural, other) == []
    assert _found(other, plural) == []


def test_the_plural_of_action_does_not_find_staff():
    # The word for staff is almost never made plural, so this one stays with "action".
    assert _found("عمل", OTHER, "عملوں") == ["عملوں"]
    assert _found("عملوں", OTHER, "عمل") == ["عمل"]
    for staff in ("عملہ", "عملے"):
        assert _found(staff, "عملوں") == []
        assert _found("عملوں", staff) == []


def test_a_word_ending_in_the_letters_of_are_keeps_its_own_plural():
    # Only listed words lose a "hain" (are) that was typed without its space.
    assert _found("تنخواہ", OTHER, "تنخواہیں") == ["تنخواہیں"]
    assert _found("بندرگاہ", OTHER, "بندرگاہیں") == ["بندرگاہیں"]


def test_a_new_line_in_the_list_is_enough_to_match_words():
    text = "# a comment\n\nکمرہ کمرے کمروں\nوالدین\n"

    assert read_word_list(text) == {
        "کمرہ": "کمرہ",
        "کمرے": "کمرہ",
        "کمروں": "کمرہ",
        "والدین": "والدین",
    }


def test_the_list_may_be_typed_on_an_arabic_keyboard():
    # U+0647 for heh. Compared as written, the line would never match a word of a page.
    assert read_word_list("کمر\u0647 کمرے") == {"کمرہ": "کمرہ", "کمرے": "کمرہ"}


@pytest.mark.parametrize("line", ["\ufeff# new words", "  # new words", "کمرہ کمرے # new words"])
def test_a_comment_never_becomes_a_group(line):
    # Notepad may save U+FEFF at the start of a file, before the first comment.
    assert set(read_word_list(line)) <= {"کمرہ", "کمرے"}


def test_a_word_in_two_groups_is_refused():
    # Otherwise the later line would win, and the first group would lose the word in silence.
    with pytest.raises(ValueError, match="line 3"):
        read_word_list("کمرہ کمروں\n# next\nکمر کمروں\n")


# Cutting the heh would be simpler than a list, but it makes these the same word.
HEH_MATTERS = [
    ("راستہ", "راست"),  # way, direct
    ("راستے", "راست"),
    ("درجہ", "درج"),  # grade, entered
    ("عملہ", "عمل"),  # staff, action
    ("واقعہ", "واقع"),  # event, located
    ("مقدمہ", "مقدم"),  # court case, prior
    ("حملہ", "حمل"),  # attack, pregnancy
    ("رسیدہ", "رسید"),  # arrived, receipt
    ("متعلقہ", "متعلق"),  # relevant, about
    ("مقررہ", "مقرر"),
    ("موجودہ", "موجود"),  # current, present
    # Their other forms, now that these nouns are listed.
    ("درجے", "درج"),
    ("درجوں", "درج"),
    ("عملے", "عمل"),
    ("واقعے", "واقع"),
    ("واقعوں", "واقع"),
    ("مقدمے", "مقدم"),
    ("مقدموں", "مقدم"),
    ("حملے", "حمل"),
    ("حملوں", "حمل"),
]


@pytest.mark.parametrize(("noun", "other"), HEH_MATTERS)
def test_a_noun_with_heh_is_not_the_word_without_it(noun, other):
    assert _found(noun, other) == []
    assert _found(other, noun) == []


@pytest.mark.parametrize(("first", "second"), [("کے", "کہ"), ("نے", "نہ"), ("یے", "یہ")])
def test_the_shortest_words_keep_their_e(first, second):
    assert _found(first, second) == []
