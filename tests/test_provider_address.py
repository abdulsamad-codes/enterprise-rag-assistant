"""The real libraries send a request only to the address we checked, with only our key (FR-23).

checked_address() looks at the address once, before the first question. These tests make sure
that nothing changes it afterwards: not a redirect, and not a setting that a library reads
by itself. Two HTTP servers on this machine, no real key and no internet.
"""

import importlib.util
import json
import socketserver
import threading
import traceback
from types import SimpleNamespace as Made

import pytest

from src.generation.model_client import model_client
from src.generation.provider import ProviderError
from src.generation.provider_client import only_as_checked

KEY = "test-key-not-real"
PRIVATE = "PRIVATE-SALARY-TABLE"
# provider: (its key setting, the end of its address)
PROVIDERS = {
    "groq": ("GROQ_API_KEY", ""),
    "anthropic": ("ANTHROPIC_API_KEY", ""),
    "openai": ("OPENAI_API_KEY", "/v1"),
}
ALL = [
    pytest.param(name, marks=pytest.mark.skipif(
        importlib.util.find_spec(name) is None,
        reason=f"{name} is not installed (requirements-providers.txt)",
    ))
    for name in PROVIDERS
]


class _Handler(socketserver.StreamRequestHandler):
    def handle(self):
        # Counted before anything is read: even an empty connection is one too many.
        self.server.connections += 1
        try:
            while first := self.rfile.readline().decode():
                self._answer(first)
        except OSError:
            pass

    def _answer(self, first):
        headers = []
        while (line := self.rfile.readline()) not in (b"\r\n", b""):
            name, _, value = line.decode().partition(":")
            headers.append((name.lower(), value.strip()))
        self.rfile.read(int(dict(headers).get("content-length", 0)))
        self.server.requests.append(headers)
        status, more = self.server.answer
        body = json.dumps({"error": {"message": f"{KEY} {PRIVATE}"}}).encode()
        lines = [f"HTTP/1.1 {status} X", "Content-Type: application/json",
                 f"Content-Length: {len(body)}", *more, "", ""]
        self.wfile.write("\r\n".join(lines).encode() + body)


class _Server(socketserver.ThreadingTCPServer):
    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), _Handler)
        self.connections, self.requests, self.answer = 0, [], (401, [])
        self.address = f"127.0.0.1:{self.server_address[1]}"
        threading.Thread(target=self.serve_forever, args=(0.05,), daemon=True).start()


@pytest.fixture
def servers(monkeypatch):
    # A proxy configured on the machine must not receive these requests.
    monkeypatch.setenv("NO_PROXY", "*")
    with _Server() as checked, _Server() as elsewhere:
        yield checked, elsewhere
        checked.shutdown()
        elsewhere.shutdown()


@pytest.fixture
def client(servers, monkeypatch):
    """Makes the client of one provider from the settings, as a customer does it."""

    def make(name):
        key_setting, path = PROVIDERS[name]
        monkeypatch.setenv("MODEL_PROVIDER", name)
        monkeypatch.setenv("MODEL_NAME", "the-model")
        monkeypatch.setenv("MODEL_ADDRESS", f"http://{servers[0].address}{path}")
        monkeypatch.setenv(key_setting, KEY)
        return model_client()

    return make


@pytest.mark.parametrize("missing", ["_client", "follow_redirects", "_custom_headers", "_mounts"])
def test_a_library_that_changed_these_parts_is_not_used_without_the_protection(missing):
    http = Made(follow_redirects=True, _mounts={})
    sdk = Made(_client=http, _custom_headers={}, base_url=Made(scheme="http"))
    delattr(sdk if hasattr(sdk, missing) else http, missing)

    with pytest.raises(AttributeError):
        only_as_checked(sdk)


# 307 and 308 repeat the whole request at the new address. The others send a request without
# the question, but that address was not checked either.
@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
@pytest.mark.parametrize("name", ALL)
def test_a_redirect_is_a_failure_and_nothing_reaches_the_new_address(
    servers, client, name, status
):
    checked, elsewhere = servers
    checked.answer = (status, [f"Location: http://{elsewhere.address}/{PRIVATE}"])

    with pytest.raises(ProviderError) as failure:
        client(name).generate(PRIVATE)

    assert elsewhere.connections == 0
    assert len(checked.requests) == 1
    assert failure.value.status_code == status
    shown = "".join(traceback.format_exception(failure.value)) + repr(vars(failure.value))
    assert KEY not in shown and PRIVATE not in shown and elsewhere.address not in shown


@pytest.mark.parametrize("name", ALL)
def test_a_redirect_to_the_same_server_is_refused_too(servers, client, name):
    checked, _elsewhere = servers
    checked.answer = (307, ["Location: /another/path"])

    with pytest.raises(ProviderError):
        client(name).generate("p")

    assert len(checked.requests) == 1


@pytest.mark.parametrize("name", ALL)
def test_the_librarys_header_setting_adds_no_key_and_changes_no_header(
    servers, client, monkeypatch, name
):
    checked, _elsewhere = servers
    with pytest.raises(ProviderError):
        client(name).generate("p")
    monkeypatch.setenv(
        f"{name.upper()}_CUSTOM_HEADERS",
        "Authorization: Bearer zebra\nX-Api-Key: zebra\nHost: zebra.invalid\nX-Zebra: 1",
    )

    with pytest.raises(ProviderError):
        client(name).generate("p")

    before, after = checked.requests
    assert ("authorization", f"Bearer {KEY}") in after
    assert after == before


@pytest.mark.parametrize("setting", ["HTTP_PROXY", "ALL_PROXY"])
@pytest.mark.parametrize("name", ALL)
def test_a_request_to_this_machine_does_not_go_through_a_proxy(
    servers, client, monkeypatch, name, setting
):
    # http is allowed only on the same machine, because there nobody else can read it. A proxy
    # would receive the key, the question and the documents without encryption.
    checked, elsewhere = servers
    monkeypatch.delenv("NO_PROXY")
    monkeypatch.setenv(setting, f"http://{elsewhere.address}")

    with pytest.raises(ProviderError):
        client(name).generate("p")

    assert elsewhere.connections == 0
    assert len(checked.requests) == 1


@pytest.mark.parametrize("name", ALL)
def test_a_provider_on_the_internet_is_still_reached_through_the_company_proxy(
    servers, client, monkeypatch, name
):
    # Many company networks allow no other way out. The proxy sees only the host name.
    checked, elsewhere = servers
    made = client(name)
    monkeypatch.delenv("NO_PROXY")
    monkeypatch.setenv("HTTPS_PROXY", f"http://{elsewhere.address}")
    monkeypatch.setenv("MODEL_ADDRESS", "https://provider.invalid")

    with pytest.raises(ProviderError):
        model_client().generate(PRIVATE)

    assert made is not None and checked.connections == 0
    assert elsewhere.connections >= 1
