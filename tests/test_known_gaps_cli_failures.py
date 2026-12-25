"""Record CLI failures that can expose secrets or leave users with a traceback."""

import hashlib

import pytest

from src import cli
from src.core.chunk_store import ChunkStore
from src.ingestion.chunking import Chunk


@pytest.fixture
def database(tmp_path):
    path = str(tmp_path / "chunks.db")
    store = ChunkStore(path)
    try:
        store.replace_document(
            "company/policy.md",
            [Chunk("company/policy.md#000", "company/policy.md", "general", "leave policy")],
        )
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


def test_corrupt_database_pages_return_a_clean_error(tmp_path, capsys):
    # SQLite validates lazily. A file whose header is intact but whose pages are damaged
    # opens without complaint and only fails when a page is actually read, so the error
    # surfaces at query time rather than at open time. Without this test the guard on the
    # query is never exercised and looks like protection without being any: a mutation
    # check that removed it passed the whole suite.
    path = tmp_path / "corrupt.db"
    store = ChunkStore(str(path))
    try:
        # Enough rows to spill past the first page, so there is a page left to damage.
        store.replace_document(
            "policy",
            [Chunk(f"policy#{index:03}", "policy", "general", "leave " * 100) for index in range(400)],
        )
    finally:
        store.close()
    raw = bytearray(path.read_bytes())
    raw[4096:8192] = b"\xff" * 4096
    path.write_bytes(bytes(raw))

    code = cli.main(["ask", "--role", "new_hire", "--db", str(path), "leave"])

    captured = capsys.readouterr()
    assert code != 0
    assert captured.out == ""
    assert captured.err


def test_invalid_database_returns_a_clean_error(tmp_path, capsys):
    path = tmp_path / "invalid.db"
    path.write_bytes(b"This is not a SQLite database.")

    code = cli.main(["ask", "--role", "new_hire", "--db", str(path), "leave"])

    captured = capsys.readouterr()
    assert code != 0
    assert captured.out == ""
    assert captured.err


def _manifest_row(path, source_path, department, text):
    """Write one page and the manifest that lists it, and return the manifest path."""
    page = path / "data" / department / source_path
    page.parent.mkdir(parents=True, exist_ok=True)
    page.write_text(text, encoding="utf-8")
    checksum = hashlib.sha256(page.read_bytes().replace(b"\r\n", b"\n")).hexdigest()
    manifest = path / "manifest.csv"
    manifest.write_text(
        f"source_path,department,sha256\n{source_path},{department},{checksum}\n",
        encoding="utf-8",
    )
    return manifest


def test_ingest_into_an_invalid_database_returns_a_clean_error(tmp_path, monkeypatch, capsys):
    # The same fault as the ask command's, which already reports it: a --db that names a
    # file SQLite cannot open. The ingest command raised the driver's DatabaseError
    # straight at the user, and that message quotes the path it was given.
    manifest = _manifest_row(tmp_path, "people-group/leave.md", "people", "Ask your manager.\n")
    monkeypatch.setattr(cli, "MANIFEST_PATH", manifest)
    monkeypatch.setattr(cli, "DATA_ROOT", tmp_path / "data")
    invalid = tmp_path / "invalid.db"
    invalid.write_bytes(b"This is not a SQLite database.")

    code = cli.main(["ingest", "--db", str(invalid)])

    captured = capsys.readouterr()
    assert code != 0
    assert captured.out == ""
    assert captured.err


def test_ingest_with_a_malformed_manifest_returns_a_clean_error(tmp_path, monkeypatch, capsys):
    # ingest() now refuses a manifest whose header is missing a column, so that a
    # well-formed-looking file cannot read as "no rows" and report a successful run of
    # nothing. That refusal reached the user as a traceback, which is the same fault
    # dressed differently: the command failed without saying so in a usable way.
    manifest = tmp_path / "manifest.csv"
    manifest.write_text("wrong,headers\n", encoding="utf-8")
    monkeypatch.setattr(cli, "MANIFEST_PATH", manifest)
    monkeypatch.setattr(cli, "DATA_ROOT", tmp_path / "data")

    code = cli.main(["ingest", "--db", str(tmp_path / "chunks.db")])

    captured = capsys.readouterr()
    assert code != 0
    assert captured.out == ""
    assert captured.err


def test_ingest_with_a_missing_page_returns_a_clean_error(tmp_path, monkeypatch, capsys):
    # A page listed in the manifest but absent from data/ must never be skipped silently,
    # so ingest() lets the read fail. The command then printed a FileNotFoundError whose
    # message is a filesystem path built from manifest content.
    manifest = _manifest_row(tmp_path, "people-group/leave.md", "people", "Ask your manager.\n")
    monkeypatch.setattr(cli, "MANIFEST_PATH", manifest)
    # Point at a data root that does not hold the page the manifest lists.
    monkeypatch.setattr(cli, "DATA_ROOT", tmp_path / "elsewhere")

    code = cli.main(["ingest", "--db", str(tmp_path / "chunks.db")])

    captured = capsys.readouterr()
    assert code != 0
    assert captured.out == ""
    assert captured.err


def test_ingest_with_no_manifest_returns_a_clean_error(tmp_path, monkeypatch, capsys):
    # Checked before the store is opened, so a missing manifest cannot create a database
    # as a side effect of a run that was always going to fail.
    monkeypatch.setattr(cli, "MANIFEST_PATH", tmp_path / "absent.csv")
    monkeypatch.setattr(cli, "DATA_ROOT", tmp_path / "data")
    db = tmp_path / "chunks.db"

    code = cli.main(["ingest", "--db", str(db)])

    captured = capsys.readouterr()
    assert code != 0
    assert captured.out == ""
    assert captured.err
    assert not db.exists()
