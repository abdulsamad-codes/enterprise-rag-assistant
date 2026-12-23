import pytest

from src.generation.answer import answer_question
from src.generation.groq_client import (
    DEFAULT_MAX_RETRIES,
    DEFAULT_MODEL,
    DEFAULT_TIMEOUT,
    GroqClient,
    LATENCY_BUDGET,
)
from src.ingestion.chunking import Chunk

KEY = "gsk-test-key-not-real"


class FakeCompletions:
    """Mimics groq's chat.completions.create, verified against the installed SDK."""

    def __init__(self, content="{}", usage=None):
        self.content = content
        # None means the reply carries no usage attribute at all, which is what a
        # provider that does not report token counts looks like to us.
        self.usage = usage
        self.calls = []

    def create(self, **kwargs):
        self.calls.append(kwargs)

        def choice(content):
            message = type("Message", (), {"content": content})()
            return type("Choice", (), {"message": message})()

        # Two choices on purpose: with only one, reading the wrong index would look
        # identical. The answer must come from the first.
        fields = {"choices": [choice(self.content), choice("second choice")]}
        if self.usage is not None:
            fields["usage"] = self.usage
        return type("Completion", (), fields)()


class FakeSDK:
    """Stands in for groq.Groq so no key and no network are needed."""

    def __init__(self, content="{}", usage=None):
        self.completions = FakeCompletions(content, usage)
        self.chat = type("Chat", (), {"completions": self.completions})()
        self.api_key = None


def usage(prompt_tokens=None, completion_tokens=None):
    """A usage object shaped like the SDK's, with only the fields named present.

    A field the provider omits must be absent here too, not zero: absent and zero are
    different facts, and only one of them can be added up into a cost (NFR-04).
    """
    fields = {}
    if prompt_tokens is not None:
        fields["prompt_tokens"] = prompt_tokens
    if completion_tokens is not None:
        fields["completion_tokens"] = completion_tokens
    return type("Usage", (), fields)()


def fake_factory(content="{}", usage=None):
    """Returns a factory that records how the SDK was constructed."""
    made = []

    def factory(**kwargs):
        sdk = FakeSDK(content, usage)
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


def test_an_empty_reply_becomes_an_empty_string(monkeypatch):
    # The SDK types content as optional. Carrying None through would break the citation
    # check's own contract, which reads a string and refuses what it cannot parse.
    monkeypatch.setenv("GROQ_API_KEY", KEY)
    client = GroqClient(model="m", client_factory=fake_factory(None))

    assert client.generate("prompt").text == ""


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
    reply = (
        '{"answer": "Use the HR system.", "citations": ["people-group/leave.md#000"]}'
    )
    client = GroqClient(model="m", client_factory=fake_factory(reply))

    answer = answer_question("How do I request leave?", [chunk], client)

    assert answer.found is True
    assert answer.citations == ("people-group/leave.md#000",)


def test_the_default_model_is_the_one_sent_when_none_is_given(monkeypatch):
    # The default has to reach the request: a client that sent some other id would
    # work in tests and fail in production with a NotFoundError from the provider.
    monkeypatch.setenv("GROQ_API_KEY", KEY)
    client = GroqClient(
        client_factory=fake_factory('{"answer": "yes", "citations": []}')
    )

    client.generate("question")

    assert client._sdk.chat.completions.calls[0]["model"] == DEFAULT_MODEL


# --- Roadmap item 12: generate must report token counts, not discard them ---------
# completion.usage was dropped on the floor, so FR-08's token count and NFR-04's cost
# figure could not be produced at all.


def test_generate_returns_the_reply_text_on_a_completion():
    client = GroqClient(api_key=KEY, client_factory=fake_factory('{"answer": "a"}'))

    result = client.generate("prompt")

    assert result.text == '{"answer": "a"}'


def test_generate_carries_the_token_counts_the_provider_reported():
    factory = fake_factory("{}", usage(prompt_tokens=1200, completion_tokens=64))
    client = GroqClient(api_key=KEY, client_factory=factory)

    result = client.generate("prompt")

    assert result.prompt_tokens == 1200
    assert result.completion_tokens == 64


def test_a_provider_that_reports_no_usage_gives_no_counts():
    # None, not zero. A provider that did not say is not a call that cost nothing,
    # and only one of those two may be summed into a bill (NFR-04).
    client = GroqClient(api_key=KEY, client_factory=fake_factory("{}"))

    result = client.generate("prompt")

    assert result.prompt_tokens is None
    assert result.completion_tokens is None
    # The reply itself is unaffected: a missing count is not a failed request.
    assert result.text == "{}"


def test_one_missing_count_does_not_zero_the_other():
    factory = fake_factory("{}", usage(prompt_tokens=1200))
    client = GroqClient(api_key=KEY, client_factory=factory)

    result = client.generate("prompt")

    assert result.prompt_tokens == 1200
    assert result.completion_tokens is None


def test_an_empty_reply_still_reports_what_it_cost():
    # The tokens were spent whether or not the model said anything usable.
    factory = fake_factory(None, usage(prompt_tokens=1200, completion_tokens=0))
    client = GroqClient(api_key=KEY, client_factory=factory)

    result = client.generate("prompt")

    assert result.text == ""
    assert result.prompt_tokens == 1200
    # A reported zero is a real measurement and is kept as one.
    assert result.completion_tokens == 0


def test_the_client_caps_its_own_retries():
    # groq.Groq defaults max_retries to 2, which is 3 attempts. Left unset, a stalled
    # request costs three full timeouts, so the budget below cannot be honoured no
    # matter what timeout is chosen. The cap has to be passed explicitly.
    factory = fake_factory()

    GroqClient(model="m", api_key=KEY, client_factory=factory)

    assert "max_retries" in factory.made[0]
    assert factory.made[0]["max_retries"] == DEFAULT_MAX_RETRIES


def test_the_default_timeout_product_fits_the_budget_before_sdk_retry_delays():
    # This checks only per-attempt timeouts; SDK backoff and Retry-After are additional.
    # The benchmark measures their effect instead of treating this product as a deadline.
    attempts = DEFAULT_MAX_RETRIES + 1

    assert DEFAULT_TIMEOUT * attempts <= LATENCY_BUDGET


def test_a_client_reports_its_timeout_product():
    # Read off the instance so overrides are reflected; this excludes retry sleep.
    client = GroqClient(model="m", api_key=KEY, client_factory=fake_factory())

    assert client.worst_case_seconds == DEFAULT_TIMEOUT * (DEFAULT_MAX_RETRIES + 1)


def test_an_override_changes_its_timeout_product():
    # An override is allowed rather than refused: the evaluation runner (roadmap item
    # 26) makes many calls where completeness matters and latency does not, and a hard
    # refusal would only be worked around. What it must not do is lie about the cost.
    factory = fake_factory()

    client = GroqClient(
        model="m", api_key=KEY, timeout=2.0, max_retries=3, client_factory=factory
    )

    assert factory.made[0]["timeout"] == 2.0
    assert factory.made[0]["max_retries"] == 3
    assert client.worst_case_seconds == 8.0


def test_a_single_attempt_is_allowed():
    # Zero retries is a real configuration, not a missing value, so it must reach the
    # SDK as 0. A falsy check on max_retries would drop it and silently restore the
    # provider's three attempts.
    factory = fake_factory()

    client = GroqClient(model="m", api_key=KEY, max_retries=0, client_factory=factory)

    assert factory.made[0]["max_retries"] == 0
    assert client.worst_case_seconds == DEFAULT_TIMEOUT


@pytest.mark.parametrize("blank", [" ", "   ", "\t\r\n"], ids=repr)
@pytest.mark.parametrize("source", ["argument", "environment"])
def test_a_key_made_only_of_spaces_is_refused_as_missing(monkeypatch, blank, source):
    # A blank argument is refused even when the environment has a key: it was given on
    # purpose, so quietly using another key would hide the mistake.
    monkeypatch.setenv("GROQ_API_KEY", KEY if source == "argument" else blank)
    factory = fake_factory()

    with pytest.raises(ValueError, match="GROQ_API_KEY is not set"):
        GroqClient(api_key=blank if source == "argument" else None, client_factory=factory)

    assert factory.made == []


def test_spaces_around_a_key_are_removed():
    # A key read from a file often ends with a line break, which no header can carry.
    factory = fake_factory()

    GroqClient(api_key=f" {KEY}\n", client_factory=factory)

    assert factory.made[0]["api_key"] == KEY
