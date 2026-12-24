"""The pages that describe the API are off unless API_DOCS=1 switches them on."""

import pytest
from fastapi.testclient import TestClient

from src.api.app import create_app
from src.api.auth import TokenAuth
from src.ingestion.chunking import Chunk
from tests.hashes import hashed

# The last one is a helper page that the framework adds next to /docs.
PAGES = ["/docs", "/redoc", "/openapi.json", "/docs/oauth2-redirect"]


class NoAnswer:
    def generate(self, _prompt):
        raise AssertionError("the model must not be called")


@pytest.fixture(autouse=True)
def environment(monkeypatch, tmp_path):
    # The computer that runs the tests may have the setting switched on.
    monkeypatch.delenv("API_DOCS", raising=False)
    monkeypatch.setenv("QUERY_LOG_PATH", str(tmp_path / "queries.jsonl"))


def build():
    return create_app(
        chunks=[Chunk("general/a.md#000", "general/a.md", "general", "holiday form")],
        client_factory=NoAnswer,
        auth=TokenAuth("test-only-signing-secret-at-least-32-bytes",
                       {"alice": (hashed("test-password"), "hr")}),
    )


# An empty line in a settings file means off, as for API_LOCAL_ACCOUNTS.
@pytest.mark.parametrize("value", [None, "", "0"])
@pytest.mark.parametrize("page", PAGES)
def test_a_page_is_missing_unless_it_is_switched_on(monkeypatch, page, value):
    if value is not None:
        monkeypatch.setenv("API_DOCS", value)

    with TestClient(build()) as client:
        reply = client.get(page)
        unknown = client.get("/no-such-page")

    assert reply.status_code == 404
    # The same reply as any wrong address, so it does not hint at a switched-off page.
    assert reply.json() == unknown.json()


@pytest.mark.parametrize("page", PAGES)
def test_a_page_is_served_when_it_is_switched_on(monkeypatch, page):
    monkeypatch.setenv("API_DOCS", "1")

    with TestClient(build()) as client:
        assert client.get(page).status_code == 200


def test_the_description_is_complete_when_it_is_switched_on(monkeypatch):
    monkeypatch.setenv("API_DOCS", "1")

    with TestClient(build()) as client:
        assert {"/ask", "/auth/login"} <= set(client.get("/openapi.json").json()["paths"])


@pytest.mark.parametrize("value", ["00", " ", "true", "yes", "on", "01", "1 ", " 1", "2", "zebra"])
def test_any_other_value_stops_startup_and_the_setting_is_named(monkeypatch, value):
    monkeypatch.setenv("API_DOCS", value)

    with pytest.raises(RuntimeError) as caught:
        with TestClient(build()):
            pass

    assert "API_DOCS" in str(caught.value)
    assert "zebra" not in str(caught.value)
    # The server prints attached errors too, and they could quote the value.
    assert caught.value.__cause__ is None and caught.value.__context__ is None


@pytest.mark.parametrize("value", [None, "", "0", "1"])
def test_the_rest_of_the_service_does_not_depend_on_the_setting(monkeypatch, value):
    if value is not None:
        monkeypatch.setenv("API_DOCS", value)

    with TestClient(build()) as client:
        assert client.get("/health").json() == {"status": "ok"}
        assert client.post("/ask", json={"question": "holiday"}).status_code == 401
