"""Strict specifications for document classification in storage."""

import pytest

from src.core.chunk_store import ChunkStore
from src.core.config import KNOWN_DEPARTMENTS
from src.ingestion.chunking import Chunk


@pytest.mark.xfail(strict=True, reason="A document can be stored with conflicting department labels")
def test_document_cannot_mix_department_labels():
    store = ChunkStore(":memory:")
    original = Chunk("a#000", "a", "finance", "Original")
    replacement = [
        Chunk("a#000", "a", "finance", "Restricted"),
        Chunk("a#001", "a", "general", "Misclassified"),
    ]
    try:
        store.replace_document("a", [original])

        with pytest.raises(ValueError):
            store.replace_document("a", replacement)

        assert store.get_chunks(KNOWN_DEPARTMENTS) == [original]
    finally:
        store.close()
