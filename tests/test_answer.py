import pytest

from src.generation.answer import Completion, answer_question
from src.generation.citations import NOT_FOUND
from src.generation.prompt import build_prompt
from src.ingestion.chunking import Chunk


class FakeClient:
    """Stands in for the Groq client: no key, no network, and it records what it saw."""

    def __init__(
        self, reply="", error=None, prompt_tokens=None, completion_tokens=None
    ):
        self.reply = reply
        self.error = error
        self.prompt_tokens = prompt_tokens
        self.completion_tokens = completion_tokens
        # Every prompt it was given, so a test can assert the call count and the text.
        self.prompts = []

    def generate(self, prompt):
        self.prompts.append(prompt)
        if self.error is not None:
            raise self.error
        return Completion(
            text=self.reply,
            prompt_tokens=self.prompt_tokens,
            completion_tokens=self.completion_tokens,
        )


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


# --- Roadmap item 12: the token counts must reach the caller that logs them -------


def test_the_token_counts_reach_the_answer():
    # FR-08 logs the token count; it can only log what answer_question hands back.
    client = FakeClient(
        reply='{"answer": "Ask your manager.", "citations": ["people-group/leave.md#000"]}',
        prompt_tokens=1200,
        completion_tokens=64,
    )

    result = answer_question("How do I request leave?", CHUNKS, client)

    assert result.found is True
    assert result.prompt_tokens == 1200
    assert result.completion_tokens == 64


def test_a_refused_answer_still_reports_what_it_cost():
    # The citation was never supplied, so the answer is dropped. The tokens were still
    # spent, and a query log that omitted them would understate the bill (NFR-04).
    client = FakeClient(
        reply='{"answer": "Ask your manager.", "citations": ["finance/secret.md#000"]}',
        prompt_tokens=1200,
        completion_tokens=64,
    )

    result = answer_question("How do I request leave?", CHUNKS, client)

    assert result.found is False
    assert result.text == NOT_FOUND
    assert result.prompt_tokens == 1200
    assert result.completion_tokens == 64


def test_a_question_with_no_permitted_chunk_spends_nothing():
    # The model is never called, so there is no count to report. None says that;
    # zero would claim a call was made and cost nothing.
    client = FakeClient(reply="unused", prompt_tokens=1200, completion_tokens=64)

    result = answer_question("How do I request leave?", [], client)

    assert result.found is False
    assert client.prompts == []
    assert result.prompt_tokens is None
    assert result.completion_tokens is None


def test_a_provider_that_reports_no_counts_leaves_them_unset():
    client = FakeClient(
        reply='{"answer": "Ask your manager.", "citations": ["people-group/leave.md#000"]}'
    )

    result = answer_question("How do I request leave?", CHUNKS, client)

    assert result.found is True
    assert result.prompt_tokens is None
    assert result.completion_tokens is None
