"""Makes text from outside safe to give to a model and to show to a reader.

The rules hold for every model provider and for every program that shows an answer.
"""

import re

# Characters that a reader does not see but a model reads, or that show text in another order.
# Written for use inside a [...] pattern:
#   U+202A-202E, U+2066-2069  text-direction embeddings, overrides and isolates
#   U+E0000-E0FFF             the tag block and the second block of variation selectors
#   U+FE00-FE0F               variation selectors, which only change how a character looks
#   the others                have no width, so a message can be written with them
# Left out on purpose, because Urdu, Persian and emoji need them: U+200C, U+200D, U+200E,
# U+200F and U+061C.
HIDDEN = (
    "\u00ad\u200b\u202a-\u202e\u2060-\u206f\ufe00-\ufe0f\ufeff\ufff9-\ufffb"
    "\U000e0000-\U000e0fff"
)
_HIDDEN = re.compile(f"[{HIDDEN}]")
_KEPT_BUT_INVISIBLE = "\u200c\u200d\u200e\u200f\u061c"

# Control characters except the tab and the line break. A terminal obeys them.
_CONTROLS = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f]")
# The start of a tag, a comment or an address in brackets, in HTML and in Markdown. A "<"
# before a space, a digit or "=" starts none of them.
_TAG = re.compile(r"<(?=[A-Za-z/!?])")
# What turns a name in brackets into a link or a picture: "](" right there, or "]:" where its
# address is given further down.
_LINK = re.compile(r"\](?=[(:])")


def without_hidden(text: str) -> str:
    return _HIDDEN.sub("", text)


def safe_answer(text: str) -> str:
    """Return the text with nothing in it that Markdown or HTML would act on.

    A picture would be loaded without a click, and its address can carry the question away.
    """
    # First, because a hidden character can stand in the middle of a link.
    text = re.sub("\r\n?", "\n", without_hidden(text))
    text = _CONTROLS.sub("", text)
    # From here on only spaces are added. Removing a tag or a link could join two harmless
    # halves into a new one, and the reader would not see what was there.
    return _LINK.sub("] ", _TAG.sub("< ", text))


def can_be_seen(text: str) -> bool:
    return any(not mark.isspace() and mark not in _KEPT_BUT_INVISIBLE for mark in text)


def safe_name(name: str | None) -> str | None:
    """Make a page title or a section name safe. None when there is nothing to see."""
    # One line, so a name cannot pretend to be the next line of a list.
    text = re.sub("[\n\t]", " ", safe_answer(name or ""))
    return text if can_be_seen(text) else None
