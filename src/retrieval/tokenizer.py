import re
import unicodedata
from operator import add
from pathlib import Path

# Letters of the scripts that put no spaces between words, and Korean, which joins particles
# to its words: Thai, Lao, Burmese, Khmer, Japanese kana, Chinese characters, Korean.
UNSPACED = (
    "\u0e01-\u0e30\u0e32\u0e33\u0e40-\u0e46"
    "\u0e81-\u0eb0\u0eb2\u0eb3\u0ebd\u0ec0-\u0ec6\u0edc-\u0edf"
    "\u1000-\u102a\u103f\u1050-\u1055"
    "\u1780-\u17b3\u17d7\u17dc"
    "\u3005-\u3007\u3041-\u3096\u309d-\u309f\u30a1-\u30fa\u30fc-\u30ff\u31f0-\u31ff\uff66-\uff9d"
    "\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\U00020000-\U0003ffff"
    "\uac00-\ud7a3"
)


def _ranges(*categories: str) -> str:
    # Python's "re" cannot name a Unicode category, so its characters are collected once, as
    # ranges: "re" checks a long list of single characters one by one, which is very slow.
    # Above this limit lie only Chinese letters, listed above, and the marks added below.
    unspaced = re.compile(f"[{UNSPACED}]")
    ranges = []
    for character in map(chr, range(0x80, 0x20000)):
        if unicodedata.category(character) not in categories or unspaced.match(character):
            continue
        if ranges and ord(character) == ord(ranges[-1][1]) + 1:
            ranges[-1][1] = character
        else:
            ranges.append([character, character])
    return "".join(f"{first}-{last}" for first, last in ranges)


# Accents and vowel signs. Python does not count them as letters, so they would split words.
# The last range selects how a Chinese character is drawn, as in some Japanese names.
MARKS = _ranges("Mn", "Mc", "Me") + "\U000e0100-\U000e01ef"
# Letters and digits of all other scripts. Not "No", so that "²" and "½" separate words as
# "™" does.
_SPACED = "a-zA-Z0-9" + _ranges("Lu", "Ll", "Lt", "Lm", "Lo", "Nd", "Nl")
# These sit inside a word without ending it: the soft hyphen, U+200C and other joiners, and
# marks for the writing direction.
_INVISIBLE = "\u00ad\u061c\u200c\u200d\u200e\u200f\u2060\ufeff"

_ENGLISH_WORD = re.compile("[a-z0-9]+")
_NOT_ASCII = re.compile("[^\\x00-\\x7f]+")
# A stretch of text without spaces or punctuation, in any script.
_RUN = re.compile(f"[{_SPACED}{UNSPACED}{MARKS}{_INVISIBLE}]+")
# Inside a run: letters of the unspaced scripts (captured), or one word of another script.
_PART = re.compile(f"([{UNSPACED}][{UNSPACED}{MARKS}]*)|[{_SPACED}][{_SPACED}{MARKS}]*")
# Kana and common Chinese characters without marks: nothing in them can change by folding.
_PLAIN_UNSPACED = re.compile("[\u3041-\u3096\u30a1-\u30fa\u30fc\u4e00-\u9fff]+")
_HAS_MARK = re.compile(f"[{MARKS}]")
# Where an Arabic or Urdu letter touches a Latin letter or a digit, in folded text. Urdu often
# has no space there: "2026" and the hamza after a year, or "HR" and the next word. Latin letters
# and digits stay together, so a code such as "pkr5000" is still one word.
_ARABIC = "\u0600-\u06ff\u0750-\u077f\u0870-\u08ff"
_SCRIPT_EDGE = re.compile(
    f"(?<=[{_ARABIC}])(?=[a-z0-9])|(?<=[a-z0-9])(?=[{_ARABIC}])"
)
_LATIN_OR_DIGIT = re.compile("[a-z0-9]")
_LETTER_WITH_MARKS = re.compile(f"[{UNSPACED}][{MARKS}]*")

# What a character becomes, so that different ways to write a word match. None removes it.
_FOLDED = dict.fromkeys(map(ord, _INVISIBLE + "\u0640"))  # U+0640 only stretches a word.
# Accents, the vowel marks of Hebrew and Arabic, and drawing variants. Vowel signs of other
# scripts, such as Hindi and Thai, are part of the spelling and stay.
for _first, _last in (
    (0x0300, 0x036F),
    (0x0591, 0x05C7),
    (0x0610, 0x061A),
    (0x064B, 0x065F),
    (0x0670, 0x0670),
    (0x06D6, 0x06ED),
    (0x08D3, 0x08FF),
    (0xFE00, 0xFE0F),
    (0xE0100, 0xE01EF),
):
    _FOLDED.update(dict.fromkeys(range(_first, _last + 1)))
_FOLDED.update(
    {code: str(int(chr(code))) for code in range(0x80, 0x20000) if chr(code).isdecimal()}
)
_FOLDED.update(
    str.maketrans(
        {
            # Letters that Unicode does not describe as a plain letter with an accent.
            "ø": "o",
            "ł": "l",
            "đ": "d",
            "ð": "d",
            "þ": "th",
            "ı": "i",
            "æ": "ae",
            "œ": "oe",
            # Arabic and Urdu keyboards type different characters for the same letters.
            "\u064a": "\u06cc",  # yeh
            "\u0649": "\u06cc",  # alef maksura, which looks like yeh
            "\u0643": "\u06a9",  # kaf
            "\u0647": "\u06c1",  # heh
            # The two-eyed heh is a letter of its own in Urdu, but many people type a plain heh
            # for it. A few different words become one, such as "said" and "eat".
            "\u06be": "\u06c1",
            "\u06d5": "\u06c1",
            "\u0629": "\u06c1",  # teh marbuta, often typed as heh
            "\u06c3": "\u06c1",
        }
    )
)


def tokenize(text: str) -> list[str]:
    """Return the words of a text in any language, in order, in the form search compares."""
    # Plain English, and English with only typographic quotes or dashes, takes the short way.
    if text.isascii() or not _RUN.search("".join(_NOT_ASCII.findall(text))):
        return _ENGLISH_WORD.findall(text.lower())

    tokens = []
    for run in _RUN.findall(text):
        if run.isascii():
            tokens.append(run.lower())
            continue
        if _PLAIN_UNSPACED.fullmatch(run):
            tokens.extend(_pairs(run))
            continue
        for part in _PART.finditer(_fold(run)):
            if part[1]:
                tokens.extend(_pairs(part[1]))
            # Most words have nothing to split, and this check is much faster than trying.
            elif _LATIN_OR_DIGIT.search(part[0]):
                tokens.extend(_SCRIPT_EDGE.split(part[0]))
            else:
                tokens.append(part[0])
    return tokens


def _fold(run: str) -> str:
    # NFKD separates a letter from its accent, so both Unicode forms become the same and the
    # accent can be removed. NFC joins again what stays, such as the parts of a Korean letter.
    separated = unicodedata.normalize("NFKD", run.casefold())
    return unicodedata.normalize("NFC", separated.translate(_FOLDED))


def _pairs(run: str) -> list[str]:
    # Without spaces nothing shows where a word starts, so every two neighbouring letters
    # form a token. A question's word then matches wherever it stands in the text.
    letters = _LETTER_WITH_MARKS.findall(run) if _HAS_MARK.search(run) else run
    return list(map(add, letters, letters[1:])) or [run]


def read_word_list(text: str) -> dict[str, str]:
    """Return word -> form for a list of words that belong together, one group on each line."""
    forms = {}
    for number, line in enumerate(text.splitlines(), 1):
        # The text before a comment is read like a page, so it does not matter which keyboard
        # typed the list.
        words = tokenize(line.partition("#")[0])
        for word in words:
            if forms.setdefault(word, words[0]) != words[0]:
                raise ValueError(f"Word list, line {number}: {word} is already in another group")
    return forms


# Words whose ending does not show which word they belong to. A missing or wrong list stops the
# program, because search would quietly find other pages without it.
_LISTED = read_word_list(Path(__file__).with_name("urdu_words.txt").read_text(encoding="utf-8"))

# An Urdu ending, what replaces it, and how many letters must remain. The first match counts, so
# longer endings come first. They are written as folded text has them, with a plain yeh.
_URDU_ENDINGS = (
    ("یاں", "ی", 3),
    ("اییں", "ا", 3),
    ("یں", "", 3),
    ("وں", "", 3),  # Also turns the ending "یوں" into "ی".
    ("ین", "", 4),
)


def _urdu_form(word: str) -> str:
    for ending, replacement, remain in _URDU_ENDINGS:
        if word.endswith(ending):
            form = word[: -len(ending)] + replacement
            return form if len(form) >= remain else word
    return word


def word_form(word: str) -> str:
    """Return the form shared by a lowercase word's ordinary endings: plans, planned -> plan.

    The form is only compared with other forms and never shown, so it need not be a real
    word (approved -> approv). A few different words share one, such as "new" and "news".
    """
    if word in _LISTED:
        return _LISTED[word]
    # Codes, numbers and short words ("401k", "2022", "sox", "hr") must match exactly.
    if len(word) < 4 or not word.isalpha():
        return word
    if "\u0600" <= word[-1] <= "\u08ff":  # Arabic script, which Urdu uses.
        return _urdu_form(word)
    # policies -> policy, applied -> apply. Cutting only "ed" would turn "dried" into DRI.
    if len(word) > 4 and word.endswith(("ies", "ied")):
        return word[:-3] + "y"

    if word.endswith("ing"):
        stem = word[:-3]
    elif word.endswith("ed") and not word.endswith("eed"):  # "need" has no ending.
        stem = word[:-2]
    else:
        stem = ""
    # Three letters and a vowel must remain, so "string" and "used" are left whole.
    if len(stem) > 2 and re.search("[aeiouy]", stem):
        if stem[-1] == stem[-2] and stem[-1] not in "lsfz" and len(stem) > 3:
            stem = stem[:-1]  # planning -> plan, but billing -> bill.
        elif re.fullmatch("[^aeiou][aeiouy][^aeiouwxy]", stem):
            # English doubles this last letter (setting), so a single one lost an "e":
            # timing -> time. It also keeps "posed" off the code POS.
            stem += "e"
        word = stem
    # Not "access", "status" or "analysis".
    elif word.endswith("s") and not word.endswith(("ss", "us", "is")):
        word = word[:-1]

    # approved leaves "approv", so "approve" must lose its "e" too. Short words keep it.
    return word[:-1] if len(word) > 4 and word.endswith("e") else word
