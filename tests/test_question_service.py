"""One class holds the steps from a question to its sources, for every caller (FR-03, FR-05, FR-13).

The API and the command line each had their own copy of these steps. A rule that is changed in
only one copy, such as the access filter, would leave the other one open.
"""

import json

import pytest
from fastapi.testclient import TestClient

import src.api.app as app_module
import src.cli as cli
from src.api.auth import TokenAuth
from src.core.chunk_store import ChunkStore
from src.core.config import ROLE_DEPARTMENTS
from src.generation.answer import Completion
from src.generation.citations import NOT_FOUND
from src.generation.question_service import QuestionService
from src.ingestion.chunking import Chunk
from src.retrieval.bm25 import BM25Index
from src.retrieval.settings import TOP_K
from tests.hashes import hashed


def chunk(chunk_id, department, text, **more):
    return Chunk(chunk_id, chunk_id.partition("#")[0], department, text, **more)


LEAVE = chunk(
    "company/leave.md#000",
    "general",
    "holiday rules for everyone",
    title="Leave",
    section="Rules",
)
TRAVEL = chunk(
    "company/travel.pdf#000", "general", "holiday travel", title="travel", page=2
)
PAYROLL = chunk(
    "finance/payroll.md#000", "finance", "holiday payroll salary", title="Payroll"
)
CHUNKS = [LEAVE, TRAVEL, PAYROLL]


class Corpus:
    """Hands out the index and its chunks, and counts how often it is asked."""

    def __init__(self, chunks):
        self.copies = [(BM25Index(chunks), {c.chunk_id: c for c in chunks})]
        self.calls = 0

    def __call__(self):
        self.calls += 1
        return self.copies[min(self.calls, len(self.copies)) - 1]


class Model:
    """Cites the IDs it is told to, and keeps the prompts it was sent."""

    def __init__(self, *citations, error=None):
        self.reply = json.dumps(
            {"answer": "Ask your manager.", "citations": list(citations)}
        )
        self.error = error
        self.prompts = []
        self.made = 0

    def __call__(self):
        self.made += 1
        return self

    def generate(self, prompt):
        self.prompts.append(prompt)
        if self.error:
            raise self.error
        return Completion(self.reply, 30, 4)


def service(chunks=CHUNKS, model=None):
    return QuestionService(Corpus(chunks), model or Model())


# --- Searching ----------------------------------------------------------------------


@pytest.mark.parametrize("role", sorted(ROLE_DEPARTMENTS))
def test_a_search_returns_only_chunks_the_role_may_read(role):
    found = service().search("holiday", role)

    allowed = [c for c in CHUNKS if c.department in ROLE_DEPARTMENTS[role]]
    assert {c.chunk_id for c in found.chunks} == {c.chunk_id for c in allowed}
    assert (PAYROLL in found.chunks) == (role == "finance")


def test_the_filter_works_before_the_best_results_are_taken():
    # Filtering afterwards would leave nothing: the restricted chunks fill every place.
    crowd = [
        chunk(f"finance/ledger.md#{n:03d}", "finance", "holiday holiday")
        for n in range(TOP_K + 5)
    ]

    assert service([*crowd, LEAVE]).search("holiday", "engineer").chunks == (LEAVE,)


def test_the_matches_keep_their_scores_and_the_order_of_the_chunks():
    # The query log needs the scores (FR-08).
    found = service().search("holiday payroll", "finance")

    assert found.question == "holiday payroll"
    assert [chunk_id for chunk_id, _score in found.matches] == [
        c.chunk_id for c in found.chunks
    ]
    scores = [score for _chunk_id, score in found.matches]
    assert (
        found.chunks[0] == PAYROLL
        and scores == sorted(scores, reverse=True)
        and scores[0] > 0
    )


def test_the_number_of_results_is_the_shared_setting_unless_the_caller_chooses():
    many = service(
        [
            chunk(f"company/{n:02d}.md#000", "general", "holiday")
            for n in range(TOP_K + 5)
        ]
    )

    assert len(many.search("holiday", "engineer").chunks) == TOP_K
    assert len(many.search("holiday", "engineer", k=2).chunks) == 2


def test_an_unknown_role_is_refused_before_anything_is_loaded():
    corpus = Corpus(CHUNKS)

    with pytest.raises(ValueError):
        QuestionService(corpus, Model()).search("holiday", "director")

    assert corpus.calls == 0


def test_a_failure_to_load_the_corpus_is_not_reported_as_no_result():
    def broken():
        raise RuntimeError("index unavailable")

    with pytest.raises(RuntimeError, match="index unavailable"):
        QuestionService(broken, Model()).search("holiday", "engineer")


# --- Answering ----------------------------------------------------------------------


def test_an_answer_names_its_sources_from_our_own_chunks():
    model = Model(TRAVEL.chunk_id, LEAVE.chunk_id)
    questions = service(model=model)

    reply = questions.answer(questions.search("holiday", "engineer"))

    assert reply.answer.found and reply.answer.text == "Ask your manager."
    # In the order of the citations, with the title, section and page of the stored chunk.
    assert reply.sources == (TRAVEL, LEAVE)
    # Needed for the usage limits and the log, also when an answer is refused.
    assert (reply.answer.prompt_tokens, reply.answer.completion_tokens) == (30, 4)


def test_the_model_sees_only_what_the_role_may_read():
    model = Model(LEAVE.chunk_id)
    questions = service(model=model)

    questions.answer(questions.search("holiday", "engineer"))

    (prompt,) = model.prompts
    assert LEAVE.text in prompt
    assert PAYROLL.text not in prompt and PAYROLL.chunk_id not in prompt


def test_a_citation_of_a_chunk_that_was_not_sent_is_no_source():
    # The restricted chunk exists, so looking it up by its ID would succeed.
    mixed = service(model=Model(PAYROLL.chunk_id, LEAVE.chunk_id))
    only_hidden = service(model=Model(PAYROLL.chunk_id))

    assert mixed.answer(mixed.search("holiday", "engineer")).sources == (LEAVE,)
    refused = only_hidden.answer(only_hidden.search("holiday", "engineer"))
    assert (refused.answer.found, refused.answer.text, refused.sources) == (
        False,
        NOT_FOUND,
        (),
    )
    assert refused.answer.prompt_tokens == 30


def test_a_blocked_page_and_a_missing_page_give_the_same_reply_without_a_model():
    model = Model(PAYROLL.chunk_id)
    questions = service(model=model)

    blocked = questions.search("payroll salary", "engineer")
    missing = questions.search("unmatchedxyz", "engineer")

    assert (
        (blocked.matches, blocked.chunks)
        == (missing.matches, missing.chunks)
        == ((), ())
    )
    assert questions.answer(blocked) == questions.answer(missing)
    assert questions.answer(blocked).answer.text == NOT_FOUND
    # Not even made: without a key, "not found" is still the right reply.
    assert model.made == 0


def test_a_search_alone_makes_no_model():
    model = Model()

    service(model=model).search("holiday", "engineer")

    assert model.made == 0


def test_a_failing_model_is_never_reported_as_not_found():
    error = TimeoutError("provider")
    questions = service(model=Model(error=error))
    found = questions.search("holiday", "engineer")

    with pytest.raises(TimeoutError) as raised:
        questions.answer(found)

    # Unchanged, because each caller decides what is safe to show.
    assert raised.value is error


def test_an_answer_uses_the_copy_that_was_searched():
    # The service swaps in a new copy while it runs. By then the page may be gone or changed.
    corpus = Corpus([LEAVE])
    changed = chunk(
        LEAVE.chunk_id, "general", "holiday rules, changed", title="Changed"
    )
    corpus.copies.append((BM25Index([changed]), {changed.chunk_id: changed}))
    model = Model(LEAVE.chunk_id)
    questions = QuestionService(corpus, model)

    reply = questions.answer(questions.search("holiday", "engineer"))

    assert reply.sources == (LEAVE,)
    assert "changed" not in model.prompts[0]
    assert corpus.calls == 1


# --- The callers --------------------------------------------------------------------


@pytest.mark.parametrize("caller", [app_module, cli])
def test_no_caller_keeps_its_own_copy_of_the_steps(caller):
    assert caller.QuestionService is QuestionService
    # With these, a caller could search or ask the model without going through the service.
    assert not hasattr(caller, "answer_question")


def watching(asked):
    """The real service, which also writes down what it is asked."""

    class Watched(QuestionService):
        def search(self, question, role, **more):
            asked.append(("search", question, role))
            return super().search(question, role, **more)

        def answer(self, found):
            asked.append(("answer", found.question))
            return super().answer(found)

    return Watched


def test_the_api_asks_the_service(tmp_path, monkeypatch):
    monkeypatch.setenv("QUERY_LOG_PATH", str(tmp_path / "queries.jsonl"))
    asked = []
    monkeypatch.setattr(app_module, "QuestionService", watching(asked))
    app = app_module.create_app(
        chunks=CHUNKS,
        auth=TokenAuth("test-only-signing-secret-at-least-32-bytes", {"user": (hashed("password"), "engineer")}),
        client_factory=Model(LEAVE.chunk_id),
    )

    with TestClient(app) as client:
        login = client.post("/auth/login", json={"username": "user", "password": "password"})
        headers = {"Authorization": "Bearer " + login.json()["token"]}
        body = client.post("/ask", json={"question": "holiday"}, headers=headers).json()

    assert body["citations"] == [LEAVE.chunk_id]
    assert asked == [("search", "holiday", "engineer"), ("answer", "holiday")]


@pytest.mark.parametrize("answer", [True, False])
def test_the_command_line_asks_the_service(tmp_path, monkeypatch, capsys, answer):
    database = tmp_path / "chunks.db"
    store = ChunkStore(str(database))
    store.replace_document(LEAVE.document_id, [LEAVE])
    store.close()
    asked = []

    monkeypatch.setattr(cli, "QuestionService", watching(asked))
    options = ["--answer"] if answer else []

    code = cli.main(
        ["ask", "--role", "engineer", "--db", str(database), *options, "holiday"],
        client_factory=Model(LEAVE.chunk_id),
    )

    assert code == 0
    assert "Leave, section Rules — company/leave.md#000" in capsys.readouterr().out
    assert (
        asked == [("search", "holiday", "engineer")] + [("answer", "holiday")] * answer
    )
