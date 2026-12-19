"""Strict specifications for helpful command line guidance."""

import pytest

from src import cli


@pytest.mark.xfail(strict=True, reason="Ask help does not list the supported roles")
def test_ask_help_lists_supported_roles(capsys):
    with pytest.raises(SystemExit) as exit_info:
        cli.main(["ask", "--help"])

    assert exit_info.value.code == 0
    help_text = capsys.readouterr().out
    for role in ("new_hire", "hr", "finance", "engineer"):
        assert role in help_text


@pytest.mark.xfail(strict=True, reason="An unknown role error gives no list of valid roles")
def test_unknown_role_error_suggests_supported_roles(tmp_path, capsys):
    code = cli.main(["ask", "--role", "admin", "--db", str(tmp_path / "missing.db"), "policy"])

    captured = capsys.readouterr()
    assert code == 2
    assert captured.out == ""
    for role in ("new_hire", "hr", "finance", "engineer"):
        assert role in captured.err
