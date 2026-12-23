"""The ingest command must not leave a database behind when it cannot run at all."""

from src import cli


def test_missing_manifest_does_not_leave_a_new_database(tmp_path, monkeypatch):
    database = tmp_path / "chunks.db"
    monkeypatch.setattr(cli, "MANIFEST_PATH", tmp_path / "missing.csv")

    # The manifest is checked before the store is opened, so the run reports the fault
    # instead of creating an empty database as a side effect of failing.
    assert cli.main(["ingest", "--db", str(database)]) != 0
    assert not database.exists()
