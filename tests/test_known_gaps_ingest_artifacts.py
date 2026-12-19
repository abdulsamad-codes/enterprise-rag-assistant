"""Record a database artifact left by a failed initial ingestion."""

from contextlib import suppress

import pytest

from src import cli


@pytest.mark.xfail(strict=True, reason="A missing manifest leaves a new empty database behind")
def test_missing_manifest_does_not_leave_a_new_database(tmp_path, monkeypatch):
    database = tmp_path / "chunks.db"
    monkeypatch.setattr(cli, "MANIFEST_PATH", tmp_path / "missing.csv")

    # Accept either an exception or an error return while checking the database artifact.
    with suppress(FileNotFoundError):
        cli.main(["ingest", "--db", str(database)])

    assert not database.exists()
