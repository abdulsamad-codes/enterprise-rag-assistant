import json
from collections.abc import Iterable
from dataclasses import dataclass

# The words the prompt tells the model to use when it has no answer. Imported rather
# than repeated, so rewording the prompt cannot leave this check behind.
from src.generation.prompt import REFUSAL

# One reply for every refusal, so a blocked document and a missing one look identical
# to the user (design 4.4, FR-12).
NOT_FOUND = "not found"


@dataclass(frozen=True)
class Answer:
    text: str
    # Ids the answer may be shown with, in the order the model gave them.
    citations: tuple[str, ...]
    found: bool
    # Ids the model returned that were never supplied to it. Kept for the query log
    # (FR-08), which records the event rather than hiding it.
    dropped: tuple[str, ...]
    # What the call cost, for the query log (FR-08) and the cost figure (NFR-04).
    # check_reply never sets these: it reads a reply and knows nothing about the call
    # that produced it, so they default to None and answer_question fills them in.
    # None means no count is known, which a refusal built without any call also means.
    prompt_tokens: int | None = None
    completion_tokens: int | None = None


def _not_found(dropped: tuple[str, ...] = ()) -> Answer:
    return Answer(text=NOT_FOUND, citations=(), found=False, dropped=dropped)


def _strip_code_fence(reply: str) -> str:
    text = reply.strip()
    # Models commonly wrap JSON in ```json ... ```. The content inside is still one
    # unambiguous object, so the fence is removed rather than treated as a broken reply.
    if text.startswith("```"):
        lines = text.splitlines()
        # Drop the opening fence line (which may carry a language tag) ...
        lines = lines[1:]
        # ... and the closing fence, when the model actually wrote one.
        if lines and lines[-1].strip().startswith("```"):
            lines = lines[:-1]
        return "\n".join(lines)
    return text


def _is_refusal(answer: str) -> bool:
    """Is this answer the model saying it has nothing, rather than an answer?"""
    # The whole answer must be the refusal. A sentence that merely contains the words
    # is a real answer, and suppressing it would swap a fail-open path for a fail-closed
    # one. Case and a trailing stop are forgiven: models reformat their own instructions.
    return answer.strip().casefold().rstrip(".!") == REFUSAL


def check_reply(reply: str, supplied_ids: Iterable[str]) -> Answer:
    """Read the model's reply and keep only citations it was actually given.

    The model is never asked again (design 4.8): a reply that cannot be read, or that
    keeps no valid citation, becomes "not found".
    """
    allowed = set(supplied_ids)

    try:
        data = json.loads(_strip_code_fence(reply))
    except (json.JSONDecodeError, ValueError):
        # Fail closed: an unreadable reply carries no verified citation.
        return _not_found()

    # A list or a bare string is not the agreed shape, so nothing can be trusted from it.
    if not isinstance(data, dict):
        return _not_found()

    answer, citations = data.get("answer"), data.get("citations")
    # Both keys must be present and of the agreed type before anything is compared.
    if not isinstance(answer, str) or not isinstance(citations, list):
        return _not_found()

    # A non-text id cannot match a chunk id; comparing it would quietly drop it instead.
    if any(not isinstance(citation, str) for citation in citations):
        return _not_found()

    kept: list[str] = []
    dropped: list[str] = []
    for citation in citations:
        if citation not in allowed:
            # Invented or restricted ids are removed and recorded, never shown.
            dropped.append(citation)
        elif citation not in kept:
            # First mention wins, so the model's own ordering survives deduplication.
            kept.append(citation)

    # No surviving citation means no source, and an answer without a source is not shown.
    if not kept:
        return _not_found(tuple(dropped))

    # The citations survived; the answer itself still has to say something. An empty
    # answer prints a blank line under a citation, and the refusal is the model stating
    # it has no answer at all. Either one, shown because its citations happened to be
    # valid, is this layer's one fail-open path (roadmap item 9).
    if not answer.strip() or _is_refusal(answer):
        return _not_found(tuple(dropped))

    return Answer(
        text=answer,
        citations=tuple(kept),
        found=True,
        dropped=tuple(dropped),
    )
