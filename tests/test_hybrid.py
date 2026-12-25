"""Search by words and by meaning together, merged by rank.

docs/09-embeddings-design.md, section 2. The access rules have a file of their own,
test_hybrid_access.py. The vector search needs numpy, which only requirements-embeddings.txt
installs, so its tests are skipped without it. Merging needs nothing.
"""

import importlib.util
import math
import random
import sqlite3
import subprocess
import sys
from array import array
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import pytest

from src.core.chunk_store import VECTOR_LENGTH, ChunkStore, PageVectors
from src.core.config import KNOWN_DEPARTMENTS
from src.ingestion.chunking import Chunk
from src.retrieval.bm25 import BM25Index
from src.retrieval.hybrid import HybridIndex, VectorIndex, merge
from tests.vectors import FakeModel, vector

ROOT = Path(__file__).resolve().parents[1]
DEPARTMENTS = sorted(KNOWN_DEPARTMENTS)
GENERAL = frozenset({"general"})

needs_numpy = pytest.mark.skipif(
    importlib.util.find_spec("numpy") is None,
    reason="numpy is not installed (requirements-embeddings.txt)",
)


def chunk(chunk_id, text="nothing", department="general"):
    return Chunk(chunk_id, chunk_id.partition("#")[0], department, text)


def ids(results):
    return [chunk_id for chunk_id, _ in results]


# ---------- Merging two lists by rank ----------


def test_merging_scores_match_values_worked_out_by_hand():
    words = [("a", 9.0), ("b", 5.0), ("c", 1.0)]
    meaning = [("c", 0.9), ("a", 0.8), ("d", 0.7)]

    merged = merge(words, meaning, 10)

    # Each list gives 1 / (60 + rank), and the first rank is 1.
    assert merged == [
        ("a", pytest.approx(1 / 61 + 1 / 62)),
        ("c", pytest.approx(1 / 63 + 1 / 61)),
        ("b", pytest.approx(1 / 62)),
        ("d", pytest.approx(1 / 63)),
    ]


def test_merging_reads_only_the_order_and_never_the_scores():
    # The two scores are on different scales: one would drown the other.
    small = merge([("a", 0.2), ("b", 0.1)], [("b", 0.02), ("c", 0.01)], 10)
    large = merge([("a", 900.0), ("b", 1.0)], [("b", -0.1), ("c", -0.9)], 10)

    assert small == large


def test_merging_breaks_ties_by_chunk_id_and_then_cuts():
    # b and a are both first in one list, so their scores are equal.
    assert ids(merge([("b", 1.0), ("d", 0.5)], [("a", 1.0), ("c", 0.5)], 3)) == ["a", "b", "c"]


def test_merging_works_with_an_empty_list():
    only = [("a", 3.0), ("b", 2.0)]

    assert ids(merge(only, [], 10)) == ids(merge([], only, 10)) == ["a", "b"]
    assert merge([], [], 10) == []


# ---------- The vector search ----------


@needs_numpy
def test_vectors_are_ordered_by_similarity_and_ties_by_chunk_id():
    vectors = {
        "opposite": vector(-1, -2, -3, -4),
        "z-same": vector(1, 2, 3, 4),
        "half": vector(1, 2, 5, 6),
        "a-same": vector(1, 2, 3, 4),
    }
    index = VectorIndex([chunk(chunk_id) for chunk_id in vectors], vectors)

    results = index.search(vector(1, 2, 3, 4), GENERAL, 10)

    assert results == [("a-same", 1.0), ("z-same", 1.0), ("half", 0.5), ("opposite", -1.0)]
    # The same order when the cut falls between two equal ones.
    assert index.search(vector(1, 2, 3, 4), GENERAL, 1) == [("a-same", 1.0)]


@needs_numpy
def test_equal_vectors_in_two_departments_are_ordered_by_chunk_id():
    chunks = [chunk("b", department="general"), chunk("a", department="onboarding")]
    index = VectorIndex(chunks, {"a": vector(1, 2, 3, 4), "b": vector(1, 2, 3, 4)})

    results = index.search(vector(1, 2, 3, 4), frozenset({"general", "onboarding"}), 1)

    assert ids(results) == ["a"]


@needs_numpy
def test_a_vector_whose_chunk_was_left_out_is_ignored():
    # The service leaves out pages with an outdated label. Their vectors are still in the store.
    index = VectorIndex([chunk("a")], {"a": vector(1, 2, 5, 6), "left-out": vector(1, 2, 3, 4)})

    assert ids(index.search(vector(1, 2, 3, 4), KNOWN_DEPARTMENTS, 10)) == ["a"]


@needs_numpy
@pytest.mark.parametrize(
    "numbers",
    [
        [0.0] * VECTOR_LENGTH,
        [1.0] * VECTOR_LENGTH,
        [0.9] + [0.0] * (VECTOR_LENGTH - 1),
        [float("nan")] + [0.0] * (VECTOR_LENGTH - 1),
        [float("inf")] + [0.0] * (VECTOR_LENGTH - 1),
        [1.0] + [0.0] * (VECTOR_LENGTH - 2),
    ],
    ids=["zeros", "too long", "a little short", "nan", "inf", "wrong count"],
)
@pytest.mark.parametrize("department", ["general", "finance"])
def test_a_vector_that_would_spoil_the_order_is_refused(numbers, department):
    # The comparison is only right for vectors of length 1. A longer one would win too often.
    chunks = [chunk("good"), chunk("bad#007", "secret text", department)]
    vectors = {"good": vector(1, 2, 3, 4), "bad#007": array("f", numbers)}

    with pytest.raises(ValueError, match="bad#007") as error:
        VectorIndex(chunks, vectors)

    assert "secret" not in str(error.value)


@needs_numpy
def test_small_rounding_differences_in_a_vector_are_accepted():
    # The model's own vectors have length 1 only up to the last digits.
    numbers = vector(1, 2, 3, 4)
    numbers[0] += 1e-6

    assert VectorIndex([chunk("a")], {"a": numbers}).search(vector(1, 2, 3, 4), GENERAL, 1)


# ---------- Both together ----------


@needs_numpy
def test_a_page_with_other_words_is_found_by_its_meaning():
    chunks = [chunk("leave", "annual vacation rules"), chunk("cars", "parking rules")]
    vectors = {"leave": vector(1, 2, 3, 4), "cars": vector(5, 6, 7, 8)}
    index = HybridIndex(chunks, vectors, FakeModel({"time off": vector(1, 2, 3, 4)}))

    results = index.search("time off", GENERAL, 1)

    assert BM25Index(chunks).search("time off", GENERAL) == []
    assert results == [("leave", pytest.approx(1 / 61))]


@needs_numpy
def test_a_chunk_without_a_vector_is_still_found_by_its_words():
    # While ingest is still making vectors, new pages have none.
    chunks = [chunk("new", "parking rules"), chunk("old", "other text")]
    index = HybridIndex(chunks, {"old": vector(1, 2, 3, 4)}, FakeModel({}))

    assert set(ids(index.search("parking", GENERAL))) == {"new", "old"}


@needs_numpy
def test_no_vectors_at_all_gives_the_order_of_the_words():
    chunks = [chunk("a", "rules rules"), chunk("b", "rules and more"), chunk("c", "none")]
    index = HybridIndex(chunks, {}, FakeModel({}))

    assert ids(index.search("rules", GENERAL)) == ids(BM25Index(chunks).search("rules", GENERAL))


@needs_numpy
def test_each_search_gives_at_least_twenty_results_to_the_merge():
    # x is tenth in both lists, so together it beats every chunk that is in one list only.
    words = [chunk(f"w{n}", "rules " * (30 - n)) for n in range(9)]
    meaning = [chunk(f"m{n}") for n in range(9)]
    index = HybridIndex(
        [*words, *meaning, chunk("x", "rules")],
        {c.chunk_id: vector(1, 2, 3, 4) for c in meaning} | {"x": vector(1, 2, 3, 5)},
        FakeModel({}),
    )

    assert ids(index.search("rules", GENERAL, 1)) == ["x"]


@needs_numpy
def test_more_than_twenty_results_can_be_asked_for():
    chunks = [chunk(f"c{n:02d}") for n in range(30)]
    vectors = {c.chunk_id: vector(1, 2, 3, 4) for c in chunks}

    results = HybridIndex(chunks, vectors, FakeModel({})).search("no such word", GENERAL, 25)

    assert ids(results) == [f"c{n:02d}" for n in range(25)]


@needs_numpy
def test_the_model_gets_the_question_once_and_unchanged():
    model = FakeModel({})
    index = HybridIndex([chunk("a")], {"a": vector(1, 2, 3, 4)}, model)

    index.search("  Wie viele Tage?\n", GENERAL)

    assert model.asked == ["  Wie viele Tage?\n"]


@needs_numpy
def test_a_failing_model_is_an_error_and_not_a_weaker_search():
    # Falling back to words alone would hide the failure from everyone.
    class Broken(FakeModel):
        def embed(self, text):
            raise RuntimeError("no memory")

    index = HybridIndex([chunk("a", "rules")], {"a": vector(1, 2, 3, 4)}, Broken({}))

    with pytest.raises(RuntimeError, match="no memory"):
        index.search("rules", GENERAL)


@needs_numpy
@pytest.mark.parametrize("k", [0, -1])
def test_k_below_one_is_an_error(k):
    model = FakeModel({})
    vectors = {"a": vector(1, 2, 3, 4)}

    with pytest.raises(ValueError):
        HybridIndex([chunk("a")], vectors, model).search("rules", GENERAL, k)
    with pytest.raises(ValueError):
        VectorIndex([chunk("a")], vectors).search(vector(1, 2, 3, 4), GENERAL, k)

    assert model.asked == []


@needs_numpy
def test_two_chunks_with_one_id_are_refused():
    with pytest.raises(ValueError, match="a#000"):
        HybridIndex([chunk("a#000"), chunk("a#000")], {"a#000": vector(1, 2, 3, 4)}, FakeModel({}))


# ---------- Compared with a slow and simple method ----------


def random_vector(rng):
    # Few places, so that many similarities are equal and the ties matter.
    return vector(*(place * rng.choice((1, -1)) for place in rng.sample(range(1, 7), 4)))


def random_case(seed):
    rng = random.Random(seed)
    chunks = [
        chunk(
            f"p{n:03d}",
            " ".join(rng.choices(["w0", "w1", "w2", "w3", "w4"], k=rng.randint(1, 6))),
            rng.choice(DEPARTMENTS),
        )
        for n in rng.sample(range(200), rng.randint(1, 90))
    ]
    # Some chunks have no vector yet.
    vectors = {c.chunk_id: random_vector(rng) for c in chunks if rng.random() < 0.9}
    questions = {f"w{n} w{rng.randint(0, 9)}": random_vector(rng) for n in range(8)}
    return rng, chunks, vectors, questions


def simple_search(chunks, vectors, model, question, departments, k):
    """Compare every permitted vector number by number, sort everything, then merge."""
    length = max(20, k)
    asked = model.vectors[question]
    near = sorted(
        (-sum(x * y for x, y in zip(asked, vectors[c.chunk_id])), c.chunk_id)
        for c in chunks
        if c.department in departments and c.chunk_id in vectors
    )[:length]
    scores = {}
    by_words = ids(BM25Index(chunks).search(question, departments, length))
    for ranked in (by_words, [chunk_id for _, chunk_id in near]):
        for rank, chunk_id in enumerate(ranked, start=1):
            scores[chunk_id] = scores.get(chunk_id, 0.0) + 1 / (60 + rank)
    return sorted(scores.items(), key=lambda found: (-found[1], found[0]))[:k]


@needs_numpy
@pytest.mark.parametrize("seed", range(40))
def test_results_match_the_simple_method_exactly(seed):
    rng, chunks, vectors, questions = random_case(seed)
    model = FakeModel(questions)
    index = HybridIndex(chunks, vectors, model)

    for question in questions:
        departments = frozenset(rng.sample(DEPARTMENTS, rng.randint(1, len(DEPARTMENTS))))
        k = rng.choice((1, 3, 10, 20, 35))
        expected = simple_search(chunks, vectors, model, question, departments, k)
        assert index.search(question, departments, k) == expected


@needs_numpy
def test_many_threads_get_the_same_answers_as_one():
    rng, chunks, vectors, questions = random_case(4)
    index = HybridIndex(chunks, vectors, FakeModel(questions))
    jobs = [
        (question, frozenset(rng.sample(DEPARTMENTS, rng.randint(1, len(DEPARTMENTS)))))
        for question in rng.choices(list(questions), k=300)
    ]
    expected = [index.search(*job) for job in jobs]

    with ThreadPoolExecutor(10) as pool:
        assert list(pool.map(lambda job: index.search(*job), jobs)) == expected


# ---------- Stored numbers, and embeddings that are off ----------


@pytest.mark.parametrize("number", [math.nan, math.inf, -math.inf])
def test_a_stored_vector_with_an_impossible_number_is_an_error(tmp_path, number):
    # The right length, so only its numbers show the damage. One NaN can spoil a whole ranking.
    path = tmp_path / "chunks.db"
    page = chunk("company/a.md#000", "secret text")
    with closing(ChunkStore(str(path), vectors=True)) as store:
        store.replace_document(page.document_id, [page], checksum="c")
        good = PageVectors(page.document_id, "c", {page.chunk_id: vector(1, 2, 3, 4)})
        store.save_vectors([good], "fake:1")
        damaged = vector(1, 2, 3, 4)
        damaged[200] = number
        if sys.byteorder == "big":
            damaged.byteswap()
        with closing(sqlite3.connect(path)) as other, other:
            other.execute("UPDATE chunks SET vector = ?", (damaged.tobytes(),))

        with pytest.raises(ValueError, match="company/a.md#000") as error:
            store.get_vectors(GENERAL, "fake:1")

    assert "secret" not in str(error.value)


def test_importing_the_file_does_not_load_numpy():
    # The program must run without the optional packages while embeddings are off.
    code = "import sys; import src.retrieval.hybrid; sys.exit('numpy' in sys.modules)"

    assert subprocess.run([sys.executable, "-c", code], cwd=ROOT, timeout=60).returncode == 0
