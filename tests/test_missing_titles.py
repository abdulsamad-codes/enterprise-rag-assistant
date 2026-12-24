"""A Markdown page without a `title` in its front matter still gets a title (FR-04)."""

import csv
import hashlib

import pytest

from src import cli
from src.core.chunk_store import ChunkStore
from src.core.config import KNOWN_DEPARTMENTS
from src.ingestion.chunking import Chunk, chunk_document
from src.ingestion.ingest import ingest

LONG = "word " * 30
PAGE = "company/annual-leave.md"


def title(text, path=PAGE):
    """The title of the page, which every chunk must share."""
    (found,) = {chunk.title for chunk in chunk_document(path, "general", text)}
    return found


@pytest.mark.parametrize("start", ["---\ntitle: Time off\n---\n", "---\ntitle: 'Time off'\nweight: 1\n---\n"])
def test_a_title_in_the_front_matter_always_wins(start):
    assert title(f"{start}# Leave\n\n{LONG}") == "Time off"


@pytest.mark.parametrize(
    "start",
    ["", "\n\n", "---\nweight: 1\n---\n", '---\ntitle: ""\n---\n', f"{LONG}\n\n", f"## Contents\n\n{LONG}\n\n"],
    ids=["first line", "empty lines", "no title", "empty title", "after text", "after a smaller heading"],
)
def test_the_first_main_heading_is_the_title(start):
    text = f"{start}# Leave policy\n\n{LONG}\n\n## Rules\n\n{LONG}\n\n# Appendix\n\n{LONG}"

    assert title(text) == "Leave policy"


def test_the_title_is_cleaned_like_a_section_name():
    assert title(f"# <i class='x'></i> The **leave** [policy](a.md) {{#leave}}\n\n{LONG}") == "The leave policy"
    assert len(title(f"# {'leave ' * 900}\n\n{LONG}")) <= 200


@pytest.mark.parametrize(
    "text",
    [
        LONG,
        f"## Rules\n\n{LONG}",
        f"```\n# install it\n```\n\n{LONG}",
        f"# \n\n{LONG}",
        f"#leave is a tag\n\n{LONG}",
    ],
    ids=["no heading", "smaller heading", "comment in code", "empty heading", "no space"],
)
def test_without_a_main_heading_the_file_name_is_the_title(text):
    assert title(text) == "annual-leave"


def test_an_empty_main_heading_does_not_hide_the_next_one():
    assert title(f"# \n\n# Leave\n\n{LONG}") == "Leave"


@pytest.mark.parametrize(
    ("path", "name"),
    [
        ("company/Annual Leave.MD", "Annual Leave"),
        ("company/v1.2.md", "v1.2"),
        ("company/\u0686\u06be\u0679\u06cc.md", "\u0686\u06be\u0679\u06cc"),
        # These names say nothing. Such a file is the front page of its folder.
        ("company/leave/_index.md", "leave"),
        ("company/leave/index.md", "leave"),
        ("company/leave/README.md", "leave"),
        ("index.md", "index"),
    ],
)
def test_the_title_from_a_file_name(path, name):
    assert title(LONG, path) == name


def test_the_text_the_ids_and_the_sections_stay_the_same():
    text = f"# Leave\n\n{LONG}\n\n## Rules\n\n{LONG}"

    chunks = chunk_document(PAGE, "general", text)

    assert [(chunk.chunk_id, chunk.text, chunk.section) for chunk in chunks] == [
        (f"{PAGE}#000", f"# Leave\n\n{LONG}\n", "Leave"),
        (f"{PAGE}#001", f"## Rules\n\n{LONG}", "Rules"),
    ]


def test_the_next_ingest_gives_unchanged_pages_their_title(tmp_path):
    text = f"# Leave\n\n{LONG}\n"
    checksum = hashlib.sha256(text.encode()).hexdigest()
    file = tmp_path / "data" / "general" / PAGE
    file.parent.mkdir(parents=True)
    file.write_bytes(text.encode())
    manifest = tmp_path / "manifest.csv"
    with manifest.open("w", newline="", encoding="utf-8") as output:
        csv.writer(output).writerows([["source_path", "department", "sha256"], [PAGE, "general", checksum]])
    store = ChunkStore(":memory:")
    try:
        # As version 4 of the chunking rules stored it.
        store.replace_document(PAGE, [Chunk(f"{PAGE}#000", PAGE, "general", text)], checksum=f"4:{checksum}")
        ingest(manifest, tmp_path / "data", store)
        assert [chunk.title for chunk in store.get_chunks(KNOWN_DEPARTMENTS)] == ["Leave"]
    finally:
        store.close()


def test_the_command_line_does_not_say_the_same_name_twice(tmp_path, capsys):
    path = str(tmp_path / "chunks.db")
    store = ChunkStore(path)
    store.replace_document(PAGE, chunk_document(PAGE, "general", f"# Leave\n\n{LONG}\n\n## Rules\n\n{LONG}"))
    store.close()

    cli.main(["ask", "--role", "new_hire", "--db", path, "word"])

    printed = capsys.readouterr().out.splitlines()
    assert f"Leave \u2014 {PAGE}#000" in printed
    assert f"Leave, section Rules \u2014 {PAGE}#001" in printed
