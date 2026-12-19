"""Desired behavior for known gaps. Strict xfail flags a fix for review."""

import csv
import hashlib
import io

import pytest

from src import cli
from src.core.chunk_store import ChunkStore
from src.ingestion.chunking import Chunk, chunk_document, split_long_section
from src.ingestion.ingest import ingest


def _write_manifest(path, rows):
    # Use real CSV quoting so unusual paths reach the ingestion code intact.
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["source_path", "department", "sha256"])
        writer.writerows(rows)


def _write_page(data_root, department, source, text):
    page = data_root / department / source
    page.parent.mkdir(parents=True, exist_ok=True)
    page.write_text(text, encoding="utf-8")
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@pytest.mark.xfail(strict=True, reason="Short chunks are not merged into the following chunk")
def test_short_first_section_joins_the_next_section():
    text = "# Intro\nBrief\n## Policy\n" + "word " * 20

    chunks = chunk_document("a.md", "general", text)

    assert len(chunks) == 1
    assert "# Intro" in chunks[0].text
    assert "## Policy" in chunks[0].text


@pytest.mark.xfail(strict=True, reason="A short final chunk is not merged into its predecessor")
def test_short_final_section_joins_the_previous_section():
    text = "# Policy\n" + "word " * 20 + "\n## End\nBrief"

    chunks = chunk_document("a.md", "general", text)

    assert len(chunks) == 1
    assert "## End" in chunks[0].text


@pytest.mark.xfail(strict=True, reason="Oversized paragraphs are not split at line boundaries")
def test_oversized_multiline_paragraph_splits_between_lines():
    assert split_long_section("one two\nthree four", max_words=2) == [
        "one two",
        "three four",
    ]


@pytest.mark.xfail(strict=True, reason="Paragraph packing can split a fenced code block")
def test_code_fence_stays_whole_when_it_contains_blank_lines():
    text = "```python\none two\n\nthree four\n```"

    pieces = split_long_section(text, max_words=2)

    # A fence may exceed the soft limit, but it must remain paired in one piece.
    assert all(piece.count("```") % 2 == 0 for piece in pieces)
    assert "\n\n".join(pieces) == text


@pytest.mark.xfail(strict=True, reason="Ingestion leaves chunks for documents removed from the manifest")
def test_removed_manifest_document_is_no_longer_searchable(tmp_path):
    data_root = tmp_path / "data"
    source = "finance/expenses.md"
    checksum = _write_page(data_root, "finance", source, "Expense policy")
    manifest = tmp_path / "manifest.csv"
    _write_manifest(manifest, [(source, "finance", checksum)])
    store = ChunkStore(":memory:")
    try:
        ingest(manifest, data_root, store)
        _write_manifest(manifest, [])

        ingest(manifest, data_root, store)

        assert store.get_chunks(frozenset({"finance"})) == []
    finally:
        store.close()


@pytest.mark.xfail(strict=True, reason="An emptied page leaves its old chunks searchable")
def test_page_changed_to_metadata_only_removes_old_chunks(tmp_path):
    data_root = tmp_path / "data"
    source = "finance/expenses.md"
    checksum = _write_page(data_root, "finance", source, "Expense policy")
    manifest = tmp_path / "manifest.csv"
    _write_manifest(manifest, [(source, "finance", checksum)])
    store = ChunkStore(":memory:")
    try:
        ingest(manifest, data_root, store)
        checksum = _write_page(data_root, "finance", source, "---\ntitle: Expenses\n---\n")
        _write_manifest(manifest, [(source, "finance", checksum)])

        ingest(manifest, data_root, store)

        assert store.get_chunks(frozenset({"finance"})) == []
    finally:
        store.close()


@pytest.mark.xfail(strict=True, reason="Duplicate manifest paths are accepted during ingestion")
def test_duplicate_manifest_paths_are_rejected_before_storage(tmp_path):
    data_root = tmp_path / "data"
    source = "finance/expenses.md"
    checksum = _write_page(data_root, "finance", source, "Expense policy")
    manifest = tmp_path / "manifest.csv"
    row = (source, "finance", checksum)
    _write_manifest(manifest, [row, row])
    store = ChunkStore(":memory:")
    try:
        with pytest.raises(ValueError):
            ingest(manifest, data_root, store)

        assert store.count() == 0
    finally:
        store.close()


@pytest.mark.xfail(strict=True, reason="The CLI assumes stdout supports reconfigure")
def test_search_output_can_be_redirected_to_a_text_buffer(tmp_path, monkeypatch):
    db_path = str(tmp_path / "chunks.db")
    store = ChunkStore(db_path)
    try:
        store.replace_document("a", [Chunk("a#000", "a", "general", "policy")])
    finally:
        store.close()

    output = io.StringIO()
    monkeypatch.setattr("sys.stdout", output)

    assert cli.main(["ask", "--role", "new_hire", "--db", db_path, "policy"]) == 0
    assert "a#000" in output.getvalue()


@pytest.mark.xfail(strict=True, reason="Ingestion ignores the pinned manifest checksum")
def test_changed_page_is_rejected_when_its_manifest_hash_does_not_match(tmp_path):
    data_root = tmp_path / "data"
    source = "finance/expenses.md"
    _write_page(data_root, "finance", source, "Changed content")
    manifest = tmp_path / "manifest.csv"
    # A pinned manifest must identify the bytes being ingested.
    _write_manifest(manifest, [(source, "finance", "0" * 64)])
    store = ChunkStore(":memory:")
    try:
        with pytest.raises(ValueError):
            ingest(manifest, data_root, store)
        assert store.count() == 0
    finally:
        store.close()


@pytest.mark.xfail(strict=True, reason="Unchanged documents are chunked again on every ingestion")
def test_unchanged_page_is_not_chunked_again(tmp_path, monkeypatch):
    data_root = tmp_path / "data"
    source = "finance/expenses.md"
    checksum = _write_page(data_root, "finance", source, "Expense policy")
    manifest = tmp_path / "manifest.csv"
    _write_manifest(manifest, [(source, "finance", checksum)])
    store = ChunkStore(":memory:")
    try:
        ingest(manifest, data_root, store)
        original = store.get_chunks(frozenset({"finance"}))

        def unexpected_chunking(*_args, **_kwargs):
            # An unchanged page should reuse the stored chunks.
            raise AssertionError("Unchanged page was chunked again")

        monkeypatch.setattr("src.ingestion.ingest.chunk_document", unexpected_chunking)
        ingest(manifest, data_root, store)
        assert store.get_chunks(frozenset({"finance"})) == original
    finally:
        store.close()


@pytest.mark.xfail(strict=True, reason="The ingest command exposes a traceback when data is missing")
def test_missing_data_folder_produces_a_cli_error(tmp_path, monkeypatch, capsys):
    manifest = tmp_path / "manifest.csv"
    source = "finance/expenses.md"
    _write_manifest(manifest, [(source, "finance", "0" * 64)])
    monkeypatch.setattr(cli, "MANIFEST_PATH", manifest)
    monkeypatch.setattr(cli, "DATA_ROOT", tmp_path / "missing")

    # The command should return an error code that a shell can use.
    code = cli.main(["ingest", "--db", str(tmp_path / "chunks.db")])

    assert code != 0
    assert capsys.readouterr().err
