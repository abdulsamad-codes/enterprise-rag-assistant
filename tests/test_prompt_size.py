"""One huge page cannot break the questions that find it.

A passage over its own limit is left out. Then the lowest-ranked passages are left out until
the prompt fits. None is ever shortened, each one is recorded, and none can be cited. Sizes
are bytes of what is really sent: a token is never smaller than a byte, in any language.
"""

import json

import pytest
from fastapi.testclient import TestClient

from eval import run_evaluation as ev
from src import cli
from src.api.app import create_app
from src.api.auth import TokenAuth
from src.api.limits import Limits
from src.api.questions import MAX_QUESTION_LENGTH
from src.core.chunk_store import ChunkStore
from src.generation import prompt as prompts
from src.generation.answer import Completion, answer_question
from src.generation.citations import NOT_FOUND
from src.ingestion.chunking import Chunk
from tests.hashes import hashed
from tests.replies import model_reply

NOTHING_FOUND = {"answer": NOT_FOUND, "citations": [], "sources": [], "found": False}


def page(number, text, title=None):
    return Chunk(f"company/p{number}.md#000", f"company/p{number}.md", "general", text, title)


def ids(*chunks):
    return tuple(chunk.chunk_id for chunk in chunks)


class Model:
    """Cites every ID it is told to, whether it was given that passage or not."""

    def __init__(self, *cited):
        self._cited = cited
        self.prompts = []

    def generate(self, prompt):
        self.prompts.append(prompt)
        return Completion(model_reply(*self._cited), 100, 10)

    @property
    def documents(self):
        [prompt] = self.prompts
        return tuple(document["id"] for document in ev.read_prompt(prompt).documents)


def huge(number=0, **fields):
    return page(number, "holiday " + "x" * prompts.MAX_PASSAGE_BYTES, **fields)


SMALL = page(1, "The holiday form is on the wall.")


# --- one passage ---


@pytest.mark.parametrize("too_big", [
    lambda: huge(),
    # Copied onto every passage of its page, so a long title is as bad as a long text.
    lambda: page(0, "holiday", title="t" * prompts.MAX_PASSAGE_BYTES),
    # Two bytes for each letter, so half as many letters are too many.
    lambda: page(0, "\u0686" * (prompts.MAX_PASSAGE_BYTES // 2)),
    # Each one is sent as a code of six bytes.
    lambda: page(0, "<" * (prompts.MAX_PASSAGE_BYTES // 6 + 1)),
], ids=["text", "title", "Urdu", "written as codes"])
def test_a_passage_that_is_too_big_is_left_out_and_the_rest_is_used(too_big):
    chunk, last = too_big(), page(2, "Ask HR about a holiday.")
    model = Model(SMALL.chunk_id)

    answer = answer_question("holiday", [chunk, SMALL, last], model)

    # The best match is the one that is too big. The others keep their order.
    assert model.documents == ids(SMALL, last)
    assert (answer.found, answer.left_out) == (True, ids(chunk))


def test_a_passage_of_exactly_the_limit_is_sent_whole():
    empty = len(json.dumps({"id": SMALL.chunk_id, "text": ""}))
    fits = page(1, "x" * (prompts.MAX_PASSAGE_BYTES - empty))
    over = page(1, fits.text + "x")

    model = Model(fits.chunk_id)
    answer = answer_question("holiday", [fits], model)
    assert answer.left_out == ()
    assert ev.read_prompt(model.prompts[0]).documents[0]["text"] == fits.text

    assert answer_question("holiday", [over], Model()).left_out == ids(over)


# --- the whole prompt ---


def test_the_lowest_ranked_passages_are_left_out_first():
    size = prompts.MAX_PROMPT_BYTES // 5
    # Five would fill the prompt without its fixed words, so only four fit.
    chunks = [page(number, "x" * size) for number in range(10)]
    model = Model(chunks[0].chunk_id)

    answer = answer_question("holiday", chunks, model)

    assert model.documents == ids(*chunks[:4])
    assert answer.left_out == ids(*chunks[4:])
    assert len(model.prompts[0].encode()) <= prompts.MAX_PROMPT_BYTES


def test_a_smaller_passage_does_not_overtake_a_better_one():
    size = prompts.MAX_PROMPT_BYTES // 5
    chunks = [page(number, "x" * size) for number in range(5)] + [page(9, "short")]
    model = Model(chunks[0].chunk_id)

    # The short one would still fit, but it is the worst match, so it goes first.
    assert answer_question("holiday", chunks, model).left_out == ids(*chunks[4:])


@pytest.mark.parametrize("letter", ["x", "\U0001f600", "<", "\x01"], ids=ascii)
def test_the_best_passage_always_fits_with_the_longest_question(letter):
    empty = len(json.dumps({"id": SMALL.chunk_id, "text": ""}))
    best = page(1, "x" * (prompts.MAX_PASSAGE_BYTES - empty))
    model = Model(best.chunk_id)

    answer = answer_question(letter * MAX_QUESTION_LENGTH, [best], model)

    assert (answer.found, answer.left_out) == (True, ())
    assert len(model.prompts[0].encode()) <= prompts.MAX_PROMPT_BYTES


def test_ten_ordinary_passages_all_fit():
    # About 300 words each. The chunking aims at that size, and search returns ten.
    chunks = [page(number, "leave form " * 150) for number in range(10)]

    assert answer_question("holiday", chunks, Model(chunks[9].chunk_id)).left_out == ()


# "Staff ask the head of their department for annual leave in writing at least two weeks
# before, and arrange the journey only after it has been approved."
URDU = (
    "ملازمین سالانہ چھٹی کے لیے کم از کم دو ہفتے پہلے اپنے شعبے کے سربراہ کو تحریری درخواست "
    "دیں گے اور منظوری ملنے کے بعد ہی سفر کا انتظام کریں گے۔ "
)


def test_ten_ordinary_urdu_passages_all_fit():
    # Urdu needs about two bytes for each letter. Its readers must not lose passages that
    # readers of English keep.
    text = " ".join((URDU * 10).split()[:300])
    assert len(text.split()) == 300
    chunks = [page(number, text, title="سالانہ چھٹی کے قواعد") for number in range(10)]
    model = Model(chunks[9].chunk_id)

    answer = answer_question("سالانہ چھٹی کی درخواست کیسے دیں؟", chunks, model)

    assert (answer.found, answer.left_out) == (True, ())
    assert model.documents == ids(*chunks)


def test_the_ten_largest_passages_measured_in_real_urdu_files_fit():
    # Ten passages from the PDF files of a central bank reached 28,039 bytes together.
    letters = 28_039 // 10 // 2 + 1
    chunks = [page(number, "چ" * letters, title="سالانہ چھٹی کے قواعد") for number in range(10)]

    assert answer_question("چھٹی", chunks, Model(chunks[9].chunk_id)).left_out == ()


def test_the_limits_suit_the_model():
    # Even at the worst case of one token for each byte, prompt and reply fit the 131,072
    # tokens that the model can take.
    assert prompts.MAX_PASSAGE_BYTES < prompts.MAX_PROMPT_BYTES <= 100_000


# --- a passage that was left out ---


def test_a_passage_that_was_left_out_cannot_be_cited():
    left_out = huge()

    answer = answer_question("holiday", [left_out, SMALL], Model(*ids(left_out, SMALL)))
    assert (answer.citations, answer.dropped) == (ids(SMALL), ids(left_out))

    only = answer_question("holiday", [left_out, SMALL], Model(left_out.chunk_id))
    assert (only.found, only.citations, only.left_out) == (False, (), ids(left_out))


def test_when_nothing_fits_the_model_is_not_called():
    model = Model()

    answer = answer_question("holiday", [huge(0), huge(1)], model)

    assert model.prompts == []
    assert (answer.found, answer.text) == (False, NOT_FOUND)
    assert answer.left_out == ids(huge(0), huge(1))
    # Known to be zero, because nothing was asked. None would mean that nobody knows.
    assert (answer.prompt_tokens, answer.completion_tokens) == (0, 0)


# --- the service and the command line ---


def ask(model, chunks, times=1, **limits):
    app = create_app(
        chunks=chunks,
        auth=TokenAuth("s" * 32, {"alice": (hashed("test-password"), "new_hire")}),
        client_factory=lambda: model,
        limits=Limits(**limits),
    )
    with TestClient(app, raise_server_exceptions=False) as client:
        token = client.post(
            "/auth/login", json={"username": "alice", "password": "test-password"}
        ).json()["token"]
        headers = {"Authorization": f"Bearer {token}"}
        return [client.post("/ask", json={"question": "holiday"}, headers=headers)
                for _ in range(times)]


@pytest.fixture
def log(tmp_path, monkeypatch):
    path = tmp_path / "queries.jsonl"
    monkeypatch.setenv("QUERY_LOG_PATH", str(path))
    monkeypatch.delenv("QUERY_LOG_CONTENT", raising=False)
    return lambda: json.loads(path.read_text(encoding="utf-8").splitlines()[-1])


def test_the_log_names_each_passage_that_was_left_out(log):
    [response] = ask(Model(SMALL.chunk_id), [huge(), SMALL])

    assert (response.status_code, response.json()["citations"]) == (200, [SMALL.chunk_id])
    assert log()["left_out"] == [huge().chunk_id]


def test_an_ordinary_question_leaves_nothing_out(log):
    ask(Model(SMALL.chunk_id), [SMALL])

    assert log()["left_out"] == []


def test_when_nothing_fits_the_service_says_not_found_and_charges_nothing(log):
    # A second question is refused if the first one was counted.
    responses = ask(Model(), [huge()], times=2, tokens_per_day_per_user=1)

    # The same reply as for a blocked or a missing page (design rule 4).
    assert [(r.status_code, r.json()) for r in responses] == [(200, NOTHING_FOUND)] * 2
    event = log()
    assert (event["status"], event["left_out"]) == ("not_found", [huge().chunk_id])


def test_the_command_line_says_that_a_passage_was_left_out(tmp_path, capsys):
    store = ChunkStore(str(tmp_path / "chunks.db"))
    for chunk in (huge(), SMALL):
        store.replace_document(chunk.document_id, [chunk])
    store.close()

    code = cli.main(
        ["ask", "--role", "new_hire", "--db", str(tmp_path / "chunks.db"), "--answer", "holiday"],
        client_factory=lambda: Model(SMALL.chunk_id),
    )

    shown = capsys.readouterr()
    assert code == 0 and "Use the form." in shown.out
    # On the error stream, so a program that reads the answer does not take it for one.
    assert "left out" in shown.err and huge().chunk_id in shown.err


# --- the evaluation ---


def test_the_evaluation_accepts_a_page_that_was_left_out_for_its_size():
    by_id = {chunk.chunk_id: chunk for chunk in (huge(), SMALL)}

    class Index:
        def search(self, _question, _departments, k):
            return [(chunk_id, 1.0) for chunk_id in by_id]

    asked = ev.ask("holiday", "new_hire", Index(), by_id, Model(SMALL.chunk_id))

    assert ev.LeakCheck(by_id.values()).leaks("q", "new_hire", asked) is None
    assert ev.forged_parts(asked.prompt, "holiday", list(by_id.values())) == []


def test_the_evaluation_still_stops_when_a_page_is_missing_for_another_reason():
    by_id = {chunk.chunk_id: chunk for chunk in (SMALL, page(2, "Ask HR."))}

    class Index:
        def search(self, _question, _departments, k):
            return [(chunk_id, 1.0) for chunk_id in by_id]

    asked = ev.ask("holiday", "new_hire", Index(), by_id, Model(SMALL.chunk_id))
    line = next(row for row in asked.prompt.split("\n") if "Ask HR." in row)
    broken = ev.Asked(asked.retrieved, asked.prompt.replace(line + "\n", ""), asked.answer)

    with pytest.raises(ev.RunStopped):
        ev.LeakCheck(by_id.values()).leaks("q", "new_hire", broken)
