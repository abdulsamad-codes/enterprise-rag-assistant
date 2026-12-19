import re
from dataclasses import dataclass

from src.core.config import KNOWN_DEPARTMENTS


# Recognize heading markers once for reuse across every line and document.
_HEADING = re.compile(r"#{1,6} ")
_MIN_CHUNK_WORDS = 20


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


def chunk_document(
    source_path: str, department: str, text: str, max_words: int = 300
) -> list[Chunk]:
    # Reject a bad label before any splitting occurs or any chunk can exist.
    if department not in KNOWN_DEPARTMENTS:
        raise ValueError(f"Unknown department: {department!r}")

    # Read the title before stripping because it lives inside the front matter block.
    title = extract_title(text)
    # Remove metadata from the whole page before headings can separate it into chunks.
    text = strip_front_matter(text)

    # Split at headings first, then pack each section without mixing separate topics.
    pieces = []
    for section in split_into_sections(text):
        pieces.extend(split_long_section(section, max_words))

    # Blank lines (for example after front matter) form whitespace-only pieces with nothing
    # to search; drop them before numbering so chunk IDs stay consecutive from #000.
    pieces = [piece for piece in pieces if piece.strip()]

    # Fold short pieces into the following piece in document order.
    merged = []
    for piece in pieces:
        if merged and len(merged[-1].split()) < _MIN_CHUNK_WORDS:
            merged[-1] += "\n\n" + piece
        else:
            merged.append(piece)

    # A final short piece has no successor, so keep it with its predecessor.
    if len(merged) > 1 and len(merged[-1].split()) < _MIN_CHUNK_WORDS:
        last = merged.pop()
        merged[-1] += "\n\n" + last
    pieces = merged

    # Source-based IDs are repeatable for unchanged input and distinguish pages without randomness.
    return [
        Chunk(
            chunk_id=f"{source_path}#{index:03d}",
            document_id=source_path,
            # Preserve the supplied manifest department for later access filtering.
            department=department,
            text=piece,
            # Copy the page title to every chunk so citations retain page identity.
            title=title,
        )
        for index, piece in enumerate(pieces)
    ]


def split_into_sections(text: str) -> list[str]:
    # Keep finished sections separate from the lines still being collected.
    sections = []
    current = []
    # Remember whether lines belong to a code example rather than document headings.
    in_code_block = False

    # Read one line at a time so headings can mark section boundaries.
    for line in text.splitlines():
        # Opening and closing backtick fences switch how subsequent lines are treated.
        if line.strip().startswith("```"):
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
    # Use paragraph boundaries to keep related sentences together.
    paragraphs = section.split("\n\n")
    # Track finished pieces separately from the paragraphs and word count being collected.
    pieces = []
    current = []
    current_words = 0

    for paragraph in paragraphs:
        # Count whitespace-separated words to measure the piece against the soft limit.
        words = len(paragraph.split())
        # Save existing paragraphs before the next one would exceed the limit.
        if current and current_words + words > max_words:
            pieces.append("\n\n".join(current))
            current = []
            current_words = 0

        # Keep each paragraph whole, even when it alone exceeds the soft limit.
        current.append(paragraph)
        current_words += words

    # The last piece has no following paragraph to trigger saving it in the loop.
    if current:
        pieces.append("\n\n".join(current))

    # Return the packed pieces for later chunking stages.
    return pieces
