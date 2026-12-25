"""A page of any size is cut into passages that the model can be sent.

Without this a passage over the limit is stored and found, but never sent, so nobody gets an
answer from it. Sizes are bytes of the line that is really sent: ID, title and JSON marks
count too.
"""

import ast
import hashlib
import itertools
import json
import time
from pathlib import Path

import pytest

from src.core.chunk_store import ChunkStore
from src.core.config import KNOWN_DEPARTMENTS
from src.generation import prompt as prompts
from src.generation.prompt import DOCUMENTS_START, build_prompt, fit_passages
from src.ingestion.chunking import Chunk, chunk_document, chunk_pdf
from src.ingestion.ingest import ingest
from src.retrieval.bm25 import BM25Index

ROOT = Path(__file__).resolve().parents[1]
PATH = "hr/leave.md"
LIMIT = prompts.MAX_PASSAGE_BYTES


def markdown(text):
    return chunk_document(PATH, "people", text)


def pdf(text):
    return chunk_pdf("hr/leave.pdf", "people", [text])


BOTH = pytest.mark.parametrize("cut", [markdown, pdf])


def all_fit(chunks, limit=LIMIT):
    """True if the prompt would take each of these chunks."""
    for chunk in chunks:
        lines = build_prompt("?", [chunk]).split("\n")
        # Measured here as well, so a wrong way to count cannot hide on both sides.
        if len(lines[lines.index(DOCUMENTS_START) + 1].encode("utf-8")) > limit:
            return False
        if fit_passages("?", [chunk]) != ([chunk], ()):
            return False
    return bool(chunks)


def texts(chunks):
    return [chunk.text.strip() for chunk in chunks]


def letters(text):
    """The text without spaces and line breaks, which may be lost where a page is cut."""
    return "".join(text.split())


def words(count, name="word", letter="x", size=100):
    """Long words, so that a passage is too large long before it has too many words."""
    return [f"{name}{number}".ljust(size, letter) for number in range(count)]


# --- where a passage is cut ---

# Two of these make a part of 7,000 bytes. Two parts do not fit into one passage, but one and
# a half do, so a cut inside a part instead of between two parts shows.
HALVES = [" ".join(words(35, f"part{number}half")) for number in range(6)]


def test_a_cut_is_made_between_paragraphs_before_lines():
    paragraphs = ["\n".join(HALVES[i : i + 2]) for i in (0, 2, 4)]

    # Markdown only: a PDF does not show where its paragraphs end.
    assert texts(markdown("\n\n".join(paragraphs))) == paragraphs


@BOTH
def test_a_cut_is_made_between_lines_before_sentences(cut):
    lines = [f"{HALVES[i]}. {HALVES[i + 1]}." for i in (0, 2, 4)]

    assert texts(cut("\n".join(lines))) == lines


# Sentences of 7,000 bytes, without the mark at their end.
ENGLISH = [" ".join(HALVES[i : i + 2]) for i in (0, 2, 4)]
URDU = [" ".join(words(70, f"جملہ{number}", "ی", 50)) for number in range(3)]
# Chinese letters with long links between them, and no space anywhere.
CHINESE = ["".join(f"请假{word}" for word in words(70, f"s{number}w", size=94)) for number in range(3)]


@BOTH
@pytest.mark.parametrize(("sentences", "end", "space"), [
    pytest.param(ENGLISH, ".", " ", id="full stop"),
    pytest.param(ENGLISH, "?", " ", id="question mark"),
    pytest.param(ENGLISH, "!", " ", id="exclamation mark"),
    pytest.param(URDU, "۔", " ", id="Urdu full stop"),
    pytest.param(URDU, "؟", " ", id="Urdu question mark"),
    pytest.param(CHINESE, "。", "", id="Chinese full stop"),
    pytest.param(CHINESE, "？", "", id="Chinese question mark"),
    pytest.param(CHINESE, "！", "", id="Chinese exclamation mark"),
])
def test_a_cut_is_made_between_sentences_before_words(cut, sentences, end, space):
    whole = [sentence + end for sentence in sentences]

    assert texts(cut(space.join(whole))) == whole


@BOTH
@pytest.mark.parametrize("letter", ["x", "ی"], ids=["English", "Urdu"])
def test_a_cut_is_made_between_words_before_letters(cut, letter):
    line = words(250, letter=letter)

    chunks = cut(" ".join(line))

    assert all_fit(chunks)
    assert [word for chunk in chunks for word in chunk.text.split()] == line


@BOTH
@pytest.mark.parametrize("letter", ["x", "ی", "\U0001d54f"], ids=["one byte", "two bytes", "four bytes"])
def test_a_word_is_cut_only_when_it_is_too_large_alone(cut, letter):
    huge = letter * 50_000

    chunks = cut(f"Before the file. {huge} After the file.")

    assert all_fit(chunks)
    assert letters("".join(texts(chunks))) == letters(f"Before the file. {huge} After the file.")
    # The words around it stay whole, so they can still be found.
    assert "Before the file." in chunks[0].text and "After the file." in chunks[-1].text
    # Not one passage more than needed, apart from the two ends.
    assert len(chunks) <= len(huge.encode()) // LIMIT + 3


@BOTH
@pytest.mark.parametrize("character", [
    "e\u0301",
    "ب\u0651\u0650",
    "ی\u0654",
    "\u0915\u093f",
    "\u0e01\u0e34\u0e49",
    "\U0001f468\u200d\U0001f469\u200d\U0001f467",
    "\U0001f44d\U0001f3fd",
    "\U0001f1f5\U0001f1f0",
], ids=["accent", "Urdu vowel marks", "Urdu hamza", "Hindi", "Thai", "family", "skin tone", "flag"])
def test_a_cut_is_never_made_inside_a_character(cut, character):
    # What a reader sees as one character can be several. One "x" moves the cut each time.
    for before in ("", "x", "xx", "xxx"):
        chunks = cut(before + character * 9_000)

        assert all_fit(chunks)
        parts = [letters(chunk.text) for chunk in chunks]
        parts[0] = parts[0].removeprefix(before)
        assert [part.replace(character, "") for part in parts] == [""] * len(parts)


@BOTH
def test_a_character_without_end_is_cut_all_the_same(cut):
    # One letter with 30,000 marks is an attack or a damaged file. The limit comes first.
    text = "ب" + "\u0651" * 30_000

    chunks = cut(text)

    assert all_fit(chunks)
    assert "".join(texts(chunks)) == text


# --- what counts towards the size ---


@BOTH
@pytest.mark.parametrize("mark", ['"', "\\", "<", "\x07"], ids=ascii)
def test_characters_that_are_sent_as_codes_count_as_codes(cut, mark):
    text = mark * 11_000

    chunks = cut(text)

    assert all_fit(chunks)
    assert "".join(texts(chunks)) == text


@pytest.mark.parametrize("title", ["t" * 13_000, "ی" * 7_000, "<" * 3_000], ids=["long", "Urdu", "codes"])
def test_a_huge_title_leaves_room_for_the_text(title):
    # Every passage of the page carries the title, so a huge one would block the whole page.
    chunks = markdown(f"---\ntitle: {title}\n---\nThe form is on the wall.")

    assert all_fit(chunks)
    assert texts(chunks) == ["The form is on the wall."]
    assert chunks[0].title and title.startswith(chunks[0].title)


def test_a_title_takes_its_part_of_the_room():
    # Long, but an ordinary size for a file full of long names.
    title = "Annual leave " * 14
    chunks = markdown(f"---\ntitle: {title}\n---\n" + "x" * 30_000)

    assert all_fit(chunks)
    assert {chunk.title for chunk in chunks} == {title.strip()}


# --- what every part keeps ---


def page_with_everything():
    return "\n".join([
        "Introduction to the rules.",
        "",
        "# Leave",
        *(" ".join(words(12, f"line{number}w", size=200)) for number in range(12)),
        "",
        "```",
        *(" ".join(words(8, f"code{number}w", size=400)) for number in range(6)),
        "```",
        "## Urdu",
        "۔ ".join(URDU) + "۔",
        "## Chinese",
        "。".join(CHINESE) + "。",
        "## Data",
        "The picture: " + "A1b2" * 9_000,
        "",
        "The end.",
    ])


@BOTH
def test_no_text_is_lost_or_doubled(cut):
    text = page_with_everything()

    chunks = cut(text)

    assert all_fit(chunks)
    # The same letters in the same order.
    assert "".join(letters(chunk.text) for chunk in chunks) == letters(text)


@BOTH
def test_a_word_is_never_joined_to_its_neighbour(cut):
    text = "\n\n".join(" ".join(words(40, f"p{number}w", size=150)) for number in range(6))

    chunks = cut(text)

    assert all_fit(chunks)
    assert [word for chunk in chunks for word in chunk.text.split()] == text.split()


def test_every_part_keeps_its_section_department_and_title():
    huge = "x" * 40_000
    text = f"---\ntitle: Leave policy\n---\n# Annual leave\n{huge}\n# Sick leave\n{huge}"

    chunks = markdown(text)

    assert all_fit(chunks)
    sections = [chunk.section for chunk in chunks]
    assert set(sections) == {"Annual leave", "Sick leave"}
    assert sections == sorted(sections)
    assert {(chunk.title, chunk.department, chunk.document_id, chunk.page) for chunk in chunks} == {
        ("Leave policy", "people", PATH, None)
    }
    assert [chunk.chunk_id for chunk in chunks] == [f"{PATH}#{n:03d}" for n in range(len(chunks))]


def test_every_part_keeps_its_page():
    huge = "x" * 40_000

    chunks = chunk_pdf("hr/leave.pdf", "people", ["First page.", huge, "", huge, "Last page."])

    assert all_fit(chunks)
    pages = [chunk.page for chunk in chunks]
    assert pages == sorted(pages) and set(pages) == {1, 2, 4, 5}
    for page in (2, 4):
        assert letters("".join(chunk.text for chunk in chunks if chunk.page == page)) == huge
    assert [chunk.chunk_id for chunk in chunks] == [f"hr/leave.pdf#{n:03d}" for n in range(len(chunks))]


def test_short_sections_are_not_joined_beyond_the_limit():
    # Under 20 words a section joins the next one. These have ten words, but 7,000 bytes.
    text = "\n".join(f"# {name}\n" + " ".join(words(10, name, size=700)) for name in ("First", "Second", "Third"))

    chunks = markdown(text)

    assert all_fit(chunks)
    assert [chunk.section for chunk in chunks] == ["First", "Second", "Third"]


# --- what a user gets ---


def test_a_fact_in_a_huge_line_reaches_the_model():
    line = " ".join([*words(120), "Parking costs 40 rupees.", *words(120)])
    chunks = markdown(f"# Parking\n{line}")
    by_id = {chunk.chunk_id: chunk for chunk in chunks}

    found = [by_id[key] for key, _score in BM25Index(chunks).search("rupees", frozenset({"people"}), 10)]
    sent, left_out = fit_passages("What does parking cost?", found)

    assert left_out == ()
    assert any("Parking costs 40 rupees." in chunk.text for chunk in sent)


# --- pictures stored as text ---

# Common in exported Markdown. The address is the picture itself, written as letters.
ADDRESS = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAUA+/9k_-Zz=="


@pytest.mark.parametrize(("before", "after"), [
    (f"![Map of the site]({ADDRESS})", "![Map of the site]()"),
    (f'![Map]({ADDRESS} "Where to park")', '![Map]( "Where to park")'),
    (f"![Map](<{ADDRESS}>)", "![Map](<>)"),
    (f"![Map]( {ADDRESS} )", "![Map](  )"),
    (f"[![Map]({ADDRESS})](https://example.org/map)", "[![Map]()](https://example.org/map)"),
    (f"![One]({ADDRESS}) and ![two]({ADDRESS})", "![One]() and ![two]()"),
    (f"![Map][m]\n\n[m]: {ADDRESS}", "![Map][m]\n\n[m]: "),
    (f'![Map][m]\n\n[m]: <{ADDRESS}> "Where to park"', '![Map][m]\n\n[m]: <> "Where to park"'),
    (f'<img alt="Map" src="{ADDRESS}" width="9">', '<img alt="Map" src="" width="9">'),
    (f"<IMG SRC = '{ADDRESS}' alt='a > b'>", "<IMG SRC = '' alt='a > b'>"),
    (f"<img src={ADDRESS} alt=Map>", "<img src= alt=Map>"),
    ('<img src="data:image/png;base64,iVBOR\n  w0KGgo\n  AAAA" alt="Map">', '<img src="" alt="Map">'),
    ("![Map](DATA:image/svg+xml;charset=utf-8;BASE64,PHN2Zz4)", "![Map]()"),
    # Its end is missing. What follows is ordinary text again.
    (f"![Map]({ADDRESS}\n\nAsk the guard", "![Map](\n\nAsk the guard"),
    (f'<img src="{ADDRESS}\n\nAsk the guard. "Closed"', '<img src="\n\nAsk the guard. "Closed"'),
    # A word on the next line looks like more of the picture, but no quote closes it.
    (f'<img src="{ADDRESS}\nParking is free.', '<img src="\nParking is free.'),
], ids=itertools.count(1))
def test_only_the_address_of_a_picture_stored_as_text_is_dropped(before, after):
    [chunk] = markdown(f"How to park.\n\n{before}\n\nThe gate is open.")

    assert chunk.text == f"How to park.\n\n{after}\n\nThe gate is open."


@pytest.mark.parametrize("text", [
    "[Leave form](https://example.org/data/image;base64,form)",
    "![Map](images/data:map.png)",
    "![Map](https://example.org/a.png?data:image/png;base64,iVBOR)",
    "The address starts with data: and then the type.",
    "Write data:image/png;base64, before the letters.",
    f"A picture in text looks like {ADDRESS} when it is small.",
    "Our data:base64, as agreed (data: see page 4).",
    "iVBORw0KGgoAAAANSUhEUgAAAAUA",
    "SGVsbG8gd29ybGQhSGVsbG8gd29ybGQh==",
    "[note]: data is kept for a year",
    '<img src="map.png" alt="data:image/png;base64">',
    "![Map](data:image/svg+xml,%3Csvg%3E)",
], ids=itertools.count(1))
def test_everything_else_that_looks_like_it_stays(text):
    [chunk] = markdown(f"First.\n\n{text}\n\nLast.")

    assert chunk.text == f"First.\n\n{text}\n\nLast."


def test_a_heading_is_read_after_the_picture_in_it_was_dropped():
    [chunk] = markdown(f"# ![logo](data:image/png;base64,{'A' * 50_000}) Parking\nAsk at the gate.")

    assert (chunk.title, chunk.section) == ("!logo Parking", "!logo Parking")


def cpu_seconds(work):
    """Time used by this program alone, so other programs on the computer do not count."""
    start = time.process_time()
    result = work()
    return time.process_time() - start, result


HUGE = "A" * 3_000_000


@pytest.mark.parametrize(("picture", "left"), [
    (f"![map](data:image/png;base64,{HUGE})", "![map]()"),
    (f"![map](data:image/png;base64,{HUGE}", "![map]("),
    (f'<img alt="map" src="data:image/png;base64,{HUGE}">', '<img alt="map" src="">'),
    (f'<img alt="map" src="data:image/png;base64,{HUGE}', '<img alt="map" src="'),
    ('<img src="data:image/png;base64,' + "A" * 75 + ("\n" + "A" * 75) * 40_000, None),
], ids=["Markdown", "Markdown without end", "HTML", "HTML without end", "HTML, many lines without end"])
def test_a_picture_of_three_megabytes_is_dropped_quickly(picture, left):
    seconds, chunks = cpu_seconds(lambda: markdown(f"How to park.\n\n{picture}\n\nAsk at the gate."))

    assert seconds < 20
    assert all_fit(chunks)
    assert "How to park." in chunks[0].text and "Ask at the gate." in chunks[-1].text
    if left is not None:
        assert texts(chunks) == [f"How to park.\n\n{left}\n\nAsk at the gate."]


# --- no text can make it slow ---

COUNT = 80_000


@BOTH
@pytest.mark.parametrize("text", [
    "." * COUNT,
    "?!" * (COUNT // 2),
    "." * (COUNT // 2) + "\"'" * (COUNT // 4),
    "." * (COUNT // 2) + ")]" * (COUNT // 4),
    '."' * (COUNT // 2),
    "." * COUNT + " ",
    "." * COUNT + "x",
    "请" + "." * COUNT,
    "۔." * (COUNT // 2),
], ids=["dots", "mixed marks", "dots, then quotes", "dots, then brackets", "dots and quotes",
        "a space at the end", "a letter at the end", "after a Chinese letter", "Urdu and English"])
def test_a_long_row_of_sentence_marks_is_not_slow(cut, text):
    # Trying again at every mark takes 9 seconds or more here. Once takes less than half a second.
    seconds, chunks = cpu_seconds(lambda: cut(text))

    assert seconds < 2
    assert all_fit(chunks)
    assert letters("".join(texts(chunks))) == letters(text)


# --- one limit for both sides ---


@pytest.mark.parametrize("text", [
    "plain", "چھٹی", "\U0001d54f\U0001f468", '"\\\n\t<>\x07\x7f\x85\u2028', "\ud800", "\u200b\u202e\U000e0041x", "",
], ids=ascii)
def test_the_size_of_a_text_is_what_it_adds_to_the_line(text):
    from src.core import passage

    empty, full = (len(passage.passage_line("a.md#000", "Leave", t).encode()) for t in ("", text))

    assert passage.cost(text) == full - empty


@BOTH
def test_the_limit_is_kept_in_one_place(cut, monkeypatch):
    from src.core import passage

    assert prompts.MAX_PASSAGE_BYTES == passage.MAX_PASSAGE_BYTES
    monkeypatch.setattr(passage, "MAX_PASSAGE_BYTES", 2_000)
    text = " ".join(words(100))

    chunks = cut(text)

    # Both sides follow the one value: chunks are cut to it, and a larger one is not sent.
    assert all_fit(chunks, 2_000) and len(chunks) >= 5
    whole = Chunk(f"{PATH}#000", PATH, "people", text)
    assert fit_passages("?", [whole]) == ([], (whole.chunk_id,))


def test_loading_documents_does_not_need_the_code_that_asks_the_model():
    for file in [*(ROOT / "src/ingestion").glob("*.py"), *(ROOT / "src/core").glob("*.py")]:
        for node in ast.walk(ast.parse(file.read_text(encoding="utf-8"))):
            names = [node.module or ""] if isinstance(node, ast.ImportFrom) else (
                [name.name for name in node.names] if isinstance(node, ast.Import) else [])
            assert not any(name.startswith("src.generation") for name in names), file.name


# --- pages that are already stored ---


def test_a_huge_passage_stored_by_the_old_rules_is_cut_at_the_next_ingest(tmp_path):
    source, text = "finance/data.md", "x" * 40_000
    page = tmp_path / "data/finance" / source
    page.parent.mkdir(parents=True)
    page.write_bytes(text.encode())
    checksum = hashlib.sha256(text.encode()).hexdigest()
    manifest = tmp_path / "manifest.csv"
    manifest.write_text(f"source_path,department,sha256\n{source},finance,{checksum}\n", encoding="utf-8")
    store = ChunkStore(":memory:")
    try:
        # What version 5 of the chunking rules stored for this page.
        old = Chunk(f"{source}#000", source, "finance", text, "data")
        store.replace_document(source, [old], checksum=f"5:{checksum}")

        ingest(manifest, tmp_path / "data", store)

        assert all_fit(store.get_chunks(frozenset({"finance"})))
    finally:
        store.close()


# Every field of every chunk of the 190 demo pages, made by the code before this change.
DEMO_CHUNKS = 3_481
DEMO_DIGEST = "3709c9332620800c6b04e73d7e5763c83c8844e3203d6453aabaf388b5949134"


def test_the_chunks_of_the_demo_pages_stay_exactly_the_same():
    if not (ROOT / "data").is_dir():
        pytest.skip("Local data/ dataset is absent")
    store = ChunkStore(":memory:")
    try:
        ingest(ROOT / "docs/data-manifest.csv", ROOT / "data", store)
        chunks = sorted(store.get_chunks(KNOWN_DEPARTMENTS), key=lambda chunk: chunk.chunk_id)
    finally:
        store.close()
    fields = [[c.chunk_id, c.document_id, c.department, c.text, c.title, c.page, c.section] for c in chunks]

    assert len(chunks) == DEMO_CHUNKS
    assert hashlib.sha256(json.dumps(fields).encode()).hexdigest() == DEMO_DIGEST
