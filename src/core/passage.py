"""How one passage is written for a model, and how large it may be.

Kept apart from the loading of documents and from the prompt, because both need the same
answer: a passage that is loaded must be one that can be sent.
"""

import json
import re

# In bytes, because a token is never smaller than a byte, whatever the language. The largest
# passage of the demo pages has 11,051. A change here changes the chunks of large pages, so it
# needs a new CHUNKING_VERSION too.
MAX_PASSAGE_BYTES = 12_000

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


def without_hidden(text: str) -> str:
    return _HIDDEN.sub("", text)


# Characters JSON allows inside a string but that must not appear in ours as they are.
# < and > could spell a marker. The next two groups end a line for some readers, and
# JSON escapes only the ones below a space. The last is half of a character pair, which
# cannot be encoded as UTF-8 and would make the request fail. Hidden characters are removed
# from every field but the ID, where the model must at least see them as codes.
_UNSAFE = re.compile("[<>\x7f-\x9f\u2028\u2029\ud800-\udfff" + HIDDEN + "]")


def as_json(value: str | dict[str, str]) -> str:
    """Write text from outside as one line of JSON that it cannot break out of.

    Escaping replaces removal: a removed marker can leave another one behind, and it
    loses text. The model's reply is JSON too, so an id copied in its escaped form is
    decoded back to the exact id before the citation check compares it.
    """
    # ensure_ascii=False keeps other languages readable instead of turning them to codes.
    text = json.dumps(value, ensure_ascii=False)
    return _UNSAFE.sub(lambda match: _code(match.group()), text)


def _code(character: str) -> str:
    number = ord(character)
    # JSON writes a character above U+FFFF as two codes, and json.dumps knows which.
    return f"\\u{number:04x}" if number < 0x10000 else json.dumps(character)[1:-1]


def passage_line(chunk_id: str, title: str | None, text: str) -> str:
    """The line that stands for one passage in the prompt."""
    # The ID keeps every character, because citations are compared with it exactly.
    document = {"id": chunk_id}
    title = without_hidden(title or "")
    if title:
        # Titles are shown in citations (design section 5), so the model sees them too.
        document["title"] = title
    document["text"] = without_hidden(text)
    return as_json(document)


def size(text: str) -> int:
    return len(text.encode("utf-8"))


def cost(text: str) -> int:
    """The bytes this text adds to a passage. The costs of two texts add up."""
    # The same number as size(as_json(...)) without the two quotation marks. The codes are
    # counted and not written, because this runs many times on a large page. Each has six
    # bytes: the characters with longer codes are all hidden ones, which are gone here.
    line = json.dumps(without_hidden(text), ensure_ascii=False)
    plain = _UNSAFE.sub("", line)
    return size(plain) + 6 * (len(line) - len(plain)) - 2


def room(chunk_id: str, title: str | None) -> int:
    """The bytes that are left for the text of a passage."""
    return MAX_PASSAGE_BYTES - size(passage_line(chunk_id, title, ""))
