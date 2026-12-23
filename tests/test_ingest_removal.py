"""FR-14: a page that leaves the manifest, or moves department, leaves the store too."""

import hashlib

import pytest

from src import cli
from src.core.chunk_store import ChunkStore
from src.core.config import KNOWN_DEPARTMENTS, allowed_departments
from src.ingestion.chunking import Chunk
from src.ingestion.ingest import ingest


FIVE_PAGES = [(f"company/page{number}.md", "general") for number in range(5)]


@pytest.fixture
def store():
    opened = ChunkStore(":memory:")
    yield opened
    opened.close()


def write_corpus(root, pages):
    """Write each page to disk and list exactly these pages in the manifest."""
    lines = ["source_path,department,sha256"]
    for source, department in pages:
        text = f"Policy text of {source}"
        page = root / "data" / department / source
        page.parent.mkdir(parents=True, exist_ok=True)
        page.write_text(text, encoding="utf-8")
        lines.append(f"{source},{department},{hashlib.sha256(text.encode()).hexdigest()}")
    manifest = root / "manifest.csv"
    manifest.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return manifest, root / "data"


def stored_pages(store):
    return {chunk.document_id for chunk in store.get_chunks(KNOWN_DEPARTMENTS)}


def test_a_page_moved_to_a_restricted_department_is_hidden_from_other_roles(store, tmp_path):
    ingest(*write_corpus(tmp_path, FIVE_PAGES), store)

    # Restricting a page means moving it, because the department comes from the path.
    ingest(*write_corpus(tmp_path, FIVE_PAGES[1:] + [("finance/page0.md", "finance")]), store)

    new_hire = {c.document_id for c in store.get_chunks(allowed_departments("new_hire"))}
    assert new_hire == {source for source, _ in FIVE_PAGES[1:]}
    finance = store.get_chunks(frozenset({"finance"}))
    assert [chunk.document_id for chunk in finance] == ["finance/page0.md"]


def test_a_removed_page_comes_back_when_it_is_listed_again(store, tmp_path):
    # Its fingerprint must go with its chunks, or it would be skipped as unchanged.
    ingest(*write_corpus(tmp_path, FIVE_PAGES), store)
    ingest(*write_corpus(tmp_path, FIVE_PAGES[1:]), store)
    assert "company/page0.md" not in stored_pages(store)

    ingest(*write_corpus(tmp_path, FIVE_PAGES), store)

    assert "company/page0.md" in stored_pages(store)


def test_a_page_stored_without_a_fingerprint_is_removed_too(store, tmp_path):
    # Databases from before checksums hold chunks with no row in the documents table.
    ingest(*write_corpus(tmp_path, FIVE_PAGES), store)
    store.replace_document("old.md", [Chunk("old.md#000", "old.md", "general", "old text")])

    ingest(*write_corpus(tmp_path, FIVE_PAGES), store)

    assert "old.md" not in stored_pages(store)


@pytest.mark.parametrize("limit", [0.2, 1.0])
def test_an_empty_manifest_is_refused_whatever_the_limit(store, tmp_path, limit):
    ingest(*write_corpus(tmp_path, FIVE_PAGES), store)
    before = store.get_chunks(KNOWN_DEPARTMENTS)

    with pytest.raises(ValueError, match="lists no pages"):
        ingest(*write_corpus(tmp_path, []), store, max_removed_share=limit)

    assert store.get_chunks(KNOWN_DEPARTMENTS) == before


def test_removing_more_than_the_limit_is_refused_and_changes_nothing(store, tmp_path):
    ingest(*write_corpus(tmp_path, FIVE_PAGES), store)
    before = store.get_chunks(KNOWN_DEPARTMENTS)

    # Two of five is over the 20% default. The new page must not be stored either.
    with pytest.raises(ValueError, match="2 of 5"):
        ingest(*write_corpus(tmp_path, FIVE_PAGES[2:] + [("company/new.md", "general")]), store)

    assert store.get_chunks(KNOWN_DEPARTMENTS) == before


def test_a_raised_limit_allows_a_deliberate_large_removal(store, tmp_path):
    ingest(*write_corpus(tmp_path, FIVE_PAGES), store)

    ingest(*write_corpus(tmp_path, FIVE_PAGES[2:]), store, max_removed_share=0.4)

    assert stored_pages(store) == {source for source, _ in FIVE_PAGES[2:]}


@pytest.mark.parametrize("limit", [-0.1, 1.1, float("nan")])
def test_a_limit_that_is_not_a_share_is_refused(store, tmp_path, limit):
    # Every comparison with NaN is false, so it would silently switch the limit off.
    with pytest.raises(ValueError, match="between 0 and 1"):
        ingest(*write_corpus(tmp_path, FIVE_PAGES), store, max_removed_share=limit)

    assert store.count() == 0


def test_a_manifest_with_an_invalid_row_removes_nothing(store, tmp_path):
    ingest(*write_corpus(tmp_path, FIVE_PAGES), store)
    manifest, data = write_corpus(tmp_path, FIVE_PAGES[1:])
    with manifest.open("a", encoding="utf-8") as handle:
        handle.write("finance/secret.md,general,unused\n")

    with pytest.raises(ValueError, match="finance/secret.md"):
        ingest(manifest, data, store)

    assert stored_pages(store) == {source for source, _ in FIVE_PAGES}


def test_a_page_is_removed_even_when_another_page_cannot_be_loaded(store, tmp_path):
    # Withdrawing access must not wait for an unrelated broken page to be repaired.
    ingest(*write_corpus(tmp_path, FIVE_PAGES), store)
    manifest, data = write_corpus(tmp_path, FIVE_PAGES[1:])
    (data / "general" / "company" / "page1.md").unlink()

    with pytest.raises(FileNotFoundError):
        ingest(manifest, data, store)

    assert "company/page0.md" not in stored_pages(store)


def test_the_command_refuses_a_large_removal_until_the_limit_is_raised(
    tmp_path, monkeypatch, capsys
):
    manifest, data = write_corpus(tmp_path, FIVE_PAGES)
    monkeypatch.setattr(cli, "MANIFEST_PATH", manifest)
    monkeypatch.setattr(cli, "DATA_ROOT", data)
    command = ["ingest", "--db", str(tmp_path / "chunks.db")]
    assert cli.main(command) == 0
    write_corpus(tmp_path, FIVE_PAGES[2:])
    capsys.readouterr()

    assert cli.main(command) == 1
    refused = capsys.readouterr()
    assert "2 of 5" in refused.err and "--max-removed-share" in refused.err
    assert refused.out == ""

    # Deleting documents is reported, never silent.
    assert cli.main([*command, "--max-removed-share", "0.4"]) == 0
    assert "removed 2 documents" in capsys.readouterr().out
