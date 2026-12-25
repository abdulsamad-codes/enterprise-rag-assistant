"""The service with search by meaning switched on.

docs/09-embeddings-design.md, sections 3 to 6. These tests need numpy, which only
requirements-embeddings.txt installs, and are skipped without it.
"""

import json
import sqlite3
import time
from contextlib import closing

import pytest

pytest.importorskip("numpy", reason="numpy is not installed (requirements-embeddings.txt)")

from fastapi.testclient import TestClient

from src import cli
from src.api.app import create_app
from src.core.chunk_store import ChunkStore
from src.generation.answer import Completion
from src.ingestion.chunking import Chunk
from src.retrieval import embeddings
from src.retrieval.hybrid import HybridIndex
from src.retrieval.live_index import RETRY_PAUSE, IndexUnavailable, LiveIndex
from tests.replies import model_refusal
from tests.test_embedding_setting import ENABLED, FOLDER, fill
from tests.test_live_index import Clock, remove
from tests.test_startup import environment, refusal  # noqa: F401
from tests.vectors import FakeModel, vector

LEAVE, SALARY, MOON = vector(1, 2, 3, 4), vector(5, 6, 7, 8), vector(9, 10, 11, 12)
# The first two questions share no word with any page, so only their meaning can find one.
VACATION, WAGES, LANDING = "annual vacation", "monthly wages", "lunar landing"
QUESTIONS = {VACATION: LEAVE, WAGES: SALARY, LANDING: MOON}
PAGES = {
    "company/leave.md": ("general", "holiday rules", LEAVE),
    "company/travel.md": ("general", "travel rules", MOON),
    "finance/payroll.md": ("finance", "salary bands", SALARY),
}
GENERAL = frozenset({"general"})


class LanguageModel:
    """A language model that finds no answer, and keeps the prompts it was sent."""

    def __init__(self):
        self.prompts = []

    def __call__(self):
        return self

    def generate(self, prompt):
        self.prompts.append(prompt)
        return Completion(model_refusal(), 30, 4)


@pytest.fixture
def path(tmp_path):
    database = tmp_path / "zebra-folder.db"
    fill(database, PAGES)
    return database


@pytest.fixture
def model():
    return FakeModel(QUESTIONS)


@pytest.fixture
def switched_on(monkeypatch, model, tmp_path):
    """The real setting, with a small model in place of the real one."""
    made = []
    monkeypatch.setattr(embeddings, "EmbeddingModel", lambda folder: made.append(folder) or model)
    monkeypatch.setenv(ENABLED, "1")
    monkeypatch.setenv(FOLDER, str(tmp_path))
    return made


def first(live, question, departments=GENERAL):
    results = live.get()[0].search(question, departments, 1)
    return results[0][0] if results else None


def ids(live, question, departments=GENERAL):
    return {chunk_id for chunk_id, _ in live.get()[0].search(question, departments, 10)}


def ask(client, question, user="alice"):
    login = client.post("/auth/login", json={"username": user, "password": "test-password"})
    headers = {"Authorization": "Bearer " + login.json()["token"]}
    return client.post("/ask", json={"question": question}, headers=headers)


def as_role(monkeypatch, role):
    from tests.test_startup import accounts

    monkeypatch.setenv("API_USERS_JSON", accounts(role=role))


# ---------- LiveIndex ----------


def test_a_page_is_found_by_its_meaning(path, model):
    live = LiveIndex(path, model=lambda: model)

    assert first(live, VACATION) == "company/leave.md#000"
    assert first(live, WAGES, frozenset({"finance"})) == "finance/payroll.md#000"
    assert live.without_vectors == 0


def test_hidden_departments_stay_hidden(path, model):
    live = LiveIndex(path, model=lambda: model)

    for question in (WAGES, "salary bands"):
        assert ids(live, question) == {"company/leave.md#000", "company/travel.md#000"}


def test_a_page_that_loses_its_vectors_is_still_found_by_its_words(path, model):
    clock = Clock()
    live = LiveIndex(path, model=lambda: model, clock=clock)
    assert "company/leave.md#000" in ids(live, VACATION)

    # The first step of ingest replaces the text, and the vectors follow minutes later.
    page = Chunk("company/leave.md#000", "company/leave.md", "general", "parental rules")
    with closing(ChunkStore(str(path), vectors=True)) as store:
        store.replace_document("company/leave.md", [page], checksum="d")
    clock.now += RETRY_PAUSE
    wait_until(lambda: live.get()[1]["company/leave.md#000"].text == "parental rules")

    assert live.without_vectors == 1
    assert first(live, "parental") == "company/leave.md#000"
    # Never by the meaning of its old text.
    assert ids(live, VACATION) == {"company/travel.md#000"}

    # The second step. The next load has the meaning of the new text.
    fill(path, {"company/leave.md": ("general", "parental rules", MOON)})
    clock.now += RETRY_PAUSE
    wait_until(lambda: live.get() and live.without_vectors == 0)

    assert "company/leave.md#000" in ids(live, LANDING)


def test_the_server_s_output_says_how_many_pages_lack_vectors(path, model, caplog):
    clock = Clock()
    live = LiveIndex(path, model=lambda: model, clock=clock)

    def change(document_id, version, expected):
        fill(path, {document_id: ("general", "zebra rules", LEAVE)}, version=version)
        clock.now += RETRY_PAUSE
        wait_until(lambda: live.get() and live.without_vectors == expected)

    live.get()
    assert caplog.messages == []  # Nothing is missing. The start itself refuses if it is.

    change("company/leave.md", "an old model", 1)
    change("company/travel.md", "an old model", 2)
    change("company/other.md", "fake:1", 2)  # Another load, but the same number.
    change("company/leave.md", "fake:1", 1)
    change("company/travel.md", "fake:1", 0)

    assert [message.split()[0] for message in caplog.messages] == ["1", "2", "1", "0"]
    # Warnings, because Python shows nothing less important unless it is told to.
    assert {record.levelname for record in caplog.records} == {"WARNING"}
    for name in ("leave", "travel", "zebra", ".md"):
        assert name not in caplog.text.replace("live_index", "")


def test_nothing_is_written_while_it_is_off(path, caplog):
    fill(path, {"company/leave.md": ("general", "holiday rules", LEAVE)}, version="old")

    live = LiveIndex(path)
    live.get()

    assert live.without_vectors == 0
    assert caplog.messages == []


def wait_until(reached):
    """Wait for a background load. Each look also asks for one, as a question would."""
    deadline = time.monotonic() + 5
    while not reached() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert reached()


@pytest.mark.parametrize("change", ["withdrawn", "relabelled"])
def test_a_page_leaves_both_searches_while_serving(path, model, change):
    clock = Clock()
    live = LiveIndex(path, model=lambda: model, clock=clock)
    assert {first(live, "holiday"), first(live, VACATION)} == {"company/leave.md#000"}

    if change == "withdrawn":
        remove(path, "company/leave.md")
    else:
        # A label that does not fit the page's path: nobody may see the page.
        fill(path, {"company/leave.md": ("finance", "holiday rules", LEAVE)})
    clock.now += RETRY_PAUSE
    wait_until(lambda: "company/leave.md#000" not in live.get()[1])

    for question in ("holiday", VACATION):
        assert ids(live, question) == {"company/travel.md#000"}
        assert "company/leave.md#000" not in ids(live, question, frozenset({"finance"}))


def test_a_damaged_vector_is_never_served(path, model):
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("UPDATE chunks SET vector = x'00' WHERE document_id = 'company/leave.md'")

    with pytest.raises(IndexUnavailable) as caught:
        LiveIndex(path, model=lambda: model).get()

    assert "leave" not in str(caught.value)


# ---------- Starting the service ----------


def test_the_service_searches_by_meaning_when_it_is_on(path, switched_on, monkeypatch):
    as_role(monkeypatch, "hr")
    language_model = LanguageModel()

    with TestClient(create_app(db_path=str(path), client_factory=language_model)) as client:
        assert client.get("/health").json() == {"status": "ok"}
        assert ask(client, VACATION).status_code == 200
        assert ask(client, LANDING).status_code == 200

    # Without the vectors no page shares a word with it, and the model is not asked at all.
    assert "holiday rules" in language_model.prompts[0]
    # Loading takes seconds, so once at the start and not for each question.
    assert len(switched_on) == 1


def make_outdated(path, state):
    if state == "one page without vectors":
        page = Chunk("company/new-zebra.md#000", "company/new-zebra.md", "general", "news")
        with closing(ChunkStore(str(path), vectors=True)) as store:
            store.replace_document("company/new-zebra.md", [page], checksum="c")
    elif state == "vectors of another model":
        fill(path, {"company/leave.md": ("general", "holiday rules", LEAVE)}, version="old")
    else:  # A database from before the setting was switched on.
        path.unlink()
        with closing(ChunkStore(str(path))) as store:
            page = Chunk("company/leave.md#000", "company/leave.md", "general", "holiday rules")
            store.replace_document("company/leave.md", [page], checksum="c")


OUTDATED = ["one page without vectors", "vectors of another model", "a database without vectors"]


@pytest.mark.parametrize("state", OUTDATED)
def test_missing_or_outdated_vectors_stop_the_start(path, switched_on, state, caplog):
    make_outdated(path, state)

    message = refusal(create_app(db_path=str(path)))

    # How many, and what to do, but no name: pages have names that not everyone may know.
    assert message.startswith("1 stored document ")
    assert "vectors" in message and "ingest" in message
    assert "zebra" not in message and "leave" not in message
    assert caplog.messages == []  # Said once, by the error.


def test_a_damaged_vector_stops_the_start(path, switched_on):
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("UPDATE chunks SET vector = x'00' WHERE document_id = 'company/leave.md'")

    message = refusal(create_app(db_path=str(path)))

    assert "leave" not in message
    # ingest alone does not repair it, so the message must not promise that.
    assert "damaged" in message and "delete" in message


# ---------- Questions ----------


def test_a_blocked_and_a_missing_page_get_the_same_reply(path, switched_on, monkeypatch):
    # engineer may read general pages, but not payroll.
    as_role(monkeypatch, "engineer")
    language_model = LanguageModel()

    with TestClient(create_app(db_path=str(path), client_factory=language_model)) as client:
        blocked, missing = ask(client, WAGES), ask(client, "nothing we have")

    # Both reach the model. If only one did, the time to answer would tell them apart.
    assert len(language_model.prompts) == 2
    for prompt in language_model.prompts:
        assert "holiday rules" in prompt
        assert "payroll" not in prompt and "salary" not in prompt
    assert (blocked.status_code, missing.status_code) == (200, 200)
    assert blocked.content == missing.content
    assert blocked.json()["found"] is False


def test_a_failed_question_gives_503_and_is_logged(path, switched_on, model, monkeypatch, tmp_path):
    as_role(monkeypatch, "hr")
    language_model = LanguageModel()

    def fail(_text):
        raise RuntimeError("zebra: cannot allocate memory")

    with TestClient(create_app(db_path=str(path), client_factory=language_model)) as client:
        with monkeypatch.context() as broken:
            broken.setattr(model, "embed", fail)
            # "holiday" would be found by its words. The answer must not hide the failure.
            failed = ask(client, "holiday")
        recovered = ask(client, "holiday")

    assert failed.status_code == 503
    assert failed.json() == {"detail": "service unavailable"}
    assert recovered.status_code == 200
    assert len(language_model.prompts) == 1  # Only the second question reached it.
    log = (tmp_path / "queries.jsonl").read_text(encoding="utf-8")
    assert "zebra" not in log
    states = [json.loads(line).get("status") for line in log.splitlines()]
    assert states.count("unavailable") == 1


# ---------- The ask command ----------


def test_the_ask_command_uses_the_same_search(path, switched_on, capsys):
    assert cli.main(["ask", "--role", "hr", "--db", str(path), VACATION]) == 0

    shown = capsys.readouterr().out
    assert shown.index("company/leave.md#000") < shown.index("company/travel.md#000")
    assert "payroll" not in shown


@pytest.mark.parametrize("state", OUTDATED)
def test_the_ask_command_stops_when_vectors_are_outdated(path, switched_on, capsys, state):
    make_outdated(path, state)

    assert cli.main(["ask", "--role", "hr", "--db", str(path), "holiday"]) == 1

    shown = capsys.readouterr()
    assert shown.out == ""
    assert "vectors" in shown.err and "ingest" in shown.err
    assert "new-zebra" not in shown.err and "leave" not in shown.err


def test_the_ask_command_reports_a_damaged_vector(path, switched_on, capsys):
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("UPDATE chunks SET vector = x'00' WHERE document_id = 'company/leave.md'")

    assert cli.main(["ask", "--role", "engineer", "--db", str(path), "holiday"]) == 1

    shown = capsys.readouterr()
    assert shown.out == ""
    # ingest does not repair this, so the message says what does. No name: see above.
    assert "damaged" in shown.err and "delete" in shown.err
    assert "leave" not in shown.err


def test_the_ask_command_reports_a_failed_question(path, switched_on, model, monkeypatch, capsys):
    def fail(_text):
        raise RuntimeError("zebra: cannot allocate memory")

    monkeypatch.setattr(model, "embed", fail)

    assert cli.main(["ask", "--role", "hr", "--db", str(path), "holiday"]) == 1

    shown = capsys.readouterr()
    assert shown.out == ""
    assert "RuntimeError" in shown.err and "zebra:" not in shown.err


def test_the_service_and_the_index_use_the_hybrid_search(path, model):
    assert type(LiveIndex(path, model=lambda: model).get()[0]) is HybridIndex
