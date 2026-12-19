"""Record malformed manifests that currently look like successful ingestions."""

import pytest

from src.core.chunk_store import ChunkStore
from src.ingestion.chunking import Chunk
from src.ingestion.ingest import ingest


@pytest.mark.xfail(
    strict=True, reason="An invalid manifest header is accepted as an empty manifest"
)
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
