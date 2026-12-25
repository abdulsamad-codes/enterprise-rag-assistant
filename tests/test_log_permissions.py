"""Only the account that runs the service may read its log (NFR-09, NFR-11).

The log says who asked what and who was shown which page. Windows has no such file modes: there
the files get the rights of the folder, so the administrator must restrict that.
"""

import os
import stat
import time

import pytest

from src.core.query_log import QueryLogger, log_files

pytestmark = pytest.mark.skipif(os.name == "nt", reason="Windows has no file modes")


@pytest.fixture(autouse=True, params=[0o000, 0o022], ids=["open system", "usual system"])
def umask(request):
    before = os.umask(request.param)
    yield
    os.umask(before)


@pytest.fixture
def path(tmp_path):
    return tmp_path / "logs" / "queries.jsonl"


def mode(path):
    return stat.S_IMODE(path.stat().st_mode)


def write(path):
    logger = QueryLogger(path)
    logger.record_sign_in(user="alice", status="success", request_id="1")
    logger.close()


def test_a_new_log_and_its_folder_are_private(path):
    write(path)

    assert mode(path.parent) == 0o700
    assert {file.name: mode(file) for file in path.parent.iterdir()} == {
        "queries.jsonl": 0o600, ".queries.jsonl.lock": 0o600,
    }


def test_a_new_log_is_private_from_its_first_moment(path, monkeypatch):
    # Made open and restricted afterwards, somebody could open it in between and keep reading.
    monkeypatch.setattr(os, "chmod", lambda *_args, **_more: None)
    monkeypatch.setattr(os, "fchmod", lambda *_args: None)

    write(path)

    assert mode(path) == 0o600


def test_a_log_from_an_earlier_version_becomes_private(path):
    path.parent.mkdir()
    older = path.with_name("queries.jsonl.2026-01-01")
    for file in (path, older):
        file.write_text("", encoding="utf-8")
        file.chmod(0o644)

    write(path)

    assert (mode(path), mode(older)) == (0o600, 0o600)


def test_the_rights_of_an_existing_folder_are_left_alone(path):
    # It may be a shared folder such as /var/log, which is not ours to close.
    path.parent.mkdir()
    path.parent.chmod(0o755)

    write(path)

    assert mode(path.parent) == 0o755


def test_the_new_file_of_the_next_day_is_private_too(path):
    write(path)
    yesterday = time.time() - 24 * 3600
    os.utime(path, (yesterday, yesterday))

    write(path)

    files = log_files(path)
    assert len(files) == 2
    assert [mode(file) for file in files] == [0o600, 0o600]
