"""Record CLI failures that can expose secrets or leave users with a traceback."""

import pytest

from src import cli
from src.core.chunk_store import ChunkStore
from src.ingestion.chunking import Chunk


@pytest.fixture
def database(tmp_path):
    path = str(tmp_path / "chunks.db")
    store = ChunkStore(path)
    try:
        store.replace_document("policy", [Chunk("policy#000", "policy", "general", "leave policy")])
    finally:
        store.close()
    return path


def test_provider_failure_does_not_print_credentials(database, capsys):
    secret = "fake-api-credential"

    class FailingClient:
        def generate(self, _prompt):
            raise RuntimeError(f"Request rejected with credential {secret}")

    code = cli.main(
        ["ask", "--role", "new_hire", "--db", database, "--answer", "leave"],
        client_factory=FailingClient,
    )

    captured = capsys.readouterr()
    assert code != 0
    assert secret not in captured.out + captured.err


def test_provider_startup_failure_returns_a_clean_error(database, capsys):
    def unavailable_provider():
        raise RuntimeError("Provider initialization failed")

    code = cli.main(
        ["ask", "--role", "new_hire", "--db", database, "--answer", "leave"],
        client_factory=unavailable_provider,
    )

    captured = capsys.readouterr()
    assert code != 0
    assert captured.out == ""
    assert captured.err


@pytest.mark.xfail(strict=True, reason="An invalid database file raises an uncaught SQLite error")
def test_invalid_database_returns_a_clean_error(tmp_path, capsys):
    path = tmp_path / "invalid.db"
    path.write_bytes(b"This is not a SQLite database.")

    code = cli.main(["ask", "--role", "new_hire", "--db", str(path), "leave"])

    captured = capsys.readouterr()
    assert code != 0
    assert captured.out == ""
    assert captured.err
