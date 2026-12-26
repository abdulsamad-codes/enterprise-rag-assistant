import json
from collections.abc import Iterable
from dataclasses import dataclass

from src.generation.safe_text import can_be_seen, safe_answer

# One reply for every refusal, so a blocked document and a missing one look identical
# to the user (design 4.4, FR-12).
NOT_FOUND = "not found"

# The reply that check_reply reads, for providers that can enforce a form. The prompt
# describes the same one in words.
REPLY_SCHEMA = {
    "type": "object",
    "properties": {
        "answered": {"type": "boolean"},
        "answer": {"type": "string"},
        "citations": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["answered", "answer", "citations"],
    "additionalProperties": False,
}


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
    # Passages that search found but that were too large to send, for the query log. The
    # model never saw them, so they cannot be cited.
    left_out: tuple[str, ...] = ()


def _not_found(dropped: tuple[str, ...] = ()) -> Answer:
    return Answer(text=NOT_FOUND, citations=(), found=False, dropped=dropped)


def _is_fence(line: str) -> bool:
    return line.strip().startswith("```")


def _strip_code_fence(reply: str) -> str:
    text = reply.strip()
    lines = text.splitlines()

    # Models commonly wrap JSON in ```json ... ```. The content inside is still one
    # unambiguous object, so the fence is removed rather than treated as a broken reply.
    # The opening fence is found wherever it is, not only on the first line: a model
    # that writes "Here is the answer:" first is still giving us one object, and
    # refusing it would be a false refusal on a valid answer.
    opening = next((i for i, line in enumerate(lines) if _is_fence(line)), None)
    if opening is None:
        # No fence at all. Hand the reply back whole and let the JSON parse decide.
        # Hunting for an object inside prose would trade a fail-closed path for a
        # fail-open one, which is the opposite of what this module is for.
        return text

    # The block ends at the NEXT fence, not at the last line of the reply. Looking only
    # at the last line meant any closing remark after the block left the closing fence
    # in place, so the parse failed and a cited answer was reported as "not found".
    closing = next((i for i in range(opening + 1, len(lines)) if _is_fence(lines[i])), None)
    if closing is None:
        # No closing fence. Keep everything after the opening one and let the JSON parse
        # decide: if the whole remainder parses, the object arrived complete and only a
        # decorative fence is missing, so refusing it would be another false refusal. A
        # genuinely truncated object still fails to parse and still returns "not found".
        return "\n".join(lines[opening + 1:])

    # Only the first block. The prompt asks for one object, so a second block is the
    # model contradicting itself; letting it win would overwrite an answer already given.
    return "\n".join(lines[opening + 1:closing])


def _can_be_sent(answer: str) -> bool:
    """JSON can carry half of a character. It cannot be written out and would crash a reply."""
    try:
        answer.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def check_reply(reply: str, supplied_ids: Iterable[str]) -> Answer:
    """Read the model's reply and keep only citations it was actually given.

    The model is never asked again (design 4.8): a reply that cannot be read, or that
    keeps no valid citation, becomes "not found".
    """
    allowed = set(supplied_ids)

    try:
        data = json.loads(_strip_code_fence(reply))
    except (ValueError, RecursionError):
        # Fail closed: an unreadable reply carries no verified citation. Python gives up on
        # very deep nesting with a RecursionError, which is not a ValueError.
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
    # answer would print a blank line under a citation (roadmap item 9).
    # The text is made safe first, because a text of hidden characters says nothing either.
    answer = safe_answer(answer)
    if not can_be_seen(answer) or not _can_be_sent(answer):
        return _not_found(tuple(dropped))

    # The model says in this field whether the documents answered the question, so no
    # sentence has to be recognised in any language. Only a plain true counts: a missing
    # field, 1 or "true" is not the agreed reply.
    if data.get("answered") is not True:
        return _not_found(tuple(dropped))

    return Answer(
        text=answer,
        citations=tuple(kept),
        found=True,
        dropped=tuple(dropped),
    )
