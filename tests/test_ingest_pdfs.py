"""PDFs in the manifest and in the store (docs/07-pdf-design.md, sections 4 and 5)."""

import csv
import hashlib
import re
import tracemalloc

import pytest

from src import cli
from src.core.chunk_store import ChunkStore
from src.core.config import KNOWN_DEPARTMENTS
from src.ingestion import ingest as ingest_module
from src.ingestion import pdf_reader
from src.ingestion.ingest import ingest
from src.ingestion.manifest import build_manifest
from tests.pdfs import locked_pdf, raw_pdf, text_pdf

LONG = "word " * 150
SCAN = text_pdf("", "")
LOCKED = locked_pdf(LONG, "secret")
BROKEN = b"%PDF-1.7 and nothing more"
LETTERS = text_pdf("a b c d e f " * 30)

UNUSABLE = pytest.mark.parametrize(
    ("data", "reason"),
    [
        (SCAN, "PDF without text, probably scanned"),
        (LOCKED, "PDF needs a password"),
        (BROKEN, "PDF is damaged"),
        (LETTERS, "PDF text is damaged"),
    ],
    ids=["scan", "password", "broken file", "damaged text"],
)


@pytest.fixture
def started(monkeypatch):
    """Counts the reader processes, which still run."""
    calls = []
    run = pdf_reader.subprocess.run

    def counted(*arguments, **options):
        calls.append(arguments)
        return run(*arguments, **options)

    monkeypatch.setattr(pdf_reader.subprocess, "run", counted)
    return calls


@pytest.fixture
def reader_cannot_start(monkeypatch, tmp_path):
    worker = tmp_path / "worker.py"
    worker.write_text("print('{\"error\": \"setup\"}')", encoding="utf-8")
    monkeypatch.setattr(pdf_reader, "WORKER", worker)


# --- Building the manifest --------------------------------------------------------


def put(root, files):
    for path, data in files.items():
        file = root / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(data if isinstance(data, bytes) else data.encode())


def build(tmp_path, files, take):
    """Build a manifest that takes `take` finance pages."""
    put(tmp_path / "pages", files)
    quotas = dict.fromkeys(KNOWN_DEPARTMENTS, 0) | {"finance": take}
    chosen = build_manifest(tmp_path / "pages", tmp_path / "manifest.csv", targets=quotas)
    return [page.source_path for page in chosen]


def listed(report, reason):
    """The lines printed under one reason."""
    found = re.search(rf"^  {re.escape(reason)}\n((?: {{6}}.*\n?)*)", report, re.M)
    assert found, f"{reason!r} is not in the report:\n{report}"
    return [line.strip() for line in found[1].splitlines()]


def test_a_pdf_with_text_is_taken_like_a_markdown_page(tmp_path, capsys):
    files = {"finance/a.md": LONG, "finance/b.pdf": text_pdf(LONG), "finance/c.PDF": text_pdf(LONG)}

    assert build(tmp_path, files, take=3) == list(files)
    assert "3 of 3 pages selected, 0 skipped" in capsys.readouterr().err


@UNUSABLE
def test_a_pdf_that_cannot_be_used_is_skipped_with_its_reason(tmp_path, capsys, data, reason):
    assert build(tmp_path, {"finance/a.md": LONG, "finance/b.pdf": data}, take=1) == ["finance/a.md"]

    assert listed(capsys.readouterr().err, f"1 skipped: {reason}") == ["'finance/b.pdf'"]


def test_other_files_are_still_skipped_and_the_reason_names_both_kinds(tmp_path, capsys):
    build(tmp_path, {"finance/a.md": LONG, "finance/b.docx": LONG}, take=1)

    report = capsys.readouterr().err
    assert listed(report, "1 skipped: Not a Markdown or PDF file (.docx)") == ["'finance/b.docx'"]


def test_pages_without_text_are_reported_for_a_pdf_that_is_taken(tmp_path, capsys):
    # The file is useful, but nobody can ask about its scanned pages.
    files = {
        "finance/full.pdf": text_pdf(LONG),
        "finance/mixed.pdf": text_pdf(LONG, "", " "),
    }

    assert build(tmp_path, files, take=2) == list(files)
    report = capsys.readouterr().err
    assert "2 of 2 pages selected, 0 skipped" in report
    assert listed(report, "1 PDF selected, but some of its pages have no text") == [
        "'finance/mixed.pdf': 2 of 3 pages"
    ]


def test_pages_without_text_are_not_reported_for_a_pdf_that_is_left_out(tmp_path, capsys):
    build(tmp_path, {"finance/a.md": LONG, "finance/b.pdf": text_pdf(LONG, "")}, take=1)

    assert "have no text" not in capsys.readouterr().err


@pytest.mark.parametrize(("words", "taken"), [(50, True), (49, False)])
def test_the_word_limit_counts_the_whole_file(tmp_path, capsys, words, taken):
    files = {"finance/a.md": LONG, "finance/b.pdf": text_pdf(*["word " * words] * 3)}

    assert ("finance/b.pdf" in build(tmp_path, files, take=1 + taken)) is taken
    if not taken:
        assert listed(capsys.readouterr().err, "1 skipped: Fewer than 150 words") == ["'finance/b.pdf'"]


def test_markdown_signs_hide_no_words_of_a_pdf(tmp_path):
    # In a Markdown page these lines would be front matter and would not count.
    assert build(tmp_path, {"finance/b.pdf": text_pdf("---", LONG, "---")}, take=1) == ["finance/b.pdf"]


@pytest.mark.parametrize("name", ["a.md", "a.pdf"])
def test_words_are_counted_in_languages_without_spaces(tmp_path, name):
    # 300 Chinese letters are about 150 words, but only one piece between spaces.
    page = "\u5047\u671f" * 150
    data = page if name.endswith(".md") else text_pdf("a" * 150, letters={97: "\u5047\u671f"})

    assert build(tmp_path, {f"finance/{name}": data}, take=1) == [f"finance/{name}"]


@pytest.mark.parametrize("path", ["nowhere/a.pdf", "finance/readmes/a.pdf"])
def test_a_pdf_in_a_refused_folder_is_never_opened(tmp_path, capsys, started, path):
    build(tmp_path, {"finance/a.md": LONG, path: text_pdf(LONG)}, take=1)

    # Its folder is the reason, not its kind.
    assert "Markdown" not in capsys.readouterr().err
    assert started == []


def test_a_reader_that_cannot_start_stops_the_build(tmp_path, reader_cannot_start):
    # Skipping would drop every PDF from the manifest, and ingest would then delete them.
    (tmp_path / "manifest.csv").write_text("old", encoding="utf-8")

    with pytest.raises(ValueError, match="the PDF reader cannot start on this computer"):
        build(tmp_path, {"finance/a.md": LONG, "finance/b.pdf": text_pdf(LONG)}, take=1)

    assert (tmp_path / "manifest.csv").read_text(encoding="utf-8") == "old"


def test_a_huge_pdf_is_skipped_without_loading_it(tmp_path, capsys):
    put(tmp_path / "pages", {"finance/b.pdf": b""})
    with (tmp_path / "pages/finance/b.pdf").open("wb") as file:
        file.truncate(150_000_000)

    tracemalloc.start()
    try:
        build(tmp_path, {"finance/a.md": LONG}, take=1)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()

    assert listed(capsys.readouterr().err, "1 skipped: PDF is too large") == ["'finance/b.pdf'"]
    assert peak < 100_000_000


# --- Ingesting --------------------------------------------------------------------


@pytest.fixture
def store():
    store = ChunkStore(":memory:")
    yield store
    store.close()


def corpus(tmp_path, files):
    """Write the pages and a manifest with the checksum of their exact bytes."""
    put(tmp_path / "data" / "finance", files)
    manifest = tmp_path / "manifest.csv"
    with manifest.open("w", encoding="utf-8", newline="") as handle:
        rows = csv.writer(handle)
        rows.writerow(["source_path", "department", "sha256"])
        for path, data in files.items():
            data = data if isinstance(data, bytes) else data.encode()
            rows.writerow([path, "finance", hashlib.sha256(data).hexdigest()])
    return manifest, tmp_path / "data"


def stored(store):
    chunks = store.get_chunks(frozenset({"finance"}))
    return {chunk.chunk_id: (chunk.page, chunk.title, chunk.text) for chunk in chunks}


@pytest.mark.parametrize("name", ["finance/Travel rules.pdf", "finance/Travel rules.PDF"])
def test_the_pages_of_a_pdf_are_stored(tmp_path, store, name):
    files = {name: text_pdf("Book early", "", "Keep receipts"), "finance/a.md": "Expense policy"}

    assert ingest(*corpus(tmp_path, files), store).chunks == 3
    assert stored(store) == {
        f"{name}#000": (1, "Travel rules", "Book early"),
        f"{name}#001": (3, "Travel rules", "Keep receipts"),
        "finance/a.md#000": (None, "a", "Expense policy"),
    }


def test_a_built_manifest_is_accepted_whatever_bytes_the_pdf_holds(tmp_path, store):
    # Pairs of bytes that look like Windows line endings are ordinary data in a PDF.
    data = raw_pdf(b"BT /F1 12 Tf\r\n72 700 Td\r\n(%s) Tj ET" % LONG.encode())
    build(tmp_path, {"finance/b.pdf": data}, take=1)
    put(tmp_path / "data" / "finance", {"finance/b.pdf": data})

    assert ingest(tmp_path / "manifest.csv", tmp_path / "data", store).chunks == 1


def test_a_pdf_with_changed_line_endings_is_another_file(tmp_path, store, started):
    manifest, data = corpus(tmp_path, {"finance/b.pdf": text_pdf("Book early") + b"%\n"})
    put(data / "finance", {"finance/b.pdf": text_pdf("Book early") + b"%\r\n"})

    with pytest.raises(ValueError, match="checksum mismatch for 'finance/b.pdf'"):
        ingest(manifest, data, store)

    # A file that is not the approved one is never given to the reader.
    assert started == []


@UNUSABLE
def test_a_listed_pdf_that_cannot_be_used_stops_ingestion(tmp_path, store, data, reason):
    ingest(*corpus(tmp_path, {"finance/b.pdf": text_pdf("Book early")}), store)
    before = stored(store)

    with pytest.raises(ValueError) as caught:
        ingest(*corpus(tmp_path, {"finance/b.pdf": data}), store)

    assert "'finance/b.pdf'" in str(caught.value) and reason in str(caught.value)
    assert before and stored(store) == before


def test_the_command_names_the_pdf_and_the_reason(tmp_path, monkeypatch, capsys):
    manifest, _ = corpus(tmp_path, {"finance/b.pdf": SCAN})
    (tmp_path / "docs").mkdir()
    manifest.rename(tmp_path / cli.MANIFEST_PATH)
    monkeypatch.chdir(tmp_path)

    assert cli.main(["ingest"]) == 1

    error = capsys.readouterr().err
    assert error.startswith("error: ") and error.count("\n") == 1
    assert "'finance/b.pdf'" in error and "PDF without text, probably scanned" in error


# --- Reading again only when needed -----------------------------------------------


def test_an_unchanged_pdf_is_not_read_again(tmp_path, store, started):
    pages = corpus(tmp_path, {"finance/b.pdf": text_pdf("Book early")})

    assert ingest(*pages, store).chunks == 1
    assert ingest(*pages, store).chunks == 0
    assert len(started) == 1


@pytest.mark.parametrize(
    ("version", "chunks"),
    [("PDF_VERSION", 1), ("CHUNKING_VERSION", 2)],
    ids=["new PDF rules", "new chunking rules"],
)
def test_new_rules_reach_exactly_the_files_they_concern(tmp_path, store, monkeypatch, version, chunks):
    # PDFs are cut by rules of their own and by those shared with Markdown.
    pages = corpus(tmp_path, {"finance/a.md": "Expense policy", "finance/b.pdf": text_pdf("Book early")})
    ingest(*pages, store)
    monkeypatch.setattr(ingest_module, version, "next", raising=False)

    assert ingest(*pages, store).chunks == chunks
    assert ingest(*pages, store).chunks == 0


# Lines, gaps between words, a cut word and two columns, which pypdf has to put in order.
LAYOUT = raw_pdf(
    b"BT /F1 12 Tf 14 TL 72 700 Td (First line) Tj T* (treat-) Tj T* (ment) Tj ET",
    b"BT /F1 12 Tf 72 700 Td [(Wide) -900 (gap, ti) 20 (ght)] TJ ET",
    b"BT /F1 12 Tf 72 700 Td (Left) Tj 250 0 Td (Right) Tj -250 -30 Td (Below) Tj ET",
)
# The digest of the text below, for the version that read it.
SAVED = {"1": "fe920c9e8ae296b15ea1194e62aec6eaf0fff528008227e8df14e387fd781931"}


def test_changed_text_needs_a_new_pdf_version():
    # A pypdf update can change the text. Without a new version, ingest keeps the old one.
    files = [
        text_pdf("Annual leave", "", "Keep receipts"),
        text_pdf("abc def", letters={97: "\u0686", 98: "\u06be", 99: "\u0679"}),
        locked_pdf("Opens without a password", ""),
        LAYOUT,
    ]
    digest = hashlib.sha256(repr([pdf_reader.read_pdf(file) for file in files]).encode()).hexdigest()

    assert SAVED.get(getattr(pdf_reader, "PDF_VERSION", None)) == digest, (
        "The text changed. Give PDF_VERSION in src/ingestion/pdf_reader.py a value it never "
        f"had, and save this digest for it in SAVED: {digest}"
    )
