"""The --answer path: generation wired into the CLI, with no key and no network."""

import pytest

from src import cli
from src.core.chunk_store import ChunkStore
from src.generation.answer import Completion
from src.generation.citations import NOT_FOUND
from src.ingestion.chunking import Chunk
from tests.replies import model_reply

# Only finance may see this, so finding it in a prompt proves a leak.
SECRET = "SECRET-LEDGER"


class FakeClient:
    """Records every prompt it is given and replies with a scripted string."""

    def __init__(
        self,
        reply=model_reply("people-group/leave.md#000", answer="Ask your manager."),
        error=None,
        prompt_tokens=None,
        completion_tokens=None,
    ):
        self.reply = reply
        self.error = error
        self.prompt_tokens = prompt_tokens
        self.completion_tokens = completion_tokens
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


@pytest.fixture
def db(tmp_path):
    store = ChunkStore(str(tmp_path / "chunks.db"))
    for source_path, department, title, text in [
        ("people-group/leave.md", "people", "Leave", "Ask your manager for leave."),
        (
            "finance/expenses.md",
            "finance",
            "Expense Policy",
            f"Expense reimbursement uses {SECRET}.",
        ),
    ]:
        store.replace_document(
            source_path,
            [Chunk(f"{source_path}#000", source_path, department, text, title)],
        )
    store.close()
    return str(tmp_path / "chunks.db")


def _ask(db, role, question, client, *extra):
    return cli.main(
        ["ask", "--role", role, "--db", db, "--answer", *extra, question],
        client_factory=lambda: client,
    )


def test_the_answer_is_printed_with_its_citations(db, capsys):
    client = FakeClient()

    assert _ask(db, "hr", "manager leave", client) == 0

    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "Ask your manager."
    # The citation carries the title as well as the id, so a reader can find the page.
    assert "Leave — people-group/leave.md#000" in lines


def test_a_blocked_chunk_never_reaches_the_model(db, capsys):
    # Design rule 1: the access filter runs before anything is sent, not in the prompt.
    client = FakeClient()

    _ask(db, "hr", f"expense reimbursement {SECRET}", client)

    assert SECRET not in "".join(client.prompts)


def test_nothing_retrieved_means_not_found_and_no_call(db, capsys):
    client = FakeClient()

    assert _ask(db, "hr", "zzzz-no-such-term", client) == 0

    assert capsys.readouterr().out == f"{NOT_FOUND}\n"
    assert client.prompts == []


def test_an_invented_citation_leaves_only_not_found(db, capsys):
    client = FakeClient(model_reply("made-up.md#000"))

    assert _ask(db, "hr", "manager leave", client) == 0

    # The unsupported answer text must not reach the user at all.
    assert capsys.readouterr().out == f"{NOT_FOUND}\n"


def test_a_missing_key_exits_two_without_a_traceback(db, capsys):
    def factory():
        raise ValueError("GROQ_API_KEY is not set.")

    code = cli.main(
        ["ask", "--role", "hr", "--db", db, "--answer", "manager leave"],
        client_factory=factory,
    )

    assert code == 2
    captured = capsys.readouterr()
    assert "GROQ_API_KEY" in captured.err
    # A configuration fault is not a search result, so stdout stays empty.
    assert captured.out == ""


def test_a_provider_failure_is_not_reported_as_not_found(db, capsys):
    client = FakeClient(error=RuntimeError("provider unavailable"))

    code = _ask(db, "hr", "manager leave", client)

    assert code == 1
    captured = capsys.readouterr()
    assert NOT_FOUND not in captured.out
    assert "provider" in captured.err


def test_without_the_flag_the_model_is_never_called(db, capsys):
    client = FakeClient()

    code = cli.main(
        ["ask", "--role", "hr", "--db", db, "manager leave"],
        client_factory=lambda: client,
    )

    assert code == 0
    assert client.prompts == []
    # The default output is still the chunk listing.
    assert "Leave — people-group/leave.md#000" in capsys.readouterr().out


def test_nothing_retrieved_needs_no_provider_at_all(db, capsys):
    # With no permitted hit the reply is already decided, so a question that finds
    # nothing must still answer "not found" on a machine with no key configured.
    def factory():
        raise ValueError("GROQ_API_KEY is not set.")

    code = cli.main(
        ["ask", "--role", "hr", "--db", db, "--answer", "zzzz-no-such-term"],
        client_factory=factory,
    )

    assert code == 0
    assert capsys.readouterr().out == f"{NOT_FOUND}\n"


def test_a_startup_failure_does_not_print_the_providers_message(db, capsys):
    # An SDK can put the rejected key into the error it raises while being built,
    # so a startup failure is reported by its type alone (design rule 9). The
    # missing-key ValueError is our own message and is checked separately above.
    def factory():
        raise RuntimeError(f"invalid api_key {SECRET}")

    code = cli.main(
        ["ask", "--role", "finance", "--db", db, "--answer", "ledger"],
        client_factory=factory,
    )

    err = capsys.readouterr().err
    assert code == 2
    assert SECRET not in err
    assert "RuntimeError" in err
