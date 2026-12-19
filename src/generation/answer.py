from typing import Protocol

from src.generation.citations import Answer, check_reply, _not_found
from src.generation.prompt import build_prompt
from src.ingestion.chunking import Chunk


class LLMClient(Protocol):
    """The only thing generation needs from a provider (design section 6).

    Keeping it this narrow is what lets the tests run with a fake client, and what
    will let the Groq client be swapped for another without touching this module.
    """

    def generate(self, prompt: str) -> str: ...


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
    reply = client.generate(prompt)

    # Only ids that were actually supplied survive, and the model is never re-prompted
    # (design rule 7, FR-13).
    return check_reply(reply, [chunk.chunk_id for chunk in chunks])
