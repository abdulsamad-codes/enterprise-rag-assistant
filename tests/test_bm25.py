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


# ---------- search(): step 2 of the BM25 plan ----------


def test_search_never_returns_a_disallowed_department():
    # The finance chunk is the best match; an engineer must still not receive it (design 4.7).
    index = BM25Index(
        [
            _chunk("fin", "budget budget budget", "finance"),
            _chunk("eng", "budget for servers", "engineering"),
        ]
    )

    # k=1 also proves the mask is applied before the top-k cut: cutting first would
    # keep only the finance chunk and leave nothing after masking.
    results = index.search("budget", frozenset({"engineering"}), k=1)

    assert [chunk_id for chunk_id, _ in results] == ["eng"]


def test_search_score_is_computed_over_all_chunks():
    index = BM25Index(
        [
            _chunk("eng", "budget for servers", "engineering"),
            # Hidden from engineers, but they still count towards N, df and avg_len (rule 5).
            _chunk("fin1", "budget", "finance"),
            _chunk("fin2", "quarterly budget review with many more words", "finance"),
        ]
    )
    # Taken before searching, so search() cannot influence the expected number.
    expected = index.score("budget", "eng")

    results = index.search("budget", frozenset({"engineering"}))

    assert results == [("eng", expected)]


def test_search_returns_top_k_in_descending_order_without_zero_scores():
    index = BM25Index(
        [
            _chunk("low", "vacation travel travel"),
            _chunk("none", "expense report form"),
            _chunk("high", "vacation vacation vacation"),
            _chunk("mid", "vacation vacation travel"),
        ]
    )
    allowed = frozenset({"engineering"})

    top_two = index.search("vacation", allowed, k=2)
    everything = index.search("vacation", allowed, k=20)

    assert [chunk_id for chunk_id, _ in top_two] == ["high", "mid"]
    # "none" scores zero, so asking for 20 still returns only the three real matches.
    assert [chunk_id for chunk_id, _ in everything] == ["high", "mid", "low"]
    scores = [score for _, score in everything]
    assert scores == sorted(scores, reverse=True)


def test_search_breaks_ties_by_chunk_id():
    # Identical text gives identical scores; inserted out of order on purpose.
    index = BM25Index(
        [_chunk("b", "vacation"), _chunk("c", "vacation"), _chunk("a", "vacation")]
    )

    results = index.search("vacation", frozenset({"engineering"}))

    assert [chunk_id for chunk_id, _ in results] == ["a", "b", "c"]


def test_search_returns_nothing_without_departments_or_query_tokens():
    index = BM25Index([_chunk("a", "vacation policy")])

    assert index.search("vacation", frozenset()) == []
    assert index.search("", frozenset({"engineering"})) == []
    assert index.search("?!", frozenset({"engineering"})) == []


def test_search_rejects_an_unknown_department():
    index = BM25Index([_chunk("a", "vacation policy")])

    # One bad name fails the whole call, even next to a valid one (design rule 3).
    with pytest.raises(ValueError):
        index.search("vacation", frozenset({"engineering", "legal"}))


def test_search_rejects_k_below_one():
    index = BM25Index([_chunk("a", "vacation policy")])

    # A negative k would silently slice results off the end; zero is a caller bug too.
    for bad_k in (0, -1):
        with pytest.raises(ValueError):
            index.search("vacation", frozenset({"engineering"}), k=bad_k)
