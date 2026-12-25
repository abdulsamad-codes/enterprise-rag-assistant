"""How many search results are used for an answer, in the service and on the command line."""

import pytest
from fastapi.testclient import TestClient

from src import cli
from src.api.app import create_app
from src.api.auth import TokenAuth
from src.core.chunk_store import ChunkStore
from src.generation.answer import Completion
from src.ingestion.chunking import Chunk
from tests.hashes import hashed
from tests.replies import model_reply

SECRET = "test-only-signing-secret-at-least-32-bytes"


# The folder that the path rules give each department.
FOLDERS = {"general": "company", "finance": "finance"}


def page(number, department, text):
    name = f"{FOLDERS[department]}/{number:02}.md"
    return Chunk(f"{name}#000", name, department, text, name)


# Finance pages match better, so without the mask they would take every place.
CHUNKS = [page(n, "general", f"holiday rules part{n}") for n in range(12)] + [
    page(n, "finance", "holiday holiday holiday") for n in range(12)
]


def test_the_service_sends_the_ten_best_permitted_results_to_the_model(tmp_path, monkeypatch):
    monkeypatch.setenv("QUERY_LOG_PATH", str(tmp_path / "queries.jsonl"))
    prompts = []

    class Provider:
        def generate(self, prompt):
            prompts.append(prompt)
            return Completion(model_reply("company/00.md#000", answer="Yes."))

    auth = TokenAuth(SECRET, {"alice": (hashed("test-password"), "new_hire")})
    app = create_app(chunks=CHUNKS, client_factory=Provider, auth=auth)
    with TestClient(app) as client:
        token = client.post(
            "/auth/login", json={"username": "alice", "password": "test-password"}
        ).json()["token"]
        reply = client.post(
            "/ask", json={"question": "holiday"}, headers={"Authorization": f"Bearer {token}"}
        )

    assert reply.json()["found"] is True
    prompt, = prompts
    sent = [chunk.chunk_id for chunk in CHUNKS if chunk.chunk_id in prompt]
    assert len(sent) == 10
    assert all(chunk_id.startswith("company/") for chunk_id in sent)


@pytest.mark.parametrize(("extra", "expected"), [((), 10), (("--k", "3"), 3)])
def test_the_command_line_shows_the_same_number_unless_told_otherwise(
    tmp_path, capsys, extra, expected
):
    database = tmp_path / "chunks.db"
    store = ChunkStore(str(database))
    for chunk in CHUNKS:
        store.replace_document(chunk.document_id, [chunk])
    store.close()

    assert cli.main(["ask", "--role", "new_hire", "--db", str(database), *extra, "holiday"]) == 0

    shown = [line for line in capsys.readouterr().out.splitlines() if "#000" in line]
    assert len(shown) == expected
