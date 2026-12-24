"""A change to the chunking rules must come with a new CHUNKING_VERSION."""

import hashlib

from src.ingestion import chunking

# The digest of the sample page's chunks, for the version that made them.
SAVED = {"2": "4a1a5a02532ef0aa63597a605a855feeb3b76d7e5d9a5e3e06418dddcab1b985"}


def _words(name, count):
    return " ".join(f"{name}{number}" for number in range(count))


# One page that meets every rule: front matter, a title, short sections, a heading inside
# code, a full section, a long list, long lines, long code blocks and an unclosed one.
SAMPLE = "\n".join(
    [
        "---",
        'title: "Sample page"',
        "---",
        "# Short start",
        "Brief.",
        "## Packed paragraphs",
        *(f"{_words(name, 140)}\n" for name in ("first", "second", "third")),
        "## Nineteen words, then twenty",
        _words("nineteen", 14),
        "## Twenty",
        _words("twenty", 19),
        "## Long list",
        "Introduction to the list.",
        "",
        *(f"- {_words(f'item{number}x', 11)}" for number in range(60)),
        "",
        "After the list.",
        "## Long line",
        _words("line", 350),
        "## Long code",
        "```",
        *(f"# {_words(f'code{number}x', 39)}\n" for number in range(10)),
        "```",
        "## Code over the hard limit",
        "```",
        *(f"{_words(f'big{number}x', 100)}\n" for number in range(11)),
        "```",
        "## Line over the hard limit",
        _words("huge", 1001),
        "## Not a fence",
        "```inline```",
        "",
        *(f"{_words(f'prose{number}x', 100)}\n" for number in range(5)),
        "```inline```",
        "## Unclosed code",
        "```",
        *(f"{_words(f'open{number}x', 40)}\n" for number in range(10)),
        "Short end.",
    ]
)


def test_changed_chunks_need_a_new_chunking_version():
    chunks = chunking.chunk_document("general/sample.md", "general", SAMPLE)
    made = "\n".join(f"{chunk.chunk_id}|{chunk.title}|{chunk.text}" for chunk in chunks)
    digest = hashlib.sha256(made.encode("utf-8")).hexdigest()

    # Without a new version, ingestion keeps the old chunks of every unchanged page.
    assert SAVED.get(chunking.CHUNKING_VERSION) == digest, (
        "The chunks changed. Give CHUNKING_VERSION in src/ingestion/chunking.py a value it "
        f"never had, and save this digest for it in SAVED: {digest}"
    )
