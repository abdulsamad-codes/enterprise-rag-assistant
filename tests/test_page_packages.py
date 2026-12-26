"""The page's packages and its GitHub check follow the same rules as Python's (NFR-18).

The files are read as text, because the project has no YAML library.
"""

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
UI = ROOT / "ui"
WORKFLOWS = ROOT / ".github" / "workflows"


def lines(name):
    """The lines of a workflow that do something, without comments."""
    text = (WORKFLOWS / name).read_text(encoding="utf-8")
    return [line.strip() for line in text.splitlines() if line.strip() and not line.strip().startswith("#")]


def commands(name):
    return [line.split("run:", 1)[1].strip() for line in lines(name) if re.match(r"(- )?run:", line)]


def test_every_package_of_the_page_has_one_exact_version():
    package = json.loads((UI / "package.json").read_text(encoding="utf-8"))
    versions = {**package["dependencies"], **package["devDependencies"]}

    assert versions
    assert [v for v in versions.values() if not re.fullmatch(r"\d+\.\d+\.\d+", v)] == []


def test_every_locked_package_has_a_hash_and_comes_from_npm():
    lock = json.loads((UI / "package-lock.json").read_text(encoding="utf-8"))
    packages = {name: entry for name, entry in lock["packages"].items() if name}

    assert len(packages) > 100
    for name, entry in packages.items():
        assert entry.get("integrity", "").startswith("sha512-"), name
        assert entry.get("resolved", "").startswith("https://registry.npmjs.org/"), name


def test_the_check_runs_for_every_pull_request():
    # With a filter on paths, a change to the service could break the page unseen.
    found = lines("page.yml")

    assert "pull_request:" in found
    assert not [line for line in found if line.startswith(("paths", "branches-ignore"))]


def test_the_check_installs_tests_and_builds_the_page_then_delivers_it():
    found = commands("page.yml")
    wanted = [
        "npm ci --ignore-scripts",
        "npm test",
        "npm run build",
        "python -m pytest -q -rs tests/test_page_delivery.py",
    ]

    assert [command for command in found if command in wanted] == wanted
    # Three run in the folder of the page.
    assert (WORKFLOWS / "page.yml").read_text(encoding="utf-8").count("working-directory: ui") == 3


def test_no_workflow_installs_packages_that_are_not_locked_or_runs_their_scripts():
    installs = [
        command
        for path in WORKFLOWS.glob("*.y*ml")
        for command in commands(path.name)
        if re.search(r"\bnpx\b|\bnpm (ci|i|install|add|exec)\b", command)
    ]

    assert installs
    assert set(installs) == {"npm ci --ignore-scripts"}


def test_the_check_gets_no_secrets_can_only_read_and_cannot_be_ignored():
    text = (WORKFLOWS / "page.yml").read_text(encoding="utf-8")

    assert "secrets." not in text
    assert re.findall(r"^ *permissions:.*\n(?: +.*\n)*", text, re.M) == ["permissions:\n  contents: read\n"]
    assert text.count("persist-credentials: false") == text.count("actions/checkout@") == 1
    assert "continue-on-error" not in text and "|| true" not in text


def test_the_daily_check_for_vulnerable_packages_covers_the_page():
    found = commands("audit.yml")

    # All of them, the build tools too: they write the files that people receive.
    assert "npm audit --package-lock-only" in found
    assert "working-directory: ui" in lines("audit.yml")
