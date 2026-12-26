"""The service delivers the finished chat page itself, with strict rules for the browser.

PAGE_DIR names the folder that `npm run build` writes. Without it the service has no page.
A wrong folder must stop the start: it could hold a key file, and everything in it would be public.
"""

import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src.api.app import create_app
from src.api.auth import TokenAuth
from src.ingestion.chunking import Chunk
from tests.hashes import hashed

BUILT = Path(__file__).resolve().parents[1] / "ui" / "dist"

INDEX = b'<!doctype html><script type="module" src="/assets/index-Ab_1-x.js"></script>'
FILES = {
    "index.html": INDEX,
    "icon.svg": b"<svg xmlns='http://www.w3.org/2000/svg'/>",
    "assets/index-Ab_1-x.js": b"console.log('page')",
    "assets/index-Cd2.css": b"body { margin: 0 }",
    "assets/plex-Ef3.woff2": b"wOF2\x00\xff",
}
# Written out here and not taken from the code, so loosening a rule there fails a test.
POLICY = {
    "default-src": "'none'",
    "script-src": "'self'",
    "style-src": "'self'",
    "font-src": "'self'",
    "img-src": "'self'",
    "connect-src": "'self'",
    "form-action": "'self'",
    "base-uri": "'none'",
    "frame-ancestors": "'none'",
}
ADDRESSES = ["/", "/icon.svg", "/assets/index-Ab_1-x.js", "/assets/index-Cd2.css", "/assets/plex-Ef3.woff2"]


class NoAnswer:
    def generate(self, _prompt):
        raise AssertionError("the model must not be called")


@pytest.fixture(autouse=True)
def environment(monkeypatch, tmp_path):
    monkeypatch.delenv("PAGE_DIR", raising=False)
    monkeypatch.delenv("API_DOCS", raising=False)
    monkeypatch.setenv("QUERY_LOG_PATH", str(tmp_path / "queries.jsonl"))


@pytest.fixture
def folder(tmp_path):
    built = tmp_path / "zebra-dist"
    for name, content in FILES.items():
        path = built / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    return built


@pytest.fixture
def page(monkeypatch, folder):
    monkeypatch.setenv("PAGE_DIR", str(folder))
    with TestClient(build()) as client:
        yield client


def build():
    return create_app(
        chunks=[Chunk("general/a.md#000", "general/a.md", "general", "holiday form")],
        client_factory=NoAnswer,
        auth=TokenAuth("test-only-signing-secret-at-least-32-bytes",
                       {"alice": (hashed("test-password"), "hr")}),
    )


def refused_start():
    """Start the service, expect a refusal, and return its message."""
    with pytest.raises(RuntimeError) as caught:
        with TestClient(build()):
            pass
    # The server prints attached errors too, and they could quote the path.
    assert caught.value.__cause__ is None and caught.value.__context__ is None
    assert "PAGE_DIR" in str(caught.value)
    assert "zebra" not in str(caught.value)
    return str(caught.value)


# --- Off unless asked for -------------------------------------------------------------------


@pytest.mark.parametrize("value", [None, ""])
@pytest.mark.parametrize("address", ["/", "/index.html", "/icon.svg"])
def test_without_the_setting_there_is_no_page(monkeypatch, value, address):
    if value is not None:
        monkeypatch.setenv("PAGE_DIR", value)

    with TestClient(build()) as client:
        reply = client.get(address)
        unknown = client.get("/no-such-page")

    assert reply.status_code == 404
    assert reply.json() == unknown.json()


# --- What is delivered ----------------------------------------------------------------------


def test_the_page_is_the_first_address(page):
    reply = page.get("/")

    assert reply.status_code == 200
    assert reply.content == INDEX


# The types are fixed in our code. Python would ask Windows for them, and a program installed
# there can change the type of .js. With "nosniff" the browser then refuses to run the page.
@pytest.mark.parametrize("address, kind", [
    ("/", "text/html; charset=utf-8"),
    ("/icon.svg", "image/svg+xml"),
    ("/assets/index-Ab_1-x.js", "text/javascript; charset=utf-8"),
    ("/assets/index-Cd2.css", "text/css; charset=utf-8"),
    ("/assets/plex-Ef3.woff2", "font/woff2"),
])
def test_every_file_arrives_unchanged_with_its_type(page, address, kind):
    reply = page.get(address)

    assert reply.status_code == 200
    assert reply.headers["content-type"] == kind
    assert reply.content == FILES[address[1:] or "index.html"]


def test_the_type_of_a_file_does_not_depend_on_the_computer(monkeypatch, folder):
    import mimetypes

    monkeypatch.setattr(mimetypes, "guess_type", lambda *_a, **_k: ("text/plain", None))
    monkeypatch.setenv("PAGE_DIR", str(folder))

    with TestClient(build()) as client:
        assert client.get("/assets/index-Ab_1-x.js").headers["content-type"].startswith("text/javascript")


def test_a_monitor_may_ask_for_the_headers_only(page):
    reply = page.head("/")

    assert reply.status_code == 200
    assert reply.content == b""


# --- The rules for the browser --------------------------------------------------------------


@pytest.mark.parametrize("address", ADDRESSES)
def test_every_file_carries_the_strict_policy(page, address):
    values = page.get(address).headers.get_list("content-security-policy")

    assert len(values) == 1
    rules = [rule.strip().split(" ", 1) for rule in values[0].split(";") if rule.strip()]
    assert len(rules) == len(dict(rules))  # A browser ignores the second of two equal rules.
    assert dict(rules) == POLICY


@pytest.mark.parametrize("address", ADDRESSES)
def test_every_file_carries_the_other_protections(page, address):
    headers = page.get(address).headers

    assert headers["x-content-type-options"] == "nosniff"
    assert headers["referrer-policy"] == "no-referrer"
    # For browsers that do not know frame-ancestors.
    assert headers["x-frame-options"] == "DENY"


# After an update, an old first page would ask for files that are gone: a white screen.
@pytest.mark.parametrize("address", ["/", "/icon.svg"])
def test_the_browser_asks_again_for_files_whose_name_stays(page, address):
    assert page.get(address).headers["cache-control"] == "no-cache"


# These names change with their content, so a kept copy can never be out of date.
@pytest.mark.parametrize("address", [a for a in ADDRESSES if a.startswith("/assets/")])
def test_the_browser_keeps_files_whose_name_changes(page, address):
    assert page.get(address).headers["cache-control"] == "public, max-age=31536000, immutable"


# --- Nothing else is reachable --------------------------------------------------------------


@pytest.mark.parametrize("address", [
    "/index.html",
    "/assets",
    "/assets/",
    "/assets/no-such-file.js",
    "/ASSETS/index-Cd2.css",
    "/%2e%2e/secret.txt",
    "/assets/%2e%2e/%2e%2e/secret.txt",
    "/assets/..%2f..%2fsecret.txt",
    "/assets/..%5c..%5csecret.txt",
    "/assets/index-Cd2.css%00",
    "/assets/index-Cd2.css::$DATA",
])
def test_every_other_address_is_unknown(page, folder, address):
    (folder.parent / "secret.txt").write_text("the secret", encoding="utf-8")

    reply = page.get(address, follow_redirects=False)

    assert reply.status_code == 404
    assert reply.json() == {"detail": "Not Found"}


def test_a_file_added_later_is_not_delivered(page, folder):
    # Only what was checked at the start is public.
    (folder / "assets" / "later.js").write_text("late", encoding="utf-8")
    (folder / "index.html").write_text("changed", encoding="utf-8")

    assert page.get("/assets/later.js").status_code == 404
    assert page.get("/").content == INDEX


def test_the_service_answers_as_before(page):
    assert page.get("/health").json() == {"status": "ok"}
    assert page.post("/ask", json={"question": "holiday"}).status_code == 401
    assert page.get("/auth/ways").json() == {"password": True, "company": False}
    assert page.get("/docs").status_code == 404
    signed_in = page.post("/auth/login", json={"username": "alice", "password": "test-password"})
    assert signed_in.status_code == 200


def test_the_page_is_not_in_the_description_of_the_api(monkeypatch, folder):
    monkeypatch.setenv("PAGE_DIR", str(folder))
    monkeypatch.setenv("API_DOCS", "1")

    with TestClient(build()) as client:
        paths = client.get("/openapi.json").json()["paths"]
        assert client.get("/docs").status_code == 200

    assert "/ask" in paths
    assert not {"/", "/icon.svg"} & set(paths)
    assert not [path for path in paths if path.startswith("/assets")]


# --- A wrong folder stops the start ---------------------------------------------------------


def test_a_missing_folder_stops_the_start(monkeypatch, tmp_path):
    monkeypatch.setenv("PAGE_DIR", str(tmp_path / "zebra-missing"))
    refused_start()


def test_a_file_instead_of_a_folder_stops_the_start(monkeypatch, folder):
    monkeypatch.setenv("PAGE_DIR", str(folder / "index.html"))
    refused_start()


def test_a_folder_without_the_first_page_stops_the_start(monkeypatch, folder):
    (folder / "index.html").unlink()
    monkeypatch.setenv("PAGE_DIR", str(folder))
    refused_start()


@pytest.mark.parametrize("name", [
    ".env",
    "package.json",
    "notes.md",
    "chunks.db",
    "other.html",
    "assets/.env",
    "assets/index-Ab_1-x.js.map",
    "assets/other.html",
    "assets/more/deep.js",
    "src/main.js",
    "assets/{name}.js",
    "assets/two words.js",
])
def test_a_folder_with_anything_else_stops_the_start(monkeypatch, folder, name):
    extra = folder / name
    extra.parent.mkdir(parents=True, exist_ok=True)
    extra.write_text("not part of the page", encoding="utf-8")
    monkeypatch.setenv("PAGE_DIR", str(folder))

    refused_start()


def test_the_source_folder_of_the_page_is_refused(monkeypatch):
    # The likeliest mistake: ui instead of ui/dist. It has an index.html as well.
    monkeypatch.setenv("PAGE_DIR", str(BUILT.parent))
    assert (BUILT.parent / "index.html").is_file()
    refused_start()


def test_a_link_inside_the_folder_stops_the_start(monkeypatch, folder, tmp_path):
    secret = tmp_path / "secret.js"
    secret.write_text("the secret", encoding="utf-8")
    try:
        os.symlink(secret, folder / "assets" / "linked.js")
    except OSError:
        pytest.skip("this account may not create links")
    monkeypatch.setenv("PAGE_DIR", str(folder))

    refused_start()


def test_an_assets_folder_that_is_a_link_stops_the_start(monkeypatch, folder, tmp_path):
    elsewhere = tmp_path / "elsewhere"
    (folder / "assets").rename(elsewhere)
    if os.name == "nt":
        # Windows lets every account make this kind of link.
        import _winapi
        _winapi.CreateJunction(str(elsewhere), str(folder / "assets"))
    else:
        os.symlink(elsewhere, folder / "assets", target_is_directory=True)
    monkeypatch.setenv("PAGE_DIR", str(folder))

    refused_start()


# --- The real page --------------------------------------------------------------------------


@pytest.mark.skipif(not (BUILT / "index.html").is_file(), reason="the page is not built (npm run build)")
def test_the_finished_page_is_accepted_and_complete(monkeypatch):
    import re

    monkeypatch.setenv("PAGE_DIR", str(BUILT))
    with TestClient(build()) as client:
        first = client.get("/").text
        used = re.findall(r'(?:src|href)="([^"]+)"', first)
        assert len(used) >= 3
        for address in used:
            assert client.get(address).status_code == 200, address
        # The policy forbids these, so a page that needs them would stay white.
        assert not re.search(r"<script(?![^>]*\bsrc=)|<style|\sstyle=|\son\w+=", first)
