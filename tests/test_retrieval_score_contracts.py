"""Check search scores against corpus statistics across departments."""

import math

import pytest

from src.ingestion.chunking import Chunk
from src.retrieval.bm25 import BM25Index


def test_visible_score_includes_hidden_chunks_in_document_frequency():
    index = BM25Index([
        Chunk("visible", "a", "general", "leave"),
        Chunk("hidden", "b", "people", "leave"),
        Chunk("other", "c", "finance", "expenses"),
    ])

    results = index.search("leave", frozenset({"general"}))

    # All chunks have one token, so length and frequency weights cancel out.
    # Two of the three chunks contain "leave", including the hidden one.
    expected = math.log(1 + (3 - 2 + 0.5) / (2 + 0.5))
    assert len(results) == 1
    assert results[0][0] == "visible"
    assert results[0][1] == pytest.approx(expected)
