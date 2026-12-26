"""The model provider is a setting and not a code change (FR-23).

Groq, Anthropic and OpenAI must behave the same towards the rest of the program. Each test
below runs for all three where it can. The three libraries are replaced by stand-ins with the
shapes of their official documentation, so no package, key or network is needed.
"""

import asyncio
import importlib
import json
import logging
import sys
import threading
import time
import traceback
from types import ModuleType, SimpleNamespace as Made

import pytest
from fastapi.testclient import TestClient

from src import cli
from src.api.app import create_app
from src.core.chunk_store import ChunkStore
from src.generation import provider as rules
from src.generation.citations import check_reply
from src.generation.provider import ProviderError, ProviderTimeout, UnfinishedReply
from src.ingestion.chunking import Chunk
from tests.replies import model_refusal, model_reply
from tests.test_provider_safety import SAFE_ADDRESSES, UNSAFE_ADDRESSES
from tests.test_startup import WORKING

KEY = "test-key-not-real"
PRIVATE = "PRIVATE-SALARY-TABLE"
USAGE = (4000, 900)


def load(name):
    """Import inside a test, so one missing module fails that test and not the whole file."""
    return importlib.import_module(f"src.generation.{name}")


def model_client():
    return load("model_client").model_client()


def groq_reply(text, reason="stop", usage=USAGE):
    counts = usage and Made(prompt_tokens=usage[0], completion_tokens=usage[1])
    message = Made(content=text)
    return Made(choices=[Made(message=message, finish_reason=reason)], usage=counts)


def anthropic_reply(text, reason="end_turn", usage=USAGE):
    counts = usage and Made(input_tokens=usage[0], output_tokens=usage[1])
    # The model thinks first, and that part has no text field.
    content = [Made(type="thinking", thinking=PRIVATE)]
    if text is not None:
        content.append(Made(type="text", text=text))
    return Made(content=content, stop_reason=reason, usage=counts)


def openai_reply(text, reason="completed", usage=USAGE, kind="output_text"):
    counts = usage and Made(input_tokens=usage[0], output_tokens=usage[1])
    output = [Made(type="reasoning", summary=[])]
    if text is not None:
        part = Made(type=kind, **{"refusal" if kind == "refusal" else "text": text})
        output.append(Made(type="message", content=[part]))
    return Made(output=output, status=reason, usage=counts)


# What differs between the providers. Everything else has to be the same.
PROVIDERS = {
    "groq": Made(
        library="AsyncGroq", key="GROQ_API_KEY", address="https://api.groq.com",
        endpoint="chat.completions", reply=groq_reply, limit="max_completion_tokens",
        loggers=["groq"], elsewhere="GROQ_BASE_URL",
        unfinished=["length", "content_filter", "tool_calls", None, "a new reason"],
    ),
    "anthropic": Made(
        library="AsyncAnthropic", key="ANTHROPIC_API_KEY", address="https://api.anthropic.com",
        endpoint="messages", reply=anthropic_reply, limit="max_tokens",
        loggers=["anthropic", "httpx2"], elsewhere="ANTHROPIC_BASE_URL",
        unfinished=["max_tokens", "refusal", "schema_enforcement_failed", "stop_sequence",
                    "tool_use", "pause_turn", "model_context_window_exceeded", None,
                    "a new reason"],
    ),
    "openai": Made(
        library="AsyncOpenAI", key="OPENAI_API_KEY", address="https://api.openai.com/v1",
        endpoint="responses", reply=openai_reply, limit="max_output_tokens",
        loggers=["openai", "httpx2"], elsewhere="OPENAI_BASE_URL",
        unfinished=["incomplete", "failed", "cancelled", "queued", "in_progress", None,
                    "a new reason"],
    ),
}
ALL = list(PROVIDERS)
ADDED = ["anthropic", "openai"]


class Libraries:
    """Stand-ins for the three packages. They record every client and every request."""

    def __init__(self, monkeypatch):
        self.monkeypatch = monkeypatch
        self.clients, self.requests, self.closed = [], [], 0
        self.answer = None  # A reply, an exception to raise, or an async function.
        for name, provider in PROVIDERS.items():
            package = ModuleType(name)
            setattr(package, provider.library, self._maker(name, provider))
            monkeypatch.setitem(sys.modules, name, package)

    def _maker(self, name, provider):
        async def create(**request):
            self.requests.append(request)
            answer = self.answer
            if callable(answer):
                answer = await answer()
            if isinstance(answer, Exception):
                raise answer
            return answer if answer is not None else provider.reply(model_reply("a#000"))

        async def close():
            self.closed += 1

        def make(**settings):
            self.clients.append((name, settings))
            part = Made(create=create)
            for step in reversed(provider.endpoint.split(".")):
                part = Made(**{step: part})
            part.close = close
            # The parts of a real library that only_as_checked() sets.
            part._client = Made(follow_redirects=True)
            part._custom_headers = {}
            part.base_url = Made(scheme="https")
            return part

        return make

    def remove(self, name):
        # None makes Python raise the error of a package that is not installed.
        self.monkeypatch.setitem(sys.modules, name, None)


@pytest.fixture(autouse=True)
def libraries(monkeypatch):
    for name in ("MODEL_PROVIDER", "MODEL_NAME", "MODEL_ADDRESS"):
        monkeypatch.delenv(name, raising=False)
    for provider in PROVIDERS.values():
        monkeypatch.delenv(provider.key, raising=False)
        for name in provider.loggers:
            # Put back afterwards, because the level belongs to the whole program.
            monkeypatch.setattr(logging.getLogger(name), "level", logging.NOTSET)
    return Libraries(monkeypatch)


@pytest.fixture
def choose(monkeypatch):
    def choose(name, model="a-model", **settings):
        settings = {"MODEL_PROVIDER": name, "MODEL_NAME": model,
                    PROVIDERS[name].key: KEY, **settings}
        for setting, value in settings.items():
            monkeypatch.setenv(setting, value)
        return PROVIDERS[name]
    return choose


# --- choosing ---


@pytest.mark.parametrize("empty", [False, True], ids=["not set", "an empty line in a file"])
def test_without_a_choice_everything_stays_as_it_is_today(monkeypatch, libraries, empty):
    if empty:
        for name in ("MODEL_PROVIDER", "MODEL_NAME", "MODEL_ADDRESS"):
            monkeypatch.setenv(name, "")
    monkeypatch.setenv("GROQ_API_KEY", KEY)

    client = model_client()
    client.generate("p")

    [(name, settings)] = libraries.clients
    assert (name, settings["base_url"]) == ("groq", "https://api.groq.com")
    assert client.model == libraries.requests[0]["model"] == "openai/gpt-oss-120b"
    assert libraries.requests[0]["temperature"] == 0


@pytest.mark.parametrize("name", ALL)
def test_the_setting_chooses_the_provider_the_model_and_the_key(libraries, choose, name):
    choose(name, model="the-model")

    client = model_client()
    client.generate("p")

    [(made, settings)] = libraries.clients
    assert (made, settings["api_key"]) == (name, KEY)
    # The evaluation writes client.model into its report.
    assert client.model == libraries.requests[0]["model"] == "the-model"


@pytest.mark.parametrize("wrong", ["zebra", "Groq", "openai,groq", " "], ids=repr)
def test_an_unknown_provider_is_refused_and_never_replaced(monkeypatch, libraries, wrong):
    # Falling back to Groq would send documents to a company that the customer did not choose.
    monkeypatch.setenv("GROQ_API_KEY", KEY)
    monkeypatch.setenv("MODEL_PROVIDER", wrong)

    with pytest.raises(ValueError, match="MODEL_PROVIDER") as refused:
        model_client()

    assert "zebra" not in str(refused.value)
    assert libraries.clients == []


@pytest.mark.parametrize("name", ALL)
@pytest.mark.parametrize("blank", ["", " \r\n"], ids=["empty", "blank"])
def test_the_key_of_another_provider_is_never_used(libraries, choose, monkeypatch, name, blank):
    for other in PROVIDERS.values():
        monkeypatch.setenv(other.key, "zebra-other-key")
    provider = choose(name, **{PROVIDERS[name].key: blank})

    with pytest.raises(ValueError, match=f"{provider.key} is not set") as refused:
        model_client()

    assert "zebra" not in str(refused.value)
    assert libraries.clients == []


@pytest.mark.parametrize("name", ADDED)
@pytest.mark.parametrize("blank", ["", "  "], ids=["empty", "blank"])
def test_a_new_provider_needs_the_name_of_a_model(libraries, choose, name, blank):
    # Price, speed and data storage differ between models, so we do not choose one silently.
    choose(name, model=blank)

    with pytest.raises(ValueError, match="MODEL_NAME"):
        model_client()

    assert libraries.clients == []


@pytest.mark.parametrize("name", ADDED)
def test_a_package_that_is_not_installed_is_named_as_the_cause(libraries, choose, name):
    choose(name)
    libraries.remove(name)

    with pytest.raises(ValueError, match="MODEL_PROVIDER.*not installed"):
        model_client()


@pytest.mark.parametrize("name", ALL)
def test_only_the_package_of_the_chosen_provider_is_needed(libraries, choose, name):
    choose(name)
    for other in ALL:
        if other != name:
            libraries.remove(other)

    assert model_client().generate("p").text


# --- where the key and the documents go ---


@pytest.mark.parametrize("name", ALL)
def test_a_librarys_own_address_setting_is_ignored(libraries, choose, name):
    choose(name, **{PROVIDERS[name].elsewhere: "https://elsewhere.invalid"})

    model_client()

    # A library reads its own setting only when it is given no address.
    assert libraries.clients[0][1]["base_url"] == PROVIDERS[name].address


@pytest.mark.parametrize("name", ALL)
@pytest.mark.parametrize("address", SAFE_ADDRESSES)
def test_our_address_setting_leads_to_another_server(libraries, choose, name, address):
    choose(name, MODEL_ADDRESS=address)

    model_client()

    assert libraries.clients[0][1]["base_url"] == address


@pytest.mark.parametrize("name", ALL)
@pytest.mark.parametrize(
    "address", [address for address in UNSAFE_ADDRESSES if address.strip()], ids=repr
)
def test_an_unsafe_address_is_refused_and_the_setting_is_named(libraries, choose, name, address):
    choose(name, MODEL_ADDRESS=address)

    with pytest.raises(ValueError, match="MODEL_ADDRESS") as refused:
        model_client()

    assert "example.com" not in str(refused.value) and "hidden-word" not in str(refused.value)
    assert libraries.clients == []


def test_anthropic_does_not_copy_requests_into_a_tracing_system(libraries, choose):
    choose("anthropic")

    model_client()

    # Its library can add whole requests to OpenTelemetry traces. False switches that off.
    assert libraries.clients[0][1]["open_telemetry"] is False


def test_openai_is_told_not_to_store_the_request(libraries, choose):
    choose("openai")

    model_client().generate("p")

    # Left out, OpenAI keeps the question and the documents for at least 30 days.
    assert libraries.requests[0]["store"] is False


@pytest.mark.parametrize("name", ALL)
def test_no_library_may_log_the_prompt(libraries, choose, name):
    provider = choose(name)
    for logger in provider.loggers:
        logging.getLogger(logger).setLevel(logging.DEBUG)

    model_client()

    for logger in provider.loggers:
        assert not logging.getLogger(f"{logger}.part").isEnabledFor(logging.DEBUG)


# --- the request ---


@pytest.mark.parametrize("name", ALL)
def test_the_request_holds_the_prompt_once_and_limits_the_reply(libraries, choose, name):
    provider = choose(name)

    model_client().generate(PRIVATE)

    [request] = libraries.requests
    assert request[provider.limit] == rules.MAX_REPLY_TOKENS
    sent = request["input"] if name == "openai" else request["messages"]
    assert sent == (PRIVATE if name == "openai" else [{"role": "user", "content": PRIVATE}])
    assert json.dumps(request).count(PRIVATE) == 1


@pytest.mark.parametrize("name", ALL)
def test_retries_and_the_time_of_one_try_are_always_given(libraries, choose, name):
    choose(name)

    model_client()

    # Left out, Anthropic and OpenAI wait 10 minutes and try three times.
    settings = libraries.clients[0][1]
    assert (settings["max_retries"], settings["timeout"]) == (1, 8.0)


@pytest.mark.parametrize("name", ADDED)
def test_no_sampling_field_is_sent_to_a_model_that_refuses_it(libraries, choose, name):
    choose(name)

    model_client().generate("p")

    assert not {"temperature", "top_p", "top_k"} & set(libraries.requests[0])


@pytest.mark.parametrize("name", ADDED)
def test_the_model_is_asked_to_think_little(libraries, choose, name):
    # Thinking uses up the 8 seconds and the 3,000 tokens of the reply.
    choose(name)

    model_client().generate("p")

    field = "output_config" if name == "anthropic" else "reasoning"
    assert libraries.requests[0][field]["effort"] == "low"


@pytest.mark.parametrize("name", ADDED)
def test_the_provider_enforces_the_form_that_we_read(libraries, choose, name):
    choose(name)

    model_client().generate("p")

    request = libraries.requests[0]
    form = (request["output_config"] if name == "anthropic" else request["text"])["format"]
    assert form["type"] == "json_schema"
    if name == "openai":
        assert form["strict"] is True and form["name"]
    schema = form["schema"]
    # Both providers refuse a schema without these two.
    assert schema["additionalProperties"] is False
    assert set(schema["required"]) == set(schema["properties"])

    # The same fields and types that check_reply accepts, so the two cannot drift apart.
    types = {"boolean": bool, "string": str, "array": list}
    for reply in (model_reply("a#000"), model_refusal()):
        fields = json.loads(reply)
        assert set(fields) == set(schema["properties"])
        for field, value in fields.items():
            assert type(value) is types[schema["properties"][field]["type"]]
    assert schema["properties"]["citations"]["items"] == {"type": "string"}
    assert check_reply(model_reply("a#000"), ["a#000"]).found


# --- the reply ---


@pytest.mark.parametrize("name", ALL)
def test_a_finished_reply_is_passed_on_with_its_cost(libraries, choose, name):
    provider = choose(name)
    libraries.answer = provider.reply('{"answer": "Yes."}')

    reply = model_client().generate("p")

    assert (reply.text, reply.prompt_tokens, reply.completion_tokens) == (
        '{"answer": "Yes."}', *USAGE)


@pytest.mark.parametrize("name", ALL)
def test_a_cost_that_is_not_reported_stays_unknown(libraries, choose, name):
    provider = choose(name)
    libraries.answer = provider.reply("{}", usage=None)

    reply = model_client().generate("p")

    # Not zero: that would claim a measurement that nobody made (NFR-04).
    assert (reply.prompt_tokens, reply.completion_tokens) == (None, None)


@pytest.mark.parametrize(
    ("name", "reason"), [(name, reason) for name in ALL for reason in PROVIDERS[name].unfinished]
)
def test_only_the_normal_end_counts_as_finished(libraries, choose, name, reason):
    provider = choose(name)
    # Complete and readable, so only the reason can tell.
    libraries.answer = provider.reply(model_reply("a#000"), reason)

    with pytest.raises(UnfinishedReply) as failure:
        model_client().generate("p")

    assert (failure.value.prompt_tokens, failure.value.completion_tokens) == USAGE
    # Paid for, so never asked again (design rule 7).
    assert len(libraries.requests) == 1


@pytest.mark.parametrize("name", ALL)
@pytest.mark.parametrize("text", [None, "", " \n"], ids=["no text", "empty", "blank"])
def test_a_reply_without_text_is_a_failure_and_not_not_found(libraries, choose, name, text):
    provider = choose(name)
    libraries.answer = provider.reply(text)

    with pytest.raises(UnfinishedReply) as failure:
        model_client().generate("p")

    assert failure.value.completion_tokens == 900


def test_a_refusal_of_openai_is_a_failure_and_its_text_is_not_kept(libraries, choose):
    # OpenAI reports a refusal as "completed", in a part of its own.
    choose("openai")
    libraries.answer = openai_reply("{}")
    libraries.answer.output[-1].content.append(Made(type="refusal", refusal=PRIVATE))

    with pytest.raises(UnfinishedReply) as failure:
        model_client().generate("p")

    assert PRIVATE not in str(failure.value)


@pytest.mark.parametrize("name", ALL)
@pytest.mark.parametrize("reply", [f"<h1>{PRIVATE}</h1>", Made()], ids=["a web page", "empty"])
def test_a_reply_of_an_unknown_form_is_a_provider_failure(libraries, choose, name, reply):
    choose(name)
    libraries.answer = reply

    with pytest.raises(ProviderError) as failure:
        model_client().generate("p")

    assert PRIVATE not in "".join(traceback.format_exception(failure.value))


# --- failures ---


class Rejected(Exception):
    """The three libraries give an HTTP error a status_code, and it holds the request."""

    def __init__(self, status_code):
        super().__init__(f"wrong key {KEY} for {PRIVATE}")
        self.status_code = status_code


@pytest.mark.parametrize("name", ALL)
@pytest.mark.parametrize(("given", "kept"), [(401, 401), (429, 429), (None, None), (KEY, None)],
                         ids=["wrong key", "too many", "no response", "not a number"])
def test_a_failure_keeps_the_status_and_nothing_else(libraries, choose, name, given, kept):
    choose(name)
    libraries.answer = Rejected(given)

    with pytest.raises(ProviderError) as failure:
        model_client().generate(PRIVATE)

    error = failure.value
    assert error.status_code == kept
    assert error.__cause__ is None and error.__context__ is None
    shown = "".join(traceback.format_exception(error)) + repr(error) + repr(vars(error))
    assert KEY not in shown and PRIVATE not in shown


@pytest.mark.parametrize("name", ALL)
def test_a_call_that_does_not_end_is_stopped_and_cancelled(libraries, choose, monkeypatch, name):
    choose(name)
    started, cancelled = threading.Event(), threading.Event()

    async def never_ends():
        started.set()
        try:
            # Longer than the test may wait, but it does end if nothing cancels it.
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    libraries.answer = never_ends
    client = model_client()
    client.prepare()
    monkeypatch.setattr(load("provider_client"), "LATENCY_BUDGET", 1.0)

    begun = time.monotonic()
    with pytest.raises(ProviderTimeout):
        client.generate("p")

    assert time.monotonic() - begun < 30
    # An abandoned call would go on and be paid for.
    assert started.is_set() and cancelled.wait(30)


@pytest.mark.parametrize("name", ALL)
def test_a_client_can_be_prepared_and_closed_without_a_question(libraries, choose, name):
    choose(name)
    client = model_client()

    client.prepare()
    assert libraries.requests == []

    client.generate("p")
    client.close()
    assert libraries.closed == 1


@pytest.mark.parametrize("name", ALL)
def test_the_key_is_not_kept_where_it_could_be_printed(libraries, choose, name):
    choose(name)

    client = model_client()

    assert KEY not in repr(client) + repr(vars(client).keys())
    assert KEY not in [value for value in vars(client).values() if isinstance(value, str)]


# --- the service and the command line ---


@pytest.fixture
def database(tmp_path):
    path = tmp_path / "chunks.db"
    store = ChunkStore(str(path))
    store.replace_document(
        "finance/a.md", [Chunk("finance/a.md#000", "finance/a.md", "finance", "expense form")]
    )
    store.close()
    return str(path)


@pytest.fixture
def service(monkeypatch, tmp_path, database):
    for setting, value in WORKING.items():
        if setting != "GROQ_API_KEY":
            monkeypatch.setenv(setting, value)
    monkeypatch.setenv("QUERY_LOG_PATH", str(tmp_path / "queries.jsonl"))
    return lambda: TestClient(create_app(db_path=database))


@pytest.mark.parametrize("name", ALL)
def test_the_service_answers_with_the_chosen_provider(libraries, choose, service, name):
    provider = choose(name)
    libraries.answer = provider.reply(model_reply("finance/a.md#000"))

    with service() as client:
        login = client.post("/auth/login", json={"username": "alice", "password": "test-password"})
        headers = {"Authorization": f"Bearer {login.json()['token']}"}
        answer = client.post("/ask", json={"question": "expense form"}, headers=headers)

    assert answer.json()["answer"] == "Use the form."
    # One client for the whole service, and its connections are closed at the end.
    assert [made for made, _ in libraries.clients] == [name]
    assert libraries.closed


@pytest.mark.parametrize(("changes", "setting"), [
    ({"MODEL_PROVIDER": "zebra"}, "MODEL_PROVIDER"),
    ({"MODEL_NAME": ""}, "MODEL_NAME"),
    ({"MODEL_ADDRESS": "http://zebra.example.com"}, "MODEL_ADDRESS"),
    ({"ANTHROPIC_API_KEY": ""}, "ANTHROPIC_API_KEY"),
])
def test_a_wrong_model_setting_stops_startup_and_is_named(choose, service, changes, setting):
    choose("anthropic", **changes)

    with pytest.raises(RuntimeError, match=setting) as refused:
        with service():
            pass

    assert "zebra" not in str(refused.value)
    assert refused.value.__cause__ is None and refused.value.__context__ is None


@pytest.mark.parametrize("name", ALL)
def test_the_command_line_uses_the_chosen_provider(libraries, choose, database, capsys, name):
    provider = choose(name)
    libraries.answer = provider.reply(model_reply("finance/a.md#000"))

    code = cli.main(["ask", "--role", "finance", "--db", database, "--answer", "expense form"])

    assert (code, capsys.readouterr().out.splitlines()[0]) == (0, "Use the form.")
    assert [made for made, _ in libraries.clients] == [name]


def test_the_command_line_names_a_wrong_model_setting(choose, database, monkeypatch, capsys):
    choose("groq", MODEL_PROVIDER="zebra")

    code = cli.main(["ask", "--role", "finance", "--db", database, "--answer", "expense form"])

    shown = capsys.readouterr()
    assert code == 2 and "MODEL_PROVIDER" in shown.err
    assert "zebra" not in shown.err + shown.out
