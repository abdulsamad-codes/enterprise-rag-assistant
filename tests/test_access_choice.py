"""Somebody must choose the access rules: a file of their own, or the word "demo" (FR-25).

Before, a missing setting meant the demo. A customer who forgot it, or misspelled its name, then
ran with roles that nobody at that company had decided on, and nothing said so.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from eval import load_test
from tests.test_access_config import SHOW, VALID

ROOT = Path(__file__).resolve().parents[1]
SETTING = "ACCESS_CONFIG_PATH"
DEMO_ROLES = ["engineer", "finance", "hr", "new_hire"]
CUSTOMER_ROLES = ["accountant", "keeper", "worker"]


def run(folder, *command, **settings):
    """Start a program in this folder, never in the repo: it could change the real database."""
    others = ("ACCESS_", "API_", "OIDC_", "LIMIT_", "GROQ_", "QUERY_", "CHUNK_")
    environment = {k: v for k, v in os.environ.items() if not k.upper().startswith(others)}
    return subprocess.run(
        [sys.executable, *command], cwd=folder,
        env={**environment, "PYTHONPATH": str(ROOT), "PYTHONDONTWRITEBYTECODE": "1", **settings},
        capture_output=True, text=True, encoding="utf-8", timeout=60,
    )


# Everything that decides who may read a page, started as a person would start it.
PROGRAMS = {
    "the service": ["-m", "uvicorn", "src.api.app:app", "--port", "0"],
    "ingest": ["-m", "src.cli", "ingest"],
    "ask": ["-m", "src.cli", "ask", "--role", "hr", "leave"],
    "the manifest": ["-c", "from src.ingestion.manifest import build_manifest; print('started')"],
    "the evaluation": ["-m", "eval.run_evaluation"],
    "the hostile check": ["-m", "eval.run_hostile"],
}


@pytest.mark.parametrize("program", PROGRAMS.values(), ids=PROGRAMS)
@pytest.mark.parametrize(
    "settings", [{}, {"ACCESS_CONFIG_PATHS": "rules.toml"}], ids=["forgotten", "misspelled"]
)
def test_nothing_starts_until_somebody_has_chosen(tmp_path, program, settings):
    done = run(tmp_path, *program, **settings)

    assert done.returncode != 0
    assert "started" not in done.stdout
    assert f"{SETTING}: " in done.stderr
    # Whoever reads this has to know both ways out.
    assert "access file" in done.stderr and '"demo"' in done.stderr
    # Stopped before it made or changed anything.
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("command", ["ingest", "ask", "hash-password", "verify-log"])
def test_the_command_line_says_it_in_one_line(tmp_path, command):
    # Everybody meets this message at the first start, so it must not look like a crash.
    arguments = ["--role", "hr", "leave"] if command == "ask" else []

    done = run(tmp_path, "-m", "src.cli", command, *arguments)

    assert (done.returncode != 0, done.stdout) == (True, "")
    line, = done.stderr.splitlines()
    assert line.startswith(f"error: {SETTING}: ")


def test_a_mistake_in_the_file_is_said_in_one_line_too(tmp_path):
    (tmp_path / "rules.toml").write_text(VALID.replace('"zebra"', '"zebro"', 1), encoding="utf-8")

    done = run(tmp_path, "-m", "src.cli", "ingest", ACCESS_CONFIG_PATH="rules.toml")

    assert done.returncode != 0
    line, = done.stderr.splitlines()
    assert line.startswith(f"error: {SETTING}: ")
    # The names in the file belong to the customer and stay out of messages.
    assert "zebr" not in line


def test_the_word_demo_chooses_the_demo(tmp_path):
    done = run(tmp_path, "-c", SHOW, ACCESS_CONFIG_PATH="demo")

    assert done.returncode == 0, done.stderr
    shown = json.loads(done.stdout)
    assert shown["roles"] == DEMO_ROLES
    assert shown["known"] == ["engineering", "finance", "general", "onboarding", "people"]


@pytest.mark.parametrize("almost", ["Demo", "DEMO", "demo ", " demo", '"demo"', "demos", "true", "1"])
def test_only_the_exact_word_chooses_the_demo(tmp_path, almost):
    # Anything else is the name of a file. A guess at what was meant would open the demo rules.
    done = run(tmp_path, "-c", SHOW, ACCESS_CONFIG_PATH=almost)

    assert done.returncode != 0
    assert f"{SETTING}: the file cannot be read" in done.stderr


def test_a_file_that_is_called_demo_needs_a_path(tmp_path):
    (tmp_path / "demo").write_text(VALID, encoding="utf-8")

    word = run(tmp_path, "-c", SHOW, ACCESS_CONFIG_PATH="demo")
    path = run(tmp_path, "-c", SHOW, ACCESS_CONFIG_PATH="./demo")

    # The same word must not mean something else because of what lies in the folder.
    assert json.loads(word.stdout)["roles"] == DEMO_ROLES
    assert json.loads(path.stdout)["roles"] == CUSTOMER_ROLES


def test_the_servers_of_the_load_test_choose_the_demo(tmp_path):
    # It removes every setting of the service first, so it must make this choice itself.
    assert load_test.server_environment(tmp_path, at_once=None)[SETTING] == "demo"


@pytest.mark.parametrize("outside", [{}, {SETTING: "no/such/file.toml"}], ids=["unset", "a customer's"])
def test_the_test_suite_does_not_depend_on_the_setting_outside(outside):
    # Someone who follows the setup guide has it set in the window where they run the tests.
    done = run(ROOT, "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests/test_config.py", **outside)

    assert done.returncode == 0, done.stdout
