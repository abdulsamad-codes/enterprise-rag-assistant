"""Contracts for keyword scoring and retrieval."""

import pytest

from src.ingestion.chunking import Chunk
from src.retrieval.bm25 import BM25Index
from src.retrieval.tokenizer import tokenize


@pytest.mark.parametrize(
    "text, tokens",
    [
        ("a1B2", ["a1b2"]),
        ("12/34", ["12", "34"]),
        ("first\nsecond\tthird", ["first", "second", "third"]),
        ("---42---", ["42"]),
    ],
)
def test_token_boundaries_preserve_alphanumeric_runs(text, tokens):
    assert tokenize(text) == tokens


def test_zero_k1_removes_term_frequency_weighting():
    index = BM25Index(
        [
            Chunk("a", "a", "general", "leave"),
            Chunk("b", "b", "general", "leave leave leave"),
        ],
        k1=0,
    )

    # With k1 at zero, both matching chunks receive the same IDF weight.
    assert index.score("leave", "a") == pytest.approx(index.score("leave", "b"))


def test_absent_query_terms_do_not_change_the_score():
    index = BM25Index([Chunk("a", "a", "general", "leave policy")])

    assert index.score("leave absent", "a") == pytest.approx(index.score("leave", "a"))


def test_query_term_order_does_not_change_the_score():
    index = BM25Index([Chunk("a", "a", "general", "leave policy")])

    assert index.score("policy leave", "a") == pytest.approx(index.score("leave policy", "a"))


def test_search_respects_the_limit_after_a_tie():
    index = BM25Index(
        [Chunk(name, name, "general", "policy") for name in ["c", "b", "a"]]
    )

    # Equal scores use the ID as the stable tie breaker.
    assert [chunk_id for chunk_id, _ in index.search("policy", frozenset({"general"}), 2)] == [
        "a",
        "b",
    ]
