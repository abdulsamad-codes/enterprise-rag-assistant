import pytest

from src.generation.answer import answer_question
from src.generation.citations import NOT_FOUND
from src.generation.prompt import build_prompt
from src.ingestion.chunking import Chunk


class FakeClient:
    """Stands in for the Groq client: no key, no network, and it records what it saw."""

    def __init__(self, reply="", error=None):
        self.reply = reply
        self.error = error
        # Every prompt it was given, so a test can assert the call count and the text.
        self.prompts = []

    def generate(self, prompt):
        self.prompts.append(prompt)
        if self.error is not None:
            raise self.error
        return self.reply


CHUNKS = [
    Chunk(
        chunk_id="people-group/leave.md#000",
        document_id="people-group/leave.md",
        department="people",
        text="Request leave in the HR system.",
        title="Leave",
    ),
    Chunk(
        chunk_id="people-group/leave.md#001",
        document_id="people-group/leave.md",
        department="people",
        text="Managers approve leave within five days.",
        title="Leave",
    ),
]


def _reply(answer, citations):
    import json

    return json.dumps({"answer": answer, "citations": citations})


def test_the_model_is_sent_exactly_the_built_prompt():
    # The chunks reach the model only through the prompt, so this is what proves
    # the retrieved text and its ids were actually supplied.
    client = FakeClient(_reply("Use the HR system.", ["people-group/leave.md#000"]))

    answer_question("How do I request leave?", CHUNKS, client)

    assert client.prompts == [build_prompt("How do I request leave?", CHUNKS)]


def test_a_valid_reply_becomes_a_found_answer_with_its_citations():
    client = FakeClient(_reply("Use the HR system.", ["people-group/leave.md#000"]))

    answer = answer_question("How do I request leave?", CHUNKS, client)

    assert answer.found is True
    assert answer.text == "Use the HR system."
    assert answer.citations == ("people-group/leave.md#000",)


def test_no_chunks_means_not_found_and_the_model_is_never_called():
    # Nothing could be cited, so calling the model could only produce an unsupported
    # answer. This is also the path a blocked document takes (design 4.4).
    client = FakeClient(_reply("Anything at all.", ["invented"]))

    answer = answer_question("How do I request leave?", [], client)

    assert answer.found is False
    assert answer.text == NOT_FOUND
    assert client.prompts == []


def test_an_invented_citation_is_dropped_and_recorded():
    client = FakeClient(_reply("Use the HR system.", ["made-up.md#000"]))

    answer = answer_question("How do I request leave?", CHUNKS, client)

    assert answer.found is False
    assert answer.text == NOT_FOUND
    assert answer.dropped == ("made-up.md#000",)


def test_an_unreadable_reply_becomes_not_found():
    client = FakeClient("I am afraid I cannot help with that.")

    answer = answer_question("How do I request leave?", CHUNKS, client)

    assert answer.found is False
    assert answer.text == NOT_FOUND


def test_the_model_is_called_once_even_when_its_reply_is_rejected():
    # Design rule 7: a rejected reply is never re-prompted.
    client = FakeClient(_reply("Use the HR system.", ["made-up.md#000"]))

    answer_question("How do I request leave?", CHUNKS, client)

    assert len(client.prompts) == 1


def test_a_client_failure_is_not_disguised_as_not_found():
    # "Not found" means the documents do not answer the question. An outage is a
    # different fact, and hiding it here would make it unreportable upstream.
    client = FakeClient(error=RuntimeError("provider unavailable"))

    with pytest.raises(RuntimeError):
        answer_question("How do I request leave?", CHUNKS, client)


def test_duplicate_chunk_ids_are_rejected_before_the_model_is_called():
    # Two chunks under one id would make a returned citation ambiguous. That is a
    # caller bug, so it is raised rather than turned into a quiet "not found".
    client = FakeClient(_reply("Use the HR system.", ["people-group/leave.md#000"]))

    with pytest.raises(ValueError):
        answer_question("How do I request leave?", [CHUNKS[0], CHUNKS[0]], client)

    assert client.prompts == []
