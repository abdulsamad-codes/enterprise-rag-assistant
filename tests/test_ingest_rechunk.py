"""A change to the chunking rules must reach pages whose text did not change."""

import hashlib

import pytest

from src.core.chunk_store import ChunkStore
from src.ingestion import ingest as ingest_module
from src.ingestion.chunking import Chunk
from src.ingestion.ingest import ingest

PAGES = {
    "finance/expenses.md": "Expense policy",
    "finance/travel.md": "Travel policy",
}


@pytest.fixture
def corpus(tmp_path):
    lines = ["source_path,department,sha256"]
    for source, text in PAGES.items():
        page = tmp_path / "data" / "finance" / source
        page.parent.mkdir(parents=True, exist_ok=True)
        page.write_bytes(text.encode("utf-8"))
        lines.append(f"{source},finance,{hashlib.sha256(text.encode('utf-8')).hexdigest()}")
    manifest = tmp_path / "manifest.csv"
    manifest.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return manifest, tmp_path / "data"


@pytest.fixture
def store():
    store = ChunkStore(":memory:")
    yield store
    store.close()


def _texts(store):
    return {chunk.document_id: chunk.text for chunk in store.get_chunks(frozenset({"finance"}))}


def _change_rules(monkeypatch, version, marker):
    # Stands in for a new release: different chunks, and the new version number that a
    # change of rules requires.
    monkeypatch.setattr(ingest_module, "CHUNKING_VERSION", version, raising=False)
    monkeypatch.setattr(
        ingest_module,
        "chunk_document",
        lambda source, department, text: [
            Chunk(f"{source}#000", source, department, f"{marker} {text}")
        ],
    )


def test_a_database_from_before_versions_is_rechunked(corpus, store):
    # Databases in use today hold the plain page checksum, with no trace of the rules.
    for source, text in PAGES.items():
        old = Chunk(f"{source}#000", source, "finance", "chunk made by the old rules")
        store.replace_document(
            source, [old], checksum=hashlib.sha256(text.encode("utf-8")).hexdigest()
        )

    assert ingest(*corpus, store).chunks == 2
    assert _texts(store) == PAGES


def test_new_rules_rechunk_every_unchanged_page_exactly_once(corpus, store, monkeypatch):
    ingest(*corpus, store)
    _change_rules(monkeypatch, "next", "new")

    assert ingest(*corpus, store).chunks == 2
    assert _texts(store) == {source: f"new {text}" for source, text in PAGES.items()}
    # The new version must be remembered, or every later run would do all the work again.
    assert ingest(*corpus, store).chunks == 0


def test_going_back_to_the_earlier_rules_rechunks_too(corpus, store, monkeypatch):
    ingest(*corpus, store)
    with monkeypatch.context() as newer:
        _change_rules(newer, "next", "new")
        ingest(*corpus, store)

    # After a rollback, chunks from the withdrawn rules must not stay.
    assert ingest(*corpus, store).chunks == 2
    assert _texts(store) == PAGES


def test_a_rechunk_that_fails_keeps_the_old_chunks_until_it_succeeds(corpus, store, monkeypatch):
    ingest(*corpus, store)
    _change_rules(monkeypatch, "next", "new")
    page = corpus[1] / "finance" / "finance/travel.md"
    content = page.read_bytes()
    page.unlink()
    with pytest.raises(FileNotFoundError):
        ingest(*corpus, store)
    # Not a mix of chunks made by two sets of rules (FR-24).
    assert _texts(store) == PAGES

    page.write_bytes(content)

    assert ingest(*corpus, store).chunks == 2
    assert _texts(store) == {source: f"new {text}" for source, text in PAGES.items()}
