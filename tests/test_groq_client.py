import pytest

from src.generation.answer import answer_question
from src.generation.groq_client import DEFAULT_MODEL, GroqClient
from src.ingestion.chunking import Chunk

KEY = "gsk-test-key-not-real"


class FakeCompletions:
    """Mimics groq's chat.completions.create, verified against the installed SDK."""

    def __init__(self, content="{}"):
        self.content = content
        self.calls = []

    def create(self, **kwargs):
        self.calls.append(kwargs)

        def choice(content):
            message = type("Message", (), {"content": content})()
            return type("Choice", (), {"message": message})()

        # Two choices on purpose: with only one, reading the wrong index would look
        # identical. The answer must come from the first.
        return type(
            "Completion", (), {"choices": [choice(self.content), choice("second choice")]}
        )()


class FakeSDK:
    """Stands in for groq.Groq so no key and no network are needed."""

    def __init__(self, content="{}"):
        self.completions = FakeCompletions(content)
        self.chat = type("Chat", (), {"completions": self.completions})()
        self.api_key = None


def fake_factory(content="{}"):
    """Returns a factory that records how the SDK was constructed."""
    made = []

    def factory(**kwargs):
        sdk = FakeSDK(content)
        sdk.api_key = kwargs.get("api_key")
        made.append(kwargs)
        return sdk

    factory.made = made
    return factory


def test_a_missing_key_is_refused_before_any_client_is_built(monkeypatch):
    # Failing here, rather than on the first request, keeps a misconfigured deployment
    # from looking like a question the documents cannot answer.
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    factory = fake_factory()

    with pytest.raises(ValueError):
        GroqClient(model="m", client_factory=factory)

    assert factory.made == []


def test_the_key_is_read_from_the_environment(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", KEY)
    factory = fake_factory()

    GroqClient(model="m", client_factory=factory)

    assert factory.made[0]["api_key"] == KEY


def test_an_explicit_key_overrides_the_environment(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "from-environment")
    factory = fake_factory()

    GroqClient(model="m", api_key=KEY, client_factory=factory)

    assert factory.made[0]["api_key"] == KEY


def test_the_key_never_appears_in_the_error_or_the_repr(monkeypatch):
    # Rule 9: nothing that identifies the account may leak into a log line.
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    with pytest.raises(ValueError) as missing:
        GroqClient(model="m", api_key="", client_factory=fake_factory())
    assert KEY not in str(missing.value)

    monkeypatch.setenv("GROQ_API_KEY", KEY)
    client = GroqClient(model="m", client_factory=fake_factory())
    assert KEY not in repr(client)


def test_the_prompt_is_sent_unchanged_as_one_user_message(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", KEY)
    factory = fake_factory('{"answer": "yes", "citations": []}')
    client = GroqClient(model="a-named-model", client_factory=factory)

    # Long, because a real prompt carries several documents: a client that trimmed it
    # would drop the very text the answer has to be drawn from.
    prompt = "word " * 2000

    client.generate(prompt)

    call = client._sdk.chat.completions.calls[0]
    assert call["messages"] == [{"role": "user", "content": prompt}]
    assert call["model"] == "a-named-model"


def test_sampling_is_switched_off_so_runs_are_reproducible(monkeypatch):
    # Evaluation compares runs against each other, so the same prompt must not drift.
    monkeypatch.setenv("GROQ_API_KEY", KEY)
    client = GroqClient(model="m", client_factory=fake_factory())

    client.generate("prompt")

    assert client._sdk.chat.completions.calls[0]["temperature"] == 0


def test_the_reply_text_is_returned_as_a_string(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", KEY)
    client = GroqClient(model="m", client_factory=fake_factory('{"answer": "yes"}'))

    assert client.generate("prompt") == '{"answer": "yes"}'


def test_an_empty_reply_becomes_an_empty_string(monkeypatch):
    # The SDK types content as optional. Returning None would break the citation
    # check's own contract, which reads a string and refuses what it cannot parse.
    monkeypatch.setenv("GROQ_API_KEY", KEY)
    client = GroqClient(model="m", client_factory=fake_factory(None))

    assert client.generate("prompt") == ""


def test_it_works_as_the_llm_client_that_answer_question_expects(monkeypatch):
    # Proves the protocol is satisfied in practice, with no network and no key.
    monkeypatch.setenv("GROQ_API_KEY", KEY)
    chunk = Chunk(
        chunk_id="people-group/leave.md#000",
        document_id="people-group/leave.md",
        department="people",
        text="Request leave in the HR system.",
        title="Leave",
    )
    reply = '{"answer": "Use the HR system.", "citations": ["people-group/leave.md#000"]}'
    client = GroqClient(model="m", client_factory=fake_factory(reply))

    answer = answer_question("How do I request leave?", [chunk], client)

    assert answer.found is True
    assert answer.citations == ("people-group/leave.md#000",)


def test_the_default_model_is_the_one_sent_when_none_is_given(monkeypatch):
    # The default has to reach the request: a client that sent some other id would
    # work in tests and fail in production with a NotFoundError from the provider.
    monkeypatch.setenv("GROQ_API_KEY", KEY)
    client = GroqClient(client_factory=fake_factory('{"answer": "yes", "citations": []}'))

    client.generate("question")

    assert client._sdk.chat.completions.calls[0]["model"] == DEFAULT_MODEL
