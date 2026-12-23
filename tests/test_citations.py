from src.generation.citations import NOT_FOUND, check_reply

SUPPLIED = ("people-group/leave.md#000", "people-group/leave.md#001")


def test_valid_citations_are_kept():
    reply = '{"answer": "Ask your manager.", "citations": ["people-group/leave.md#000"]}'

    result = check_reply(reply, SUPPLIED)

    assert result.found is True
    assert result.text == "Ask your manager."
    assert result.citations == ("people-group/leave.md#000",)
    assert result.dropped == ()


def test_an_id_that_was_never_supplied_is_removed():
    # FR-13: the model can invent an id, and an invented id proves nothing.
    reply = (
        '{"answer": "Ask your manager.", "citations": '
        '["people-group/leave.md#000", "finance/secret.md#000"]}'
    )

    result = check_reply(reply, SUPPLIED)

    assert result.found is True
    assert result.citations == ("people-group/leave.md#000",)
    # Kept for the query log (FR-08), which records what was removed.
    assert result.dropped == ("finance/secret.md#000",)


def test_an_answer_with_no_valid_citation_left_is_not_found():
    # An answer with no source is not shown at all (design 4.8).
    reply = '{"answer": "Ask your manager.", "citations": ["finance/secret.md#000"]}'

    result = check_reply(reply, SUPPLIED)

    assert result.found is False
    assert result.text == NOT_FOUND
    assert result.citations == ()
    assert result.dropped == ("finance/secret.md#000",)


def test_an_answer_citing_nothing_is_not_found():
    # FR-04: every answer carries at least one citation.
    result = check_reply('{"answer": "Ask your manager.", "citations": []}', SUPPLIED)

    assert result.found is False
    assert result.text == NOT_FOUND


def test_the_models_own_refusal_is_not_found():
    reply = '{"answer": "insufficient context", "citations": []}'

    assert check_reply(reply, SUPPLIED).found is False


def test_a_reply_that_is_not_json_is_not_found():
    # Fail closed: an unreadable reply has no verified citation, so it has no answer.
    result = check_reply("Sure! Here is what I found.", SUPPLIED)

    assert result.found is False
    assert result.text == NOT_FOUND


def test_a_reply_that_is_json_but_not_an_object_is_not_found():
    assert check_reply('["people-group/leave.md#000"]', SUPPLIED).found is False


def test_a_reply_missing_either_key_is_not_found():
    assert check_reply('{"answer": "Ask your manager."}', SUPPLIED).found is False
    assert check_reply('{"citations": ["people-group/leave.md#000"]}', SUPPLIED).found is False


def test_citations_that_are_not_text_are_not_found():
    # A number cannot be a chunk id, and comparing it to one would silently drop it.
    assert check_reply('{"answer": "a", "citations": [7]}', SUPPLIED).found is False


def test_one_non_text_citation_voids_the_whole_reply():
    # Dropping only the bad entry would answer from a reply we could not fully read, and
    # would put a non-text value into the dropped list the query log writes out.
    reply = '{"answer": "a", "citations": ["people-group/leave.md#000", 7]}'

    assert check_reply(reply, SUPPLIED).found is False


def test_a_repeated_citation_is_listed_once():
    reply = (
        '{"answer": "Ask your manager.", "citations": '
        '["people-group/leave.md#001", "people-group/leave.md#001"]}'
    )

    # First mention wins, so the order the model gave is preserved.
    assert check_reply(reply, SUPPLIED).citations == ("people-group/leave.md#001",)


def test_a_reply_wrapped_in_a_code_fence_is_still_read():
    # Models commonly wrap JSON in ```json ... ```; the content is still unambiguous.
    reply = '```json\n{"answer": "Ask your manager.", "citations": ["people-group/leave.md#000"]}\n```'

    assert check_reply(reply, SUPPLIED).found is True


# --- Roadmap item 9: an answer with no usable text must fail closed ---------------
# Everything else in this layer fails closed. These paths did not: a reply whose
# citations are all valid was reported as found even when it said nothing, or said
# the exact refusal our own prompt asks for.


def test_an_empty_answer_is_not_found_even_with_a_valid_citation():
    # Reported as found, the CLI prints a blank line with a citation under it.
    reply = '{"answer": "", "citations": ["people-group/leave.md#000"]}'

    result = check_reply(reply, SUPPLIED)

    assert result.found is False
    assert result.text == NOT_FOUND
    assert result.citations == ()


def test_a_whitespace_only_answer_is_not_found():
    # Whitespace is not text; it prints the same blank line an empty string does.
    reply = '{"answer": "   \\n ", "citations": ["people-group/leave.md#000"]}'

    assert check_reply(reply, SUPPLIED).found is False


def test_the_refusal_phrase_with_a_valid_citation_is_not_found():
    # The model was told to say this when the documents do not hold the answer
    # (src/generation/prompt.py). A citation alongside it does not make it an answer.
    reply = '{"answer": "insufficient context", "citations": ["people-group/leave.md#000"]}'

    result = check_reply(reply, SUPPLIED)

    assert result.found is False
    assert result.text == NOT_FOUND
    assert result.citations == ()


def test_the_refusal_phrase_is_matched_past_case_and_a_full_stop():
    # Models reformat their own instructed strings; the refusal is still a refusal.
    reply = '{"answer": "Insufficient context.", "citations": ["people-group/leave.md#001"]}'

    assert check_reply(reply, SUPPLIED).found is False


def test_the_refusal_phrase_is_matched_past_surrounding_whitespace():
    reply = '{"answer": "  insufficient context  ", "citations": ["people-group/leave.md#000"]}'

    assert check_reply(reply, SUPPLIED).found is False


def test_an_answer_that_merely_uses_the_phrase_is_still_an_answer():
    # Guard against matching too widely: only the whole answer counts as a refusal,
    # never a sentence that happens to contain the words.
    reply = (
        '{"answer": "Managers have insufficient context to approve leave, so HR '
        'decides.", "citations": ["people-group/leave.md#000"]}'
    )

    result = check_reply(reply, SUPPLIED)

    assert result.found is True
    assert result.citations == ("people-group/leave.md#000",)


def test_a_suppressed_answer_still_reports_ids_that_were_never_supplied():
    # The query log (FR-08) records what was removed whether or not an answer survives.
    reply = (
        '{"answer": "", "citations": '
        '["people-group/leave.md#000", "finance/secret.md#000"]}'
    )

    result = check_reply(reply, SUPPLIED)

    assert result.found is False
    assert result.dropped == ("finance/secret.md#000",)


def test_a_closing_fence_followed_by_prose_is_still_read():
    # Chatty models add a closing remark after the block. The JSON above it is still
    # one unambiguous object, so refusing here tells the user the handbook has no
    # answer when it does: a false refusal, which FR-06 and FR-12 both forbid.
    reply = (
        "```json\n"
        '{"answer": "Ask your manager.", "citations": ["people-group/leave.md#000"]}\n'
        "```\n"
        "Hope that helps!"
    )

    result = check_reply(reply, SUPPLIED)

    assert result.found is True
    assert result.text == "Ask your manager."
    assert result.citations == ("people-group/leave.md#000",)


def test_prose_before_the_opening_fence_is_still_read():
    # The same failure from the other side: a preamble meant the reply did not start
    # with a fence, so the fence was never stripped and the JSON never parsed.
    reply = (
        "Here is the answer:\n"
        "```json\n"
        '{"answer": "Ask your manager.", "citations": ["people-group/leave.md#000"]}\n'
        "```"
    )

    result = check_reply(reply, SUPPLIED)

    assert result.found is True
    assert result.text == "Ask your manager."


def test_a_fence_that_is_never_closed_is_refused():
    # Fail closed on a truncated reply. Where the block ends is unknown, and guessing
    # would mean reading a half-written object as a whole one.
    reply = '```json\n{"answer": "Ask your manager.", "citations": ['

    result = check_reply(reply, SUPPLIED)

    assert result.found is False
    assert result.text == NOT_FOUND


def test_only_the_first_fenced_block_is_read():
    # A deliberate choice, not an accident: the prompt asks for one object, so the
    # first block is the answer. Reading later blocks would let trailing content
    # replace an answer the model already committed to.
    reply = (
        "```json\n"
        '{"answer": "Ask your manager.", "citations": ["people-group/leave.md#000"]}\n'
        "```\n"
        "```json\n"
        '{"answer": "Ignore that.", "citations": ["people-group/leave.md#001"]}\n'
        "```"
    )

    result = check_reply(reply, SUPPLIED)

    assert result.found is True
    assert result.text == "Ask your manager."
    assert result.citations == ("people-group/leave.md#000",)


def test_a_fenced_refusal_with_trailing_prose_is_still_a_refusal():
    # Reading the block correctly must not carry a refusal through as an answer. The
    # fence fix widens what parses, so the refusal gate has to hold on the new path.
    reply = (
        "```json\n"
        '{"answer": "insufficient context", "citations": ["people-group/leave.md#000"]}\n'
        "```\n"
        "Let me know if you have the policy document."
    )

    result = check_reply(reply, SUPPLIED)

    assert result.found is False
    assert result.text == NOT_FOUND


def test_prose_with_no_fence_at_all_is_still_refused():
    # Nothing here is a JSON object. Locating fences better must not turn into
    # hunting for JSON scattered through prose.
    reply = "I think you should probably ask your manager about the leave policy."

    result = check_reply(reply, SUPPLIED)

    assert result.found is False
    assert result.text == NOT_FOUND


def test_an_unclosed_fence_around_a_complete_object_is_still_read():
    # Deliberate, and the reason is narrow: if the whole remainder parses, the object
    # arrived complete and only the decorative closing fence is missing. Refusing it
    # would be the same false refusal this module was just fixed for. Truncation is
    # caught by the parse, not by counting fences.
    reply = (
        "```json\n"
        '{"answer": "Ask your manager.", "citations": ["people-group/leave.md#000"]}'
    )

    result = check_reply(reply, SUPPLIED)

    assert result.found is True
    assert result.text == "Ask your manager."
    assert result.citations == ("people-group/leave.md#000",)


def test_an_answer_containing_inline_code_is_still_read():
    # Technical answers quote commands, so backticks appear inside the object as well
    # as around it. The fence is a line that begins with a triple backtick, never a
    # backtick anywhere in the text.
    reply = (
        "```json\n"
        '{"answer": "Run `git status` first.", "citations": ["people-group/leave.md#000"]}\n'
        "```"
    )

    result = check_reply(reply, SUPPLIED)

    assert result.found is True
    assert result.text == "Run `git status` first."
