"""A malformed manifest must be rejected, never read as a manifest with no rows."""

import pytest

from src.core.chunk_store import ChunkStore
from src.ingestion.chunking import Chunk
from src.ingestion.ingest import ingest


@pytest.mark.parametrize(
    "contents",
    ["", "department,sha256\n", "source_path,sha256\n"],
    ids=["empty-file", "missing-source-path", "missing-department"],
)
def test_malformed_manifest_is_rejected_without_changing_the_store(tmp_path, contents):
    manifest = tmp_path / "manifest.csv"
    manifest.write_text(contents, encoding="utf-8")
    original = Chunk(
        chunk_id="company/policy.md#000",
        document_id="company/policy.md",
        department="general",
        text="Existing policy",
    )
    store = ChunkStore(":memory:")
    try:
        store.replace_document(original.document_id, [original])

        # A missing header is different from a valid manifest with zero entries.
        with pytest.raises(ValueError):
            ingest(manifest, tmp_path / "data", store)

        assert store.get_chunks(frozenset({"general"})) == [original]
    finally:
        store.close()
