"""A change to the chunking rules must come with a new CHUNKING_VERSION."""

import hashlib

from src.ingestion import chunking

# The digest of the sample page's chunks, for the version that made them. Version 4 added the
# section names, which its digest includes; the text of the chunks stayed the same.
# Version 5 gives a title to pages without one. The sample has its own, so its digest is unchanged.
SAVED = {
    "3": "7bf46a7d26e992add827a56ca80ecc6333fb36f3ca3cd9f51e4a64eea044591e",
    "4": "c5b2f42dc4063fd6ae140364b2f1eb7b99335a7aa5401fb8fafd1d46c7f1ddcb",
    "5": "c5b2f42dc4063fd6ae140364b2f1eb7b99335a7aa5401fb8fafd1d46c7f1ddcb",
    "6": "c5b2f42dc4063fd6ae140364b2f1eb7b99335a7aa5401fb8fafd1d46c7f1ddcb",
}


def _words(name, count):
    return " ".join(f"{name}{number}" for number in range(count))


def _unspaced(start, count):
    # Different Chinese characters, with a full stop after every twentieth.
    return "".join(chr(0x4E00 + n) + "。" * (n % 20 == 19) for n in range(start, start + count))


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
        "## Paragraphs and a line without spaces",
        *(f"{_unspaced(start, 260)}\n" for start in (0, 260, 520)),
        _unspaced(780, 2100),
        "## Unclosed code",
        "```",
        *(f"{_words(f'open{number}x', 40)}\n" for number in range(10)),
        "Short end.",
    ]
)


def test_changed_chunks_need_a_new_chunking_version():
    chunks = chunking.chunk_document("general/sample.md", "general", SAMPLE)
    made = "\n".join(f"{chunk.chunk_id}|{chunk.title}|{chunk.section}|{chunk.text}" for chunk in chunks)
    digest = hashlib.sha256(made.encode("utf-8")).hexdigest()

    # Without a new version, ingestion keeps the old chunks of every unchanged page.
    assert SAVED.get(chunking.CHUNKING_VERSION) == digest, (
        "The chunks changed. Give CHUNKING_VERSION in src/ingestion/chunking.py a value it "
        f"never had, and save this digest for it in SAVED: {digest}"
    )
