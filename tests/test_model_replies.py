"""What the service does with a model's reply, whichever provider sent it.

A reply that never finished is a failure of the provider, not "not found". A finished reply
that cannot be read is "not found" and never crashes anything. The model says in a field of
its own whether it could answer, so no sentence has to be recognised in any language.
"""

import json

import pytest
from fastapi.testclient import TestClient

from src import cli
from src.api.app import create_app
from src.api.auth import TokenAuth
from src.api.limits import UNREPORTED_TOKENS, Limits
from src.core.chunk_store import ChunkStore
from src.generation.answer import Completion, answer_question
from src.generation.citations import NOT_FOUND, check_reply
from src.generation.prompt import DOCUMENTS_END, build_prompt
from src.generation.provider import ProviderError
from src.ingestion.chunking import Chunk
from tests.hashes import hashed
from tests.replies import model_reply

SECRET = "test-only-signing-secret-at-least-32-bytes"
PAGE = Chunk("company/a.md#000", "company/a.md", "general", "holiday form")
IDS = (PAGE.chunk_id,)
NOTHING_FOUND = {"answer": "not found", "citations": [], "sources": [], "found": False}
# "The documents do not hold this answer", in Urdu.
URDU_REFUSAL = "دستاویزات میں اس کا جواب موجود نہیں ہے۔"
DEEP = 100_000


def reply(**changes):
    return model_reply(*IDS, **changes)


class Model:
    """Any provider. It makes its Completion inside generate(), like a real one."""

    def __init__(self, text, prompt_tokens=4000, completion_tokens=900, **more):
        self._fields = (text, prompt_tokens, completion_tokens)
        self._more = more
        self.calls = 0

    def generate(self, _prompt):
        self.calls += 1
        return Completion(*self._fields, **self._more)


class DeadModel:
    def generate(self, _prompt):
        raise RuntimeError("no connection")


# Replies that never finished. The first looks complete, so only the provider's word shows it.
UNFINISHED = {
    "cut off, but readable": lambda **tokens: Model(reply(), finished=False, **tokens),
    "cut off in the middle": lambda **tokens: Model(reply()[:20], finished=False, **tokens),
    "empty": lambda **tokens: Model("", **tokens),
    "only spaces": lambda **tokens: Model(" \n", **tokens),
}
unfinished = pytest.mark.parametrize("model", UNFINISHED.values(), ids=UNFINISHED.keys())

# Finished replies that nobody can read. All are valid text for the provider to send.
UNREADABLE = {
    "opened many times": "[" * DEEP,
    "nested deeply": "[" * DEEP + "]" * DEEP,
    "nested deeply in a field": reply(citations=...)[:-1] + ', "citations": ' + "[" * DEEP
    + "]" * DEEP + "}",
    "nested deeply in an extra field": reply()[:-1] + ', "x": ' + '{"x":' * DEEP + "1"
    + "}" * DEEP + "}",
    "half a character": reply(answer="Use \ud800 the form."),
    "the other half": reply(answer="\udfff"),
}
unreadable = pytest.mark.parametrize("text", UNREADABLE.values(), ids=UNREADABLE.keys())


@pytest.fixture
def log(tmp_path, monkeypatch):
    path = tmp_path / "queries.jsonl"
    monkeypatch.setenv("QUERY_LOG_PATH", str(path))
    monkeypatch.delenv("QUERY_LOG_CONTENT", raising=False)
    return path


def ask(model, times=1, **limits):
    """Ask the service the same question a few times and return its replies."""
    app = create_app(
        chunks=[PAGE],
        auth=TokenAuth(SECRET, {"alice": (hashed("test-password"), "new_hire")}),
        client_factory=lambda: model,
        limits=Limits(**limits),
    )
    # Like a real server: a crash becomes an answer with status 500, not an error here.
    with TestClient(app, raise_server_exceptions=False) as client:
        token = client.post(
            "/auth/login", json={"username": "alice", "password": "test-password"}
        ).json()["token"]
        headers = {"Authorization": f"Bearer {token}"}
        return [client.post("/ask", json={"question": "holiday"}, headers=headers)
                for _ in range(times)]


def last_event(log):
    return json.loads(log.read_text(encoding="utf-8").splitlines()[-1])


def ask_on_the_command_line(model, tmp_path):
    store = ChunkStore(str(tmp_path / "chunks.db"))
    store.replace_document(PAGE.document_id, [PAGE])
    store.close()
    return cli.main(
        ["ask", "--role", "new_hire", "--db", str(tmp_path / "chunks.db"), "--answer", "holiday"],
        client_factory=lambda: model,
    )


# --- a reply that never finished ---


@unfinished
def test_an_unfinished_reply_is_a_provider_failure_that_knows_its_cost(model):
    with pytest.raises(ProviderError) as failure:
        answer_question("holiday", [PAGE], model())

    assert (failure.value.prompt_tokens, failure.value.completion_tokens) == (4000, 900)
    # The text came from the model, and documents can steer it, so it stays out of errors.
    assert "form" not in str(failure.value)


@unfinished
def test_an_unfinished_reply_is_reported_as_unavailable(model, log):
    [response] = ask(model())

    assert (response.status_code, response.json()) == (503, {"detail": "service unavailable"})


@unfinished
def test_an_unfinished_reply_is_logged_with_its_cost(model, log):
    ask(model())

    event = last_event(log)
    assert event["status"] == "unavailable"
    assert (event["prompt_tokens"], event["completion_tokens"]) == (4000, 900)


@unfinished
def test_an_unfinished_reply_counts_towards_the_daily_limit(model, log):
    first, second = ask(model(), times=2, tokens_per_day_per_user=4900)

    assert (first.status_code, second.status_code) == (503, 429)


def test_an_unfinished_reply_without_a_count_is_charged_like_any_other(log):
    model = UNFINISHED["empty"](prompt_tokens=None, completion_tokens=None)

    first, second = ask(model, times=2, tokens_per_day_per_user=UNREPORTED_TOKENS)

    assert (first.status_code, second.status_code) == (503, 429)
    # Unknown is not zero (NFR-04), so the log does not invent a number.
    assert last_event(log)["prompt_tokens"] is None


def test_a_call_that_got_no_reply_is_still_not_charged(log):
    responses = ask(DeadModel(), times=2, tokens_per_day_per_user=1)

    assert [response.status_code for response in responses] == [503, 503]


@unfinished
def test_the_command_line_reports_an_unfinished_reply_as_a_failure(model, tmp_path, capsys):
    asked = model()
    code = ask_on_the_command_line(asked, tmp_path)

    shown = capsys.readouterr()
    assert (asked.calls, code, shown.out) == (1, 1, "")
    assert "the model provider failed" in shown.err


# --- a finished reply that cannot be read ---


@unreadable
def test_an_unreadable_reply_is_not_found_and_keeps_its_cost(text):
    answer = answer_question("holiday", [PAGE], Model(text))

    assert (answer.found, answer.text, answer.citations) == (False, NOT_FOUND, ())
    assert (answer.prompt_tokens, answer.completion_tokens) == (4000, 900)


@unreadable
def test_an_unreadable_reply_does_not_break_the_service(text, log):
    [response] = ask(Model(text))

    assert (response.status_code, response.json()) == (200, NOTHING_FOUND)
    event = last_event(log)
    assert (event["status"], event["prompt_tokens"]) == ("not_found", 4000)


@unreadable
def test_an_unreadable_reply_does_not_break_the_command_line(text, tmp_path, capsys):
    model = Model(text)

    assert ask_on_the_command_line(model, tmp_path) == 0
    # Asked once, so "not found" comes from the reply and not from an empty search.
    assert (model.calls, capsys.readouterr().out.strip()) == (1, NOT_FOUND)


def test_a_broken_character_in_an_invented_id_does_not_harm_a_good_answer(log):
    [response] = ask(Model(reply(citations=["\ud800.md#000", *IDS])))

    assert response.json()["citations"] == list(IDS)
    assert last_event(log)["status"] == "found"


def test_characters_written_as_two_halves_are_still_an_answer():
    # JSON writes an emoji as two codes. Together they are one good character.
    text = reply(answer="Done 😀")
    assert "\\ud83d\\ude00" in text

    assert check_reply(text, IDS).text == "Done 😀"


# --- the model says whether it could answer ---


@pytest.mark.parametrize("text", [
    URDU_REFUSAL, "I don't know.", "The documents do not say.", "Use the form.",
])
def test_a_model_that_says_it_could_not_answer_is_believed(text):
    # Even with a valid citation and whatever the text says.
    assert check_reply(reply(answered=False, answer=text), IDS).found is False


@pytest.mark.parametrize("value", [..., None, 1, "true", "yes", [True], {}], ids=repr)
def test_only_a_plain_true_counts_as_answered(value):
    # ... leaves the field out. In Python 1 == True, so the check must look at the type.
    assert check_reply(reply(answered=value), IDS).found is False


@pytest.mark.parametrize("text", ["insufficient context", "Insufficient context.", URDU_REFUSAL])
def test_the_words_of_an_answer_are_not_judged(text):
    # The field decides, so no sentence is special in any language.
    answer = check_reply(reply(answer=text), IDS)

    assert (answer.found, answer.text) == (True, text)


def test_saying_yes_does_not_replace_a_citation():
    assert check_reply(reply(citations=[]), IDS).found is False
    assert check_reply(reply(citations=["finance/secret.md#000"]), IDS).found is False


def test_ids_removed_from_a_refusal_are_still_recorded():
    answer = check_reply(reply(answered=False, citations=["finance/secret.md#000", *IDS]), IDS)

    assert answer.dropped == ("finance/secret.md#000",)


def test_a_refusal_in_urdu_looks_like_every_other_not_found(log):
    [response] = ask(Model(reply(answered=False, answer=URDU_REFUSAL)))

    assert (response.status_code, response.json()) == (200, NOTHING_FOUND)


def test_the_prompt_asks_for_the_field_after_the_documents():
    task = build_prompt("holiday", [PAGE]).split(DOCUMENTS_END)[1]

    assert '"answered": true' in task
    assert '"answered": false' in task
    # A sentence to repeat would bring back the need to recognise it.
    assert "insufficient context" not in task
