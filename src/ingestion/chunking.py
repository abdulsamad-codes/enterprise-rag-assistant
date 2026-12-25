import re
from dataclasses import dataclass

from src.core import passage
from src.core.config import KNOWN_DEPARTMENTS
from src.retrieval.tokenizer import MARKS, UNSPACED


# Recognize heading markers once for reuse across every line and document.
_HEADING = re.compile(r"#{1,6} ")
_MIN_CHUNK_WORDS = 20
# The name is repeated with every source of an answer, so a huge heading is cut.
_MAX_SECTION_NAME = 200
# Repeated with every chunk of its page, so a huge title would leave no room for the text.
_MAX_TITLE = 200
# A code block or a single line may pass the normal limit, but no chunk passes this one: ten
# chunks go to the model with every question.
_HARD_LIMIT_WORDS = 1000

# Stored with every page's checksum, so a new value makes the next ingestion chunk every
# page again. Change it whenever the same page would give different chunks.
CHUNKING_VERSION = "6"

# A hyphen between a letter and the end of a line, and the first letter of the next line. The
# two special hyphens are U+00AD, which marks where a word may be cut, and U+2010.
# Both patterns start only where a run of letters starts; otherwise one enormous word would be
# read again from each of its letters.
_CUT_WORD = re.compile(r"(?<![^\W\d_])([^\W\d_]+)[-\u00ad\u2010][ \t]*\n[ \t]*(?=([^\W\d_]+))")
_COMPOUND = re.compile(r"(?<![^\W\d_])([^\W\d_]+)[-\u2010](?=([^\W\d_]+))")
_HAS_UNSPACED = re.compile(f"[{UNSPACED}]")
# One or two letters of an unspaced script with the punctuation around them, or a word of
# another script. Every character belongs to a match, so the matches add up to the text.
_UNSPACED_LETTER = f"[{UNSPACED}][{MARKS}]*"
_PUNCTUATION = r"[^\w\s]*"
_WORD = re.compile(
    f"\\s*(?:{_PUNCTUATION}{_UNSPACED_LETTER}(?:{_UNSPACED_LETTER})?{_PUNCTUATION}"
    f"|[^\\s{UNSPACED}]+)\\s*"
)

# A picture stored as text: its address is the whole picture, written as letters. The letters
# of the address match only here, right after the marks that start an address, so an ordinary
# word is never taken for a picture. The "+" after a repeat keeps each pattern fast.
_DATA = r"data:[^\s,()<>\"']{0,200};base64,"
_LETTERS = r"[A-Za-z0-9+/=_%-]"
# Markdown, a reference definition such as "[map]: data:...", and HTML.
_PICTURE = re.compile(
    rf"(\]\(\s*+<?|\]:\s*+<?|\bsrc\s*+=\s*+[\"']?){_DATA}{_LETTERS}*+", re.IGNORECASE
)
# In HTML the letters may go on over several lines, but only up to the closing quote. Without
# one, the next line could be ordinary text.
_PICTURE_ON_LINES = re.compile(
    rf"(\bsrc\s*+=\s*+([\"'])){_DATA}{_LETTERS}*+(?:[ \t]*+\r?\n[ \t]*+{_LETTERS}++)*+"
    r"(?=(?:\r?\n[ \t]*+)?\2)",
    re.IGNORECASE,
)


def _without_pictures(text: str) -> str:
    """Drop the address of every picture stored as text. Its description and the rest stay."""
    # Nobody can search for or read these letters, and one picture can fill hundreds of chunks.
    return _PICTURE.sub(r"\1", _PICTURE_ON_LINES.sub(r"\1", text))


def strip_front_matter(text: str) -> str:
    # Keep line endings so removing metadata does not rewrite the remaining body.
    lines = text.splitlines(keepends=True)
    # Only a delimiter on the first line at column zero can open front matter.
    if lines and lines[0].rstrip() == "---":
        # Start after the opening line and stop at the first whole closing delimiter.
        for index in range(1, len(lines)):
            if lines[index].rstrip() == "---":
                # Reuse the original line endings, including any trailing newline.
                return "".join(lines[index + 1:])

    # Missing or unclosed metadata must leave the original content untouched.
    return text


def extract_title(text: str) -> str | None:
    # Preserve line endings while inspecting the page metadata.
    lines = text.splitlines(keepends=True)
    # A title can only come from front matter opened by the first line.
    if not lines or lines[0].rstrip() != "---":
        return None

    # Locate the first closing delimiter so body content is never treated as metadata.
    closing_index = None
    for index in range(1, len(lines)):
        if lines[index].rstrip() == "---":
            closing_index = index
            break

    # An unclosed metadata block is not safe to interpret as front matter.
    if closing_index is None:
        return None

    # Read only the exact title field from the closed metadata block.
    for line in lines[1:closing_index]:
        if not line.startswith("title:"):
            continue

        # Remove the YAML key and optional surrounding quote characters.
        value = line[len("title:") :].strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        return value or None

    # Pages without a title metadata field have no citation title.
    return None


# Freeze labels and text so later pipeline stages cannot accidentally reassign them.
@dataclass(frozen=True)
class Chunk:
    chunk_id: str
    document_id: str
    department: str
    text: str
    # Optional metadata keeps untitled pages valid while preserving old constructors.
    title: str | None = None
    # Position in the file, starting at 1. Only a PDF has pages.
    page: int | None = None
    # The heading the text stands under. Only Markdown has headings we can trust.
    section: str | None = None


def chunk_document(
    source_path: str, department: str, text: str, max_words: int = 300
) -> list[Chunk]:
    # Reject a bad label before any splitting occurs or any chunk can exist.
    if department not in KNOWN_DEPARTMENTS:
        raise ValueError(f"Unknown department: {department!r}")

    # Read the title before stripping because it lives inside the front matter block.
    title = extract_title(text)
    # Remove metadata from the whole page before headings can separate it into chunks.
    text = _without_pictures(strip_front_matter(text))

    sections = split_into_sections(text)
    # Every page gets a title, because a citation must name its document (FR-04).
    title = (title or _title_from_heading(sections) or _title_from_path(source_path))[:_MAX_TITLE]
    room = _room(source_path, title)

    # Split at headings first, then pack each section without mixing separate topics.
    pieces = []
    for section in sections:
        # Only the first piece of a long section holds the heading, so every piece keeps the name.
        name = _section_name(section)
        for part in split_long_section(section, max_words):
            pieces.extend((piece, name) for piece in _cut_to_size(part, room))

    # Blank lines (for example after front matter) form whitespace-only pieces with nothing
    # to search; drop them before numbering so chunk IDs stay consecutive from #000.
    pieces = [(piece, name) for piece, name in pieces if piece.strip()]

    # Merging keeps the order, so the names can be handed out again piece by piece.
    names = iter([name for _piece, name in pieces])
    groups = _merge_short([piece for piece, _name in pieces], "\n\n", room)

    # Source-based IDs are repeatable for unchanged input and distinguish pages without randomness.
    return [
        Chunk(
            chunk_id=f"{source_path}#{index:03d}",
            document_id=source_path,
            # Preserve the supplied manifest department for later access filtering.
            department=department,
            text="\n\n".join(group),
            # Copy the page title to every chunk so citations retain page identity.
            title=title,
            section=_main_section([(piece, next(names)) for piece in group]),
        )
        for index, group in enumerate(groups)
    ]


def chunk_pdf(
    source_path: str, department: str, pages: list[str], max_words: int = 300
) -> list[Chunk]:
    """Cut the text of a PDF, given page by page as read_pdf returns it.

    A chunk never crosses a page, so a citation names exactly one. Markdown rules do not
    apply: in a PDF, "#", "---" and backticks are ordinary characters.
    """
    if department not in KNOWN_DEPARTMENTS:
        raise ValueError(f"Unknown department: {department!r}")

    # The title stored inside a PDF is often left over from another file.
    title = re.sub(r"\.pdf$", "", source_path.rsplit("/", 1)[-1], flags=re.IGNORECASE)[:_MAX_TITLE]
    room = _room(source_path, title)

    # Collected from every page first, because a compound may be cut before it is seen whole.
    compounds = {_pair(found) for text in pages for found in _COMPOUND.finditer(text)}

    numbered = []
    # Counted from 1 with empty pages included, as a PDF viewer does.
    for page, text in enumerate(pages, start=1):
        lines = []
        for line in _join_cut_words(text, compounds).split("\n"):
            lines.extend(_cut_long_line(line, max_words))
        # PDF text rarely has empty lines between paragraphs, so it is packed line by line.
        parts = _pack(lines, "\n", max_words)
        pieces = [piece for part in parts for piece in _cut_to_size(part, room) if piece.strip()]
        numbered.extend((page, "\n".join(group)) for group in _merge_short(pieces, "\n", room))

    return [
        Chunk(
            chunk_id=f"{source_path}#{index:03d}",
            document_id=source_path,
            department=department,
            text=piece,
            title=title,
            page=page,
        )
        for index, (page, piece) in enumerate(numbered)
    ]


def _pair(found: re.Match) -> tuple[str, str]:
    # The words on both sides of the hyphen; "Sous-traitant" is the same compound.
    return found[1].casefold(), found[2].casefold()


def _join_cut_words(text: str, compounds: set[tuple[str, str]]) -> str:
    # Without this, a search for "treatment" misses a page that holds "treat-" and "ment".
    def join(cut: re.Match) -> str:
        # A capital letter stays apart, because it usually starts the second half of a name.
        if cut[2][0].isupper():
            return cut[0]
        # Without the hyphen, "sous-" and "traitant" would become a word nobody searches for.
        return f"{cut[1]}-" if _pair(cut) in compounds else cut[1]

    return _CUT_WORD.sub(join, text)


def _title_from_heading(sections: list[str]) -> str | None:
    """Return the first main heading that has words, cleaned like a section name."""
    # The sections already leave out a "#" line inside a code block, which is a comment.
    names = (_section_name(section) for section in sections if section.startswith("# "))
    return next((name for name in names if name), None)


def _title_from_path(source_path: str) -> str:
    *folders, file = source_path.split("/")
    name = re.sub(r"\.md$", "", file, flags=re.IGNORECASE)
    # Many folders hold a file with one of these names, so only the folder tells them apart.
    if folders and name.lower() in {"index", "_index", "readme"}:
        return folders[-1]
    return name


def _section_name(section: str) -> str | None:
    """The heading of a section as a reader sees it, or None for text above the first heading."""
    heading = section.split("\n", 1)[0]
    if not _HEADING.match(heading):
        return None
    # Cut before the patterns run, so a huge line cannot make them slow.
    name = heading.lstrip("#")[: 5 * _MAX_SECTION_NAME]
    name = re.sub(r"<[^<>]*>", "", name)  # HTML, such as an icon.
    name = re.sub(r"\{#[^{}]*\}\s*$", "", name)  # The name of a link target: {#leave}
    name = re.sub(r"\[([^\[\]]*)\]\([^()]*\)", r"\1", name)  # A link keeps only its text.
    name = re.sub(r"\s#+\s*$", "", name)  # Closing marks: "## Leave ##"
    # Underscores stay, because in a heading they are usually part of a name.
    name = " ".join(name.replace("**", "").replace("`", "").split())
    return name[:_MAX_SECTION_NAME] or None


def _main_section(parts: list[tuple[str, str | None]]) -> str | None:
    # A chunk can hold several short sections. The first name would often be a heading with
    # nothing under it, so the one with most of the words is used; the earlier one wins a tie.
    words = {}
    for piece, name in parts:
        words[name] = words.get(name, 0) + count_words(piece)
    return max(words, key=words.get)


def _merge_short(pieces: list[str], separator: str, room: int) -> list[list[str]]:
    """Group pieces so that none is too short alone. The caller joins each group."""
    def text(group: list[str]) -> str:
        return separator.join(group)

    # Fold short pieces into the following piece in document order.
    groups = []
    for piece in pieces:
        last = text(groups[-1]) if groups else ""
        if groups and count_words(last) < _MIN_CHUNK_WORDS and _fits(last, piece, separator, room):
            groups[-1].append(piece)
        else:
            groups.append([piece])

    # A final short group has no successor, so keep it with its predecessor.
    if len(groups) > 1:
        before, last = map(text, groups[-2:])
        if count_words(last) < _MIN_CHUNK_WORDS and _fits(before, last, separator, room):
            short = groups.pop()
            groups[-1].extend(short)
    return groups


def count_words(text: str) -> int:
    """Count words in any language. Without spaces, every two letters count as one word."""
    if text.isascii() or not _HAS_UNSPACED.search(text):
        return len(text.split())
    return len(_WORD.findall(text))


def _fits(first: str, second: str, separator: str, room: int) -> bool:
    return (
        count_words(first) + count_words(second) <= _HARD_LIMIT_WORDS
        and passage.cost(first + separator + second) <= room
    )


def _room(source_path: str, title: str) -> int:
    # The number of the chunk is not known yet. No page has more than ten digits of them.
    return passage.room(f"{source_path}#" + "0" * 10, title)


# Where a text that is too large is cut, best place first. The match belongs to the part
# before the cut.
_PLACES = [
    re.compile(r"\n{2,}"),
    re.compile(r"\n"),
    # A full stop inside a number or an address has no space after it. The others need none.
    # Each row of marks is read once, from its first mark, and "+" after a repeat means that
    # nothing is given back. Otherwise a long row would be read again from every mark in it.
    re.compile(r"(?<![.!?])[.!?]++[\"')\]]*+[ \t]++|[\u06d4\u061f\u0964\u3002\uff01\uff1f]+\s*"),
    re.compile(r"\s+"),
]
# What a reader sees as one character: a pair of flag letters, or a character with its marks,
# and everything that a joiner ties to it.
_MARK = f"[{MARKS}\ufe00-\ufe0f\U0001f3fb-\U0001f3ff]"
_CHARACTER = re.compile(
    f"[\U0001f1e6-\U0001f1ff]{{2}}|.{_MARK}*(?:\u200d.{_MARK}*)*\u200d?", re.DOTALL
)


def _cut_to_size(text: str, room: int) -> list[str]:
    """Cut a text so that every piece can be sent. Only line breaks and spaces get lost."""
    return [text] if passage.cost(text) <= room else _cut_at(0, text, room)


def _cut_at(level: int, text: str, room: int) -> list[str]:
    """Cut a text that is too large at one kind of place, and what is still too large at the next."""
    if level == len(_PLACES):
        return _cut_word(text, room)

    parts, start = [], 0
    for place in _PLACES[level].finditer(text):
        parts.append(text[start : place.end()])
        start = place.end()
    parts.append(text[start:])

    pieces, current, used = [], [], 0
    for part in parts:
        needed = passage.cost(part)
        if current and used + needed > room:
            pieces.append("".join(current))
            current, used = [], 0
        if needed > room:
            pieces.extend(_cut_at(level + 1, part, room))
        else:
            current.append(part)
            used += needed
    pieces.append("".join(current))
    return [piece.strip("\n") for piece in pieces if piece.strip()]


def _cut_word(text: str, room: int) -> list[str]:
    """Cut a text without any better place, between two characters as a reader sees them."""
    pieces, start = [], 0
    while start < len(text):
        # No character costs less than a byte, except hidden ones, which cost nothing.
        piece = text[start : start + max(room, 1)]
        while len(piece) > 1 and (needed := passage.cost(piece)) > room:
            piece = piece[: max(1, min(len(piece) - 1, len(piece) * room // needed))]
        if start + len(piece) < len(text):
            # Read a little further, to see whether the last character goes on.
            seen = text[start : start + len(piece) + 50]
            whole = 0
            for character in _CHARACTER.finditer(seen):
                if character.end() > len(piece):
                    break
                whole = character.end()
            # One endless character is cut all the same.
            piece = piece[: whole or len(piece)]
        pieces.append(piece)
        start += len(piece)
    return pieces


def _is_fence(line: str) -> bool:
    # A line with more backticks after the opening ones, such as ```a```, closes itself.
    line = line.strip()
    return line.startswith("```") and "`" not in line.lstrip("`")


def split_into_sections(text: str) -> list[str]:
    # Keep finished sections separate from the lines still being collected.
    sections = []
    current = []
    # Remember whether lines belong to a code example rather than document headings.
    in_code_block = False

    # Read one line at a time so headings can mark section boundaries.
    for line in text.splitlines():
        # Opening and closing backtick fences switch how subsequent lines are treated.
        if _is_fence(line):
            in_code_block = not in_code_block

        # Save existing content before a new heading, avoiding an empty first section.
        # Hash lines inside code examples must stay in the current section.
        if _HEADING.match(line) and not in_code_block and current:
            sections.append("\n".join(current))
            current = []

        # Keep every line, including the heading that begins a section.
        current.append(line)

    # The final section has no following heading to trigger saving it in the loop.
    if current:
        sections.append("\n".join(current))

    # Return the completed sections for later chunking stages.
    return sections


def split_long_section(section: str, max_words: int) -> list[str]:
    # A Windows blank line must separate paragraphs like any other.
    text = section.replace("\r\n", "\n").replace("\r", "\n")

    # Use paragraph boundaries to keep related sentences together. Only a paragraph over the
    # limit is cut, between its lines: packing puts the lines of any other back together.
    parts = []
    for paragraph in _paragraphs(_lines_and_blocks(text, max_words)):
        parts.extend(_pack(paragraph, "\n", max_words))
    return _pack(parts, "\n\n", max_words)


def _lines_and_blocks(text: str, max_words: int) -> list[str]:
    # A code block becomes one item, so no later step can cut it.
    items = []
    opening = None
    for line in text.split("\n"):
        items.extend(_cut_long_line(line, max_words))
        if not _is_fence(line):
            continue
        if opening is None:
            opening = len(items) - 1
            continue
        block = "\n".join(items[opening:])
        # A block over the hard limit stays separate lines, like ordinary text. So does one
        # that never closes: it would put the rest of the section in one chunk.
        if count_words(block) <= _HARD_LIMIT_WORDS:
            items[opening:] = [block]
        opening = None
    return items


def _cut_long_line(line: str, max_words: int) -> list[str]:
    if count_words(line) <= _HARD_LIMIT_WORDS:
        return [line]
    # Each word keeps the spaces around it, so the pieces add up to the original line.
    pattern = _WORD if _HAS_UNSPACED.search(line) else re.compile(r"\s*\S+\s*")
    words = pattern.findall(line)
    return ["".join(words[i : i + max_words]) for i in range(0, len(words), max_words)]


def _paragraphs(items: list[str]) -> list[list[str]]:
    # An empty line ends a paragraph. One that follows a break, or ends the text, is content,
    # so joining the paragraphs again gives the same text.
    paragraphs = [[]]
    for index, item in enumerate(items):
        if item == "" and paragraphs[-1] and index < len(items) - 1:
            paragraphs.append([])
        else:
            paragraphs[-1].append(item)
    return paragraphs


def _pack(parts: list[str], separator: str, max_words: int) -> list[str]:
    # Join neighbouring parts until the next one would exceed the limit. A part that alone
    # exceeds it stays whole.
    pieces = []
    current = []
    current_words = 0

    for part in parts:
        words = count_words(part)
        # Save the parts so far before the next one would exceed the limit.
        if current and current_words + words > max_words:
            pieces.append(separator.join(current))
            current = []
            current_words = 0

        current.append(part)
        current_words += words

    # The last piece has no following part to trigger saving it in the loop.
    if current:
        pieces.append(separator.join(current))
    return pieces
