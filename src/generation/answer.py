from dataclasses import dataclass, replace
from typing import Protocol

from src.generation.citations import Answer, check_reply, _not_found
from src.generation.prompt import build_prompt
from src.ingestion.chunking import Chunk


@dataclass(frozen=True)
class Completion:
    """One reply from a provider: what it said, and what it cost to say it."""

    text: str
    # None means the provider did not report the count. That is not the same fact as a
    # reported zero, and only one of the two may be added into a cost (NFR-04), so the
    # distinction is kept rather than flattened to 0.
    prompt_tokens: int | None = None
    completion_tokens: int | None = None


class LLMClient(Protocol):
    """The only thing generation needs from a provider (design section 6).

    Keeping it this narrow is what lets the tests run with a fake client, and what
    will let the Groq client be swapped for another without touching this module.
    """

    def generate(self, prompt: str) -> Completion: ...


def answer_question(question: str, chunks: list[Chunk], client: LLMClient) -> Answer:
    """Answer one question from the chunks the asking role is allowed to see.

    The caller has already applied the access filter (design rule 1): every chunk here
    is permitted, and nothing else may reach the model.
    """
    # No permitted chunk means nothing could be cited, so the model is not called at
    # all. A blocked document and a missing one arrive here identically (design 4.4).
    if not chunks:
        return _not_found()

    # Raises on a duplicate chunk_id, before any call is made: an ambiguous id would
    # make a returned citation point at two different texts.
    prompt = build_prompt(question, chunks)

    # A provider failure is left to propagate. "Not found" states that the documents
    # do not answer the question; an outage is a different fact and is reported as one.
    completion = client.generate(prompt)

    # Only ids that were actually supplied survive, and the model is never re-prompted
    # (design rule 7, FR-13).
    answer = check_reply(completion.text, [chunk.chunk_id for chunk in chunks])

    # The call was paid for whether or not its answer survived the citation check, so
    # the counts are attached to the refusal too: a query log that dropped them would
    # understate the bill (FR-08, NFR-04). check_reply knows nothing about tokens, so
    # they are put on here rather than threaded through it.
    return replace(
        answer,
        prompt_tokens=completion.prompt_tokens,
        completion_tokens=completion.completion_tokens,
    )
