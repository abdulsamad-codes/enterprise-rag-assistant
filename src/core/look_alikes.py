"""Decide whether two names look the same to a reader, or are the same to Windows.

A page whose folder only looks like a strict one must never get the wider rule above it.
The letters come from Unicode's list of confusable characters, version 18.0.0:
https://www.unicode.org/Public/security/18.0.0/confusables.txt
Covered are Latin, Greek and Cyrillic letters. The Arabic and Urdu ones are our own choice.
Other alphabets are not covered.
"""

import re
import unicodedata
from collections.abc import Sequence
from typing import Generic, TypeVar

Value = TypeVar("Value")

# Characters written another way before two names are compared.
_REWRITTEN = str.maketrans(
    {
        "\u2019": "'",  # curly apostrophe
        "\u064a": "\u06cc",  # Arabic yeh -> Urdu yeh
        "\u0649": "\u06cc",  # Arabic alef maksura -> Urdu yeh
        "\u0643": "\u06a9",  # Arabic kaf -> Urdu kaf
        "\u0647": "\u06c1",  # Arabic heh -> Urdu heh
        "\u0640": None,  # tatweel only stretches the letter before it
        # Arabic digits -> Urdu digits
        **{chr(0x0660 + digit): chr(0x06F0 + digit) for digit in range(10)},
        # One letter that looks like two, such as Cyrillic yeru, which looks like "bl"
        "\u00e6": "ae",
        "\u0153": "oe",
        "\u01c1": "ll",
        "\u02a3": "dz",
        "\u02a6": "ts",
        "\u02aa": "ls",
        "\u02ab": "lz",
        "\u044b": "\u044c\u04cf",
        "\u044e": "\u04cf\u043e",
        "\u0479": "oy",
        "\u0491": "\u0433'",
        "\u04ab": "c\u0327",
        "\u04bf": "e\u0328",
        "\u04c8": "h\u0327",
        "\u04ca": "h\u0327",
        "\u04d5": "ae",
        "\u1d6b": "ue",
        "\u1efb": "ll",
        "\ua699": "oo",
        "\ua733": "aa",
        "\ua735": "ao",
        "\ua737": "au",
        "\ua739": "av",
        "\ua73b": "av",
        "\ua73d": "ay",
        "\ua74f": "oo",
        "\ua777": "tf",
        "\uab43": "co",
        "\uab63": "uo",
    }
)

# Two different characters look alike if they are together in a row. Only small letters are
# listed: a letter is in every row that its small or its capital form looks like. Greek nu is
# with "v" because of the small one and with "n" because of the capital one. Two ordinary
# letters or digits are never in one row, so "Pay1" and "Payl" stay different names.
_ROWS = (
    "&\ua778",
    "'\u02b9\u02bb\u02bc\u02bd\u02be\u02c8\u02ca\u02cb\ua78c",
    "0\u03bf\u043e",
    "1\u01c0\u0269\u026a\u03b9\u0456\u04cf\ua781\ua7fe",
    "2\u01a8\ua645\ua75b",
    "3\u021d\u025c\u0292\u0437\u04e1\ua76b",
    "5\u01bd",
    "6\u0431",
    "7\u0442",
    "8\u0223",
    "9\ua76f",
    "a\u0251\u03b1\u0430\uab64",
    "b\u0185\u03b2\u0432\u044c\ua7b5",
    "c\u03c3\u0441\u1d04",
    "d\u0501",
    "e\u03b5\u0435\u04bd\uab32",
    "f\u0192\u0284\u03dd\u1e9d\ua799\uab35",
    "g\u018d\u0261\u050d\u1d83",
    "h\u03b7\u043d\u04bb",
    "i\u01c0\u0269\u026a\u03b9\u0456\u04cf\ua647\ua781\ua7fe",
    "j\u0237\u029d\u03f3\u0458",
    "k\u03ba\u043a",
    "l\u01c0\u0269\u026a\u03b9\u0456\u04cf\ua781\ua7fe",
    "m\u03bc\u03fb\u043c",
    "n\u03bd",
    "o\u03bf\u03c3\u043e\u1d0f\u1d11\uab3d",
    "p\u00fe\u01bf\u03c1\u03f8\u0440",
    "q\u051b",
    "r\u024d\u0280\u0433\u1d26\uab47\uab48",
    "s\u01bd\u0455\ua731",
    "t\u03c4\u0442",
    "u\u028b\u03c5\u1d1c\ua79f\uab4e\uab52",
    "v\u03bd\u0475\u1d20",
    "w\u026f\u0448\u0461\u051d\u1d21\ua7fa",
    "x\u03c7\u0445\uab53",
    "y\u0263\u028f\u03b3\u03c5\u0443\u04af\u1d8c\u1eff\uab5a",
    "z\u03b6\u1d22\u2c6c",
    "\u0127\u045b",
    "\u0138\u03ba\u043a\u1d0b",
    "\u014b\u019e\u03b7",
    "\u0180\u0463\u048d",
    "\u0183\u0431",
    "\u0195\u050b",
    "\u01a8\u1d24\ua645",
    "\u01dd\u0259\u04d9",
    "\u0239\u0278\u03c6\u0444",
    "\u024d\u0493",
    "\u024f\u04b1",
    "\u0254\u037b\u1d10\u2184",
    "\u025b\u03b5\u0454\u0511\ua793",
    "\u025b\u0511\ua72b",
    "\u025c\u0437\u1d08",
    "\u0262\u050d",
    "\u0266\ua695",
    "\u0275\u03b8\u0473\u04e9\ua74b",
    "\u0283\u03c3",
    "\u0288\ua68d",
    "\u028c\u03bb\u043b",
    "\u028c\u1d27",
    "\u028d\u043c\u1d0d",
    "\u0298\ua669",
    "\u0299\u0432",
    "\u029c\u043d",
    "\u0371\u2c76",
    "\u0377\u0438\u1d0e",
    "\u037d\ua73f",
    "\u03b2\ua7b5\ua7d7",
    "\u03b3\u0433",
    "\u03b4\u1e9f",
    "\u03c0\u043f\u1d28",
    "\u03c3\u03db",
    "\u03c4\u0442\u1d1b\ua68d",
    "\u03c7\uab53\uab55",
    "\u03c8\u0471",
    "\u03c9\ua64d\ua7b7",
    "\u043b\u1d2b",
    "\u044f\u1d19",
    "\u0459\uab60",
    "\u049b\u2c6a",
    "\u049f\ua741",
    "\u04a3\u2c68",
    "\u04b7\u04cc",
    "\u1d18\u1d29",
)
_LOOKS = {
    character: frozenset(number for number, row in enumerate(_ROWS) if character in row)
    for character in set("".join(_ROWS))
}
_NO_LOOKS: frozenset[int] = frozenset()


def look_alike_key(segment: str) -> str:
    """Return the form of a name that looks_like compares."""
    # Upper case first, because the Turkish i without a dot only meets the ordinary i there.
    folded = unicodedata.normalize("NFKD", segment).upper().casefold()
    # The Turkish capital I leaves its dot behind as a separate accent.
    folded = folded.replace("i\u0307", "i")
    return re.sub(" +", " ", folded.translate(_REWRITTEN))


def looks_like(first: str, second: str) -> bool:
    """Tell whether two keys could be taken for the same name."""
    if _same_looks(first, second):
        return True
    # Greek beta looks like B, and also like the German sharp s, which a key holds as "ss".
    return "\u03b2" in first + second and any(
        _same_looks(a, b)
        for a in {first, first.replace("\u03b2", "ss")}
        for b in {second, second.replace("\u03b2", "ss")}
    )


def _same_looks(first: str, second: str) -> bool:
    return len(first) == len(second) and all(
        a == b or not _LOOKS.get(a, _NO_LOOKS).isdisjoint(_LOOKS.get(b, _NO_LOOKS))
        for a, b in zip(first, second)
    )


def starts_like(path: Sequence[str], prefix: Sequence[str]) -> bool:
    """Tell whether a path, given as keys, is inside a folder or looks as if it is."""
    return len(path) >= len(prefix) and all(looks_like(a, b) for a, b in zip(path, prefix))


def _groups() -> dict[str, str]:
    """Give each character one letter for all that it looks like, directly or through others."""
    group: dict[str, str] = {}
    for row in _ROWS:
        joined = {group.get(character, character) for character in row}
        first = min(joined)
        group.update({character: first for character, old in group.items() if old in joined})
        group.update({character: first for character in row})
    return group


_GROUPS = str.maketrans(_groups())


def _rough_forms(key: str) -> set[str]:
    # Two keys that look alike always share a form. The opposite is not true, so what is found
    # by form must still be compared. Beta has two forms, for the reason given in looks_like.
    return {key.translate(_GROUPS), key.replace("\u03b2", "ss").translate(_GROUPS)}


Folder = tuple[str, ...]


class FolderIndex(Generic[Value]):
    """Find the folders a path is in, or looks as if it is, without comparing it with all.

    It answers exactly like starts_like for each folder. Folders and paths are given as keys.
    """

    def __init__(self) -> None:
        self._inner: dict[str, dict[str, FolderIndex[Value]]] = {}
        self._here: list[tuple[int, Folder, Value]] = []
        self._count = 0

    def add(self, folder: Sequence[str], value: Value) -> None:
        place = self
        for key in folder:
            # The same place is listed under each form, so either one leads to it.
            known = [place._inner.setdefault(form, {}) for form in _rough_forms(key)]
            inner = known[0].get(key) or FolderIndex()
            for names in known:
                names[key] = inner
            place = inner
        place._here.append((self._count, tuple(folder), value))
        self._count += 1

    def find(self, path: Sequence[str]) -> list[tuple[Folder, Value]]:
        """Return the folders around a path, the most specific first, then in the order added."""
        found = list(self._here)
        places = [self]
        for key in path:
            # A name can look like several others, so more than one place can continue.
            places = [
                inner
                for place in places
                for name, inner in place._named(key).items()
                if looks_like(key, name)
            ]
            for place in places:
                found.extend(place._here)
        found.sort(key=lambda item: (-len(item[1]), item[0]))
        return [(folder, value) for _, folder, value in found]

    def _named(self, key: str) -> dict[str, "FolderIndex[Value]"]:
        return {
            name: inner
            for form in _rough_forms(key)
            for name, inner in self._inner.get(form, {}).items()
        }
