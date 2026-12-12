import math

import pytest

from src.ingestion.chunking import Chunk
from src.retrieval.bm25 import BM25Index


def _chunk(chunk_id: str, text: str, department: str = "engineering") -> Chunk:
    # Small helper so each test shows only the fields that matter to scoring.
    return Chunk(
        chunk_id=chunk_id, document_id=chunk_id, department=department, text=text
    )


# ---------- score(): step 1 of the BM25 plan ----------


def test_score_is_positive_with_term_and_zero_without():
    index = BM25Index([_chunk("a", "vacation policy"), _chunk("b", "expense report")])

    assert index.score("vacation", "a") > 0
    # A chunk that lacks every query term must score exactly zero, not a small number.
    assert index.score("vacation", "b") == 0.0


def test_score_rises_with_more_occurrences():
    # Same length (3 tokens) so only the term frequency differs.
    index = BM25Index(
        [_chunk("a", "vacation vacation days"), _chunk("b", "vacation travel days")]
    )

    assert index.score("vacation", "a") > index.score("vacation", "b")


def test_rare_term_outscores_common_term_in_same_chunk():
    # "payroll" appears in 1 of 3 chunks, "leave" in all 3, so payroll carries more information.
    index = BM25Index(
        [_chunk("a", "leave payroll"), _chunk("b", "leave"), _chunk("c", "leave")]
    )

    assert index.score("payroll", "a") > index.score("leave", "a")


def test_score_ignores_case_and_punctuation():
    index = BM25Index([_chunk("a", "vacation policy"), _chunk("b", "expense report")])

    # The query goes through the same tokenizer as the chunks.
    assert index.score("VACATION!", "a") == index.score("vacation", "a")


def test_shorter_chunk_scores_higher_for_same_term_count():
    # Both contain "vacation" once; the longer chunk dilutes it (length normalization).
    index = BM25Index(
        [_chunk("a", "vacation days"), _chunk("b", "vacation days off work right now")]
    )

    assert index.score("vacation", "a") > index.score("vacation", "b")


def test_query_without_tokens_scores_zero():
    index = BM25Index([_chunk("a", "vacation policy")])

    assert index.score("", "a") == 0.0
    # Punctuation only produces no tokens either.
    assert index.score("?!", "a") == 0.0


def test_unknown_chunk_id_raises_key_error():
    index = BM25Index([_chunk("a", "vacation policy")])

    # Fail loudly: a typo in an ID must not look like "no match".
    with pytest.raises(KeyError):
        index.score("vacation", "missing")


def test_score_matches_hand_computed_bm25_value():
    # Three chunks so the IDF numerator and denominator differ (N - df != df);
    # with two chunks a broken "+ 0.5" constant could cancel out and go unnoticed.
    index = BM25Index(
        [
            _chunk("a", "vacation days"),  # 2 tokens
            _chunk("b", "expense report form"),  # 3 tokens
            _chunk("c", "expense claims"),  # 2 tokens
        ]
    )

    # Worked by hand from the formula, not copied from the code's output:
    #   n = 3 chunks, df = 1 ("vacation" is only in a), tf = 1, avg_len = 7/3
    #   idf    = ln(1 + (3 - 1 + 0.5) / (1 + 0.5)) = ln(8/3)      = 0.980829
    #   norm   = 1 - 0.75 + 0.75 * 2 / (7/3)       = 25/28        = 0.892857
    #   weight = 1 * 2.5 / (1 + 1.5 * 25/28)       = 140/131      = 1.068702
    #   score  = 0.980829 * 1.068702                              = 1.048214
    n, df, tf, k1, b = 3, 1, 1, 1.5, 0.75
    avg_len = (2 + 3 + 2) / 3
    idf = math.log(1 + (n - df + 0.5) / (df + 0.5))  # ln(8/3)
    expected = idf * tf * (k1 + 1) / (tf + k1 * (1 - b + b * 2 / avg_len))

    assert index.score("vacation", "a") == pytest.approx(expected)


def test_duplicate_chunk_ids_are_rejected():
    # Two chunks with one ID would silently overwrite each other's statistics.
    with pytest.raises(ValueError):
        BM25Index([_chunk("a", "vacation"), _chunk("a", "expense")])
