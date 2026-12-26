"""The speed benchmark measures the model that the service uses (NFR-01, FR-23).

The service takes its model from MODEL_PROVIDER, MODEL_NAME and MODEL_ADDRESS. A speed that
was measured with another model says nothing about the service.

No test here can reach a provider: every provider's library is replaced by a stand-in.
"""

import json
from types import SimpleNamespace

import pytest

from eval import benchmark_latency as bl
from src.core.chunk_store import ChunkStore
from src.generation.groq_client import DEFAULT_MODEL, GROQ_ADDRESS
from src.generation.provider_client import ProviderClient
from src.ingestion.chunking import Chunk
from tests.hashes import hashed
from tests.test_measurement_gates import SlowProvider

KEYS = {
    "groq": "GROQ_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
    "openai": "OPENAI_API_KEY",
}
PAGES = {
    "new_hire": ("people-group/general-onboarding/start.md", "onboarding"),
    "hr": ("total-rewards/leave.md", "people"),
    "finance": ("finance/expenses.md", "finance"),
    "engineer": ("engineering/deploy.md", "engineering"),
}


@pytest.fixture
def benchmark(tmp_path, monkeypatch, capsys):
    """Run the whole command. Every question is noted as (provider, model, address)."""
    database = tmp_path / "chunks.db"
    store = ChunkStore(str(database))
    for case in bl.BENCHMARK_CASES:
        if case.answerable:
            page, department = PAGES[case.role]
            store.replace_document(page, [Chunk(f"{page}#000", page, department, case.question)])
    store.close()
    entry = hashed("invented-password")
    accounts = {role: {"password_hash": entry, "role": role} for role in PAGES}
    for name, value in {
        "API_TOKEN_SECRET": "benchmark-test-secret-that-is-long-enough",
        "API_LOCAL_ACCOUNTS": "1",
        "API_USERS_JSON": json.dumps(accounts),
        "BENCHMARK_PASSWORDS_JSON": json.dumps(dict.fromkeys(PAGES, "invented-password")),
        "CHUNK_DB_PATH": str(database),
    }.items():
        monkeypatch.setenv(name, value)
    for name in (*KEYS.values(), "MODEL_PROVIDER", "MODEL_NAME", "MODEL_ADDRESS"):
        monkeypatch.delenv(name, raising=False)

    asked = []
    make = ProviderClient.__init__

    def without_library(self, model, api_key, timeout, max_retries, _factory, base_url):
        def library(**_settings):
            if start.not_installed:
                raise ImportError("private details of this computer")
            self.address = base_url
            return SimpleNamespace(
                messages=None, responses=None, chat=SimpleNamespace(completions=None)
            )

        # The real start still runs, so the key and the address are checked as always.
        make(self, model, api_key, timeout, max_retries, library, base_url)

    def answer(self, prompt):
        provider = next(name for name, key in KEYS.items() if key == self.KEY_SETTING)
        asked.append((provider, self.model, self.address))
        return SlowProvider().generate(prompt)

    monkeypatch.setattr(ProviderClient, "__init__", without_library)
    monkeypatch.setattr(ProviderClient, "generate", answer)

    def start(**settings):
        for name, value in settings.items():
            monkeypatch.setenv(name, value)
        code = bl.main()
        text = capsys.readouterr().out
        return code, json.loads(text), text

    start.asked = asked
    start.not_installed = False
    return start


@pytest.mark.parametrize(
    "provider, name, model",
    [
        ("", "", DEFAULT_MODEL),
        ("groq", "some/other-model", "some/other-model"),
        ("anthropic", "claude-test-model", "claude-test-model"),
        ("openai", "gpt-test-model", "gpt-test-model"),
    ],
)
def test_the_benchmark_asks_and_names_the_model_in_the_settings(benchmark, provider, name, model):
    used = provider or "groq"
    # Only this provider's key is set, so the benchmark must not ask for another one.
    code, report, _text = benchmark(
        MODEL_PROVIDER=provider, MODEL_NAME=name, **{KEYS[used]: "not-a-real-key"}
    )
    assert (code, report.get("failures")) == (0, [])
    assert {(asked, its_model) for asked, its_model, _address in benchmark.asked} == {(used, model)}
    assert report["llm_invocations"] == len(benchmark.asked) > 0
    assert report["source"]["models"] == {"answering": model}
    assert report["measurement_conditions"]["client_configuration"]["model"] == model


@pytest.mark.parametrize(
    "address, used", [("https://models.example.com", "https://models.example.com"), ("", GROQ_ADDRESS)]
)
def test_the_benchmark_uses_the_address_in_the_settings(benchmark, address, used):
    benchmark(GROQ_API_KEY="not-a-real-key", MODEL_ADDRESS=address)
    assert {asked[2] for asked in benchmark.asked} == {used}


def test_the_report_does_not_speak_of_groq_when_another_provider_was_measured(benchmark):
    code, _report, text = benchmark(
        MODEL_PROVIDER="anthropic", MODEL_NAME="claude-test-model",
        ANTHROPIC_API_KEY="not-a-real-key",
    )
    assert code == 0
    assert "groq" not in text.lower()


@pytest.mark.parametrize("provider", KEYS)
def test_a_missing_key_is_named_before_anything_is_asked(benchmark, provider):
    others = {key: "not-a-real-key" for name, key in KEYS.items() if name != provider}
    code, report, _text = benchmark(MODEL_PROVIDER=provider, MODEL_NAME="some-model", **others)
    assert code == 2
    assert KEYS[provider] in " ".join(report["live_benchmark_blocked"])
    assert benchmark.asked == []


@pytest.mark.parametrize(
    "settings, named",
    [
        ({"MODEL_PROVIDER": "private-typo"}, "MODEL_PROVIDER"),
        ({"MODEL_PROVIDER": "anthropic"}, "MODEL_NAME"),
        ({"MODEL_ADDRESS": "https://user:private-password@example.com"}, "MODEL_ADDRESS"),
        ({"MODEL_ADDRESS": "http://private-host.example.com"}, "MODEL_ADDRESS"),
    ],
    ids=["unknown provider", "no model", "password in address", "not encrypted"],
)
def test_a_wrong_setting_stops_the_benchmark_and_shows_no_secret(benchmark, settings, named):
    keys = dict.fromkeys(KEYS.values(), "private-key")
    code, report, text = benchmark(**keys, **settings)
    assert code == 2
    assert named in " ".join(report["live_benchmark_blocked"])
    assert "private" not in text
    assert benchmark.asked == []


def test_a_provider_whose_package_is_missing_stops_the_benchmark(benchmark):
    benchmark.not_installed = True
    code, report, text = benchmark(
        MODEL_PROVIDER="openai", MODEL_NAME="gpt-test-model", OPENAI_API_KEY="private-key"
    )
    assert code == 2
    assert "requirements-providers.txt" in " ".join(report["live_benchmark_blocked"])
    assert "private" not in text
