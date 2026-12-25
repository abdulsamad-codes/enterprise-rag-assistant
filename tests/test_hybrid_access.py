"""Nobody gets a page of another department from the hybrid search (FR-05, NFR-03).

docs/09-embeddings-design.md, section 3 lists these tests. They need numpy, which only
requirements-embeddings.txt installs, and are skipped without it.
"""

import random
import time
from contextlib import closing

import pytest

pytest.importorskip("numpy", reason="numpy is not installed (requirements-embeddings.txt)")

from fastapi.testclient import TestClient

import src.api.app as app_module
from src.api.auth import TokenAuth
from src.core.chunk_store import ChunkStore, PageVectors
from src.core.config import KNOWN_DEPARTMENTS, ROLE_DEPARTMENTS, allowed_departments
from src.generation.answer import Completion
from src.ingestion.chunking import Chunk
from src.retrieval import live_index
from src.retrieval.hybrid import HybridIndex, VectorIndex
from src.retrieval.live_index import RETRY_PAUSE, LiveIndex
from tests.hashes import hashed
from tests.replies import model_refusal
from tests.test_live_index import Clock, remove
from tests.vectors import FakeModel, vector

GENERAL = frozenset({"general"})
SAME, NEAR, FAR = vector(1, 2, 3, 4), vector(1, 2, 3, 5), vector(5, 6, 7, 8)


def chunk(chunk_id, department, text):
    return Chunk(chunk_id, chunk_id.partition("#")[0], department, text)


def ids(results):
    return [chunk_id for chunk_id, _ in results]


# ---------- The search itself ----------


@pytest.mark.parametrize("role", sorted(ROLE_DEPARTMENTS))
def test_search_never_returns_a_disallowed_department(role):
    # Every page matches in both searches, so only the filter can keep one out.
    departments = {f"{name}-{n}": name for name in KNOWN_DEPARTMENTS for n in range(8)}
    chunks = [chunk(chunk_id, name, "budget rules") for chunk_id, name in departments.items()]
    index = HybridIndex(chunks, {chunk_id: SAME for chunk_id in departments}, FakeModel({}))
    allowed = allowed_departments(role)

    results = ids(index.search("budget", allowed, 100))

    assert {departments[chunk_id] for chunk_id in results} == allowed
    assert len(results) == 8 * len(allowed)


def test_hidden_chunks_take_no_place():
    # More hidden pages than either list is long, and all of them match better.
    hidden = [chunk(f"a{n:02d}", "finance", "budget budget budget") for n in range(50)]
    visible = chunk("z", "general", "the budget of the office move")
    vectors = {c.chunk_id: SAME for c in hidden} | {"z": NEAR}
    index = HybridIndex([*hidden, visible], vectors, FakeModel({}))

    assert ids(index.search("budget", GENERAL, 1)) == ["z"]
    # And each of the two searches finds it: first in both lists.
    assert index.search("budget", GENERAL, 1)[0][1] == pytest.approx(2 / 61)


class Untouchable:
    """Fails the test when anything is done with it."""

    def __getattribute__(self, name):
        raise AssertionError("a hidden vector was used")

    def _refuse(self, *_):
        raise AssertionError("a hidden vector was used")

    __matmul__ = __rmatmul__ = __mul__ = __getitem__ = __len__ = __iter__ = _refuse
    __array_ufunc__ = None  # Makes numpy hand its own operations over to the methods above.


def test_hidden_vectors_are_never_compared():
    chunks = [chunk("fin", "finance", "budget"), chunk("gen", "general", "budget")]
    index = VectorIndex(chunks, {"fin": SAME, "gen": NEAR})
    expected = index.search(SAME, GENERAL, 10)
    # The rows are kept apart by department, so hidden ones need not be looked at to skip them.
    assert set(index._rows) == {"finance", "general"}
    index._rows["finance"] = Untouchable()

    assert index.search(SAME, GENERAL, 10) == expected == [("gen", 0.75)]
    with pytest.raises(AssertionError, match="hidden"):
        index.search(SAME, frozenset({"finance"}), 10)


def test_vector_results_match_a_store_without_the_hidden_pages():
    rng = random.Random(9)
    places = [1, 2, 3, 4, 5, 6]

    def any_vector():
        return vector(*(place * rng.choice((1, -1)) for place in rng.sample(places, 4)))

    names = sorted(KNOWN_DEPARTMENTS)
    chunks = [chunk(f"c{n:03d}", rng.choice(names), "text") for n in range(150)]
    vectors = {c.chunk_id: any_vector() for c in chunks}
    everything = VectorIndex(chunks, vectors)

    for role in ROLE_DEPARTMENTS:
        allowed = allowed_departments(role)
        permitted = [c for c in chunks if c.department in allowed]
        alone = VectorIndex(permitted, {c.chunk_id: vectors[c.chunk_id] for c in permitted})
        for _ in range(20):
            question = any_vector()
            for k in (1, 10, 200):
                assert everything.search(question, allowed, k) == alone.search(
                    question, allowed, k
                )


def test_no_departments_means_no_results_and_no_work():
    model = FakeModel({})
    index = HybridIndex([chunk("a", "general", "budget")], {"a": SAME}, model)

    assert index.search("budget", frozenset()) == []
    assert model.asked == []


def test_unknown_department_is_an_error():
    chunks, vectors, model = [chunk("a", "general", "budget")], {"a": SAME}, FakeModel({})
    # One bad name fails the whole call, even next to a valid one (design rule 3).
    departments = frozenset({"general", "legal"})

    with pytest.raises(ValueError, match="legal"):
        HybridIndex(chunks, vectors, model).search("budget", departments)
    with pytest.raises(ValueError, match="legal"):
        VectorIndex(chunks, vectors).search(SAME, departments, 5)

    assert model.asked == []


# ---------- Through the API ----------


class Refusing:
    """A language model that finds no answer, and keeps the prompts it was sent."""

    def __init__(self):
        self.prompts = []

    def __call__(self):
        return self

    def generate(self, prompt):
        self.prompts.append(prompt)
        return Completion(model_refusal(), 30, 4)


def test_a_blocked_and_a_missing_page_take_the_same_path(tmp_path, monkeypatch):
    monkeypatch.setenv("QUERY_LOG_PATH", str(tmp_path / "queries.jsonl"))
    chunks = [
        chunk("company/leave.md#000", "general", "holiday rules"),
        chunk("finance/payroll.md#000", "finance", "salary bands"),
    ]
    vectors = {"company/leave.md#000": FAR, "finance/payroll.md#000": SAME}
    # One question fits the hidden page exactly. The other is about nothing we have.
    blocked, missing = "salary bands", "moon landing"
    search_model = FakeModel({blocked: SAME, missing: vector(9, 10, 11, 12)})
    # The setting for this comes with PR 5. Until then the index is swapped in here.
    monkeypatch.setattr(
        app_module, "BM25Index", lambda given: HybridIndex(given, vectors, search_model)
    )
    language_model = Refusing()
    users = {"user": (hashed("password"), "engineer")}
    app = app_module.create_app(
        chunks=chunks,
        auth=TokenAuth("test-only-signing-secret-at-least-32-bytes", users),
        client_factory=language_model,
    )

    with TestClient(app) as client:
        login = client.post("/auth/login", json={"username": "user", "password": "password"})
        headers = {"Authorization": "Bearer " + login.json()["token"]}
        replies = [
            client.post("/ask", json={"question": question}, headers=headers)
            for question in (blocked, missing)
        ]

    # Both reach the model. If only one did, the time to answer would tell them apart.
    assert len(language_model.prompts) == 2
    for prompt, question in zip(language_model.prompts, (blocked, missing)):
        assert "holiday rules" in prompt
        assert "finance/payroll.md" not in prompt
        assert "salary bands" not in prompt.replace(question, "")
    assert [reply.status_code for reply in replies] == [200, 200]
    assert replies[0].content == replies[1].content
    assert replies[0].json()["found"] is False


# ---------- While the service runs ----------


def put(path, document_id, department):
    """Store a page with its vector, as ingest does with embeddings on."""
    page = chunk(f"{document_id}#000", department, "travel policy")
    with closing(ChunkStore(str(path), vectors=True)) as store:
        store.replace_document(document_id, [page], checksum="c")
        store.save_vectors([PageVectors(document_id, "c", {page.chunk_id: SAME})], "fake:1")


@pytest.fixture
def serving(tmp_path, monkeypatch):
    """A running index over a store with vectors, and a function that applies a change to it."""
    path = tmp_path / "chunks.db"
    put(path, "company/a.md", "general")
    put(path, "company/b.md", "general")

    def build(chunks):
        # PR 5 reads both in one transaction. Until then the vectors are read here.
        with closing(ChunkStore(str(path), vectors=True)) as store:
            vectors = store.get_vectors(KNOWN_DEPARTMENTS, "fake:1")
        return HybridIndex(chunks, vectors, FakeModel({}))

    monkeypatch.setattr(live_index, "BM25Index", build)
    clock = Clock()
    live = LiveIndex(path, clock=clock)

    def found(question, department):
        return set(ids(live.get()[0].search(question, frozenset({department}))))

    def wait_until_gone(chunk_id):
        clock.now += RETRY_PAUSE
        deadline = time.monotonic() + 5
        while chunk_id in found("travel", "general") and time.monotonic() < deadline:
            time.sleep(0.01)

    return path, found, wait_until_gone


# One question finds pages by their words, the other only by their meaning.
QUESTIONS = ["travel", "something else"]


def test_a_relabelled_page_leaves_both_searches_while_serving(serving):
    path, found, wait_until_gone = serving
    for question in QUESTIONS:
        assert found(question, "general") == {"company/a.md#000", "company/b.md#000"}

    # A label that does not fit the page's path: nobody may see the page.
    put(path, "company/b.md", "finance")
    wait_until_gone("company/b.md#000")

    for question in QUESTIONS:
        assert found(question, "general") == {"company/a.md#000"}
        assert found(question, "finance") == set()


def test_a_moved_page_changes_its_readers_in_both_searches_while_serving(serving):
    path, found, wait_until_gone = serving
    found("travel", "general")

    remove(path, "company/b.md")
    put(path, "finance/b.md", "finance")
    wait_until_gone("company/b.md#000")

    for question in QUESTIONS:
        assert found(question, "general") == {"company/a.md#000"}
        assert found(question, "finance") == {"finance/b.md#000"}
