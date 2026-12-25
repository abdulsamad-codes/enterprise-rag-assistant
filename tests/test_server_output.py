"""What the running service tells its administrator in its own output, and what it never says.

The output is not the audit log. Whoever runs the server reads it, and that person may not be
allowed to know what the pages are called or what people ask.
"""

import logging

import pytest
from fastapi.testclient import TestClient

from src.api.app import create_app
from src.generation.question_service import QuestionService
from src.retrieval.live_index import MAX_STALE, IndexUnavailable, LiveIndex
from tests.test_api import UnavailableProvider, auth, login  # noqa: F401
from tests.test_live_index import Clock, path, put, remove  # noqa: F401


def numbers(caplog):
    return [message.split()[0] for message in caplog.messages]


# ---------- Outdated labels ----------


def test_the_number_of_outdated_labels_is_written_when_it_changes(path, caplog):  # noqa: F811
    clock = Clock()
    live = LiveIndex(path, clock=clock)

    def load():
        clock.now += MAX_STALE  # Old enough that this request loads the store itself.
        live.get()
        return live.mislabelled

    live.get()
    assert caplog.messages == []

    put(path, "finance/zebra.md", "zebra text")  # Labelled general, but the path says finance.
    assert load() == 1
    put(path, "finance/yak.md", "zebra text")
    assert load() == 2
    put(path, "company/c.md", "zebra text")  # Another load, but the same number.
    assert load() == 2
    remove(path, "finance/yak.md")
    assert load() == 1
    remove(path, "finance/zebra.md")
    assert load() == 0

    assert numbers(caplog) == ["1", "2", "1", "0"]
    assert all("label" in message and "ingest" in message for message in caplog.messages)
    # Python shows nothing below a warning unless somebody sets it up.
    assert {record.levelno for record in caplog.records} == {logging.WARNING}
    for private in ("zebra", "yak", "finance", "general", ".md", str(path)):
        assert private not in "".join(caplog.messages)


def test_it_is_written_even_if_no_page_is_left(path, caplog):  # noqa: F811
    clock = Clock()
    live = LiveIndex(path, clock=clock)
    live.get()
    for name in ("company/a.md", "company/b.md"):
        put(path, name, "holiday policy", department="finance")
    clock.now += MAX_STALE

    # The load fails, because nothing may be shown. That is when the reason matters most.
    for _ in range(2):
        with pytest.raises(IndexUnavailable):
            live.get()
        clock.now += MAX_STALE

    assert numbers(caplog) == ["2"]


def test_the_first_load_writes_nothing(path, caplog):  # noqa: F811
    # The service refuses to start then, and that error already gives the number.
    put(path, "finance/zebra.md", "zebra text")
    live = LiveIndex(path)
    live.get()

    assert live.mislabelled == 1
    assert caplog.messages == []


# ---------- Failed searches ----------


@pytest.fixture
def ask(path, auth, monkeypatch, tmp_path):  # noqa: F811
    monkeypatch.setenv("QUERY_LOG_PATH", str(tmp_path / "queries.jsonl"))
    clock = Clock()
    app = create_app(
        db_path=str(path), client_factory=UnavailableProvider, auth=auth, clock=clock
    )
    client = TestClient(app)  # Not started: these tests are about questions only.
    headers = login(client, "alice")

    def send(question="secret zebra question"):
        return client.post("/ask", json={"question": question}, headers=headers)

    send.clock = clock
    return send


class ZebraError(RuntimeError):
    pass


def test_a_failed_search_writes_the_type_of_the_error_only(ask, monkeypatch, caplog):
    def fail(*_args, **_kwargs):
        raise ZebraError("private text of company/a.md")

    monkeypatch.setattr(QuestionService, "search", fail)

    assert ask().status_code == 503

    [record] = [record for record in caplog.records if record.name.startswith("src.")]
    assert "ZebraError" in record.getMessage()
    assert record.levelno >= logging.WARNING
    # A traceback would quote the message, and so would the arguments of the record.
    assert record.exc_info is None and record.stack_info is None
    for private in ("private", "company", "secret", "question", "alice"):
        assert private not in caplog.text.replace("questions.py", "").replace("api.questions", "")


def test_a_search_without_a_readable_store_names_the_cause(ask, path, caplog):  # noqa: F811
    path.unlink()

    assert ask().status_code == 503

    # Not "HTTPException", which is only how the failure travels to the caller.
    [message] = [r.getMessage() for r in caplog.records if r.name.startswith("src.")]
    assert "IndexUnavailable" in message
    assert "HTTPException" not in message
    assert str(path) not in caplog.text and "secret" not in caplog.text


def test_a_search_that_works_writes_nothing(ask, caplog):
    assert ask("nothing matches this").json()["found"] is False

    assert [r for r in caplog.records if r.name.startswith("src.")] == []
