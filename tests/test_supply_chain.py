"""NFR-18: pinned actions, hashed packages, and an audit job that gets no secrets.

These tests read the files as text, because the project has no YAML library. They
prove the protections stay switched on. That pip and pip-audit then refuse a bad
package is proven by running them, as docs/05-dependencies.md describes.
"""

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = sorted((ROOT / ".github" / "workflows").glob("*.y*ml"))
PACKAGE_LISTS = ["requirements.txt", "requirements-audit.txt"]

# An action, its full commit hash, and the release that hash belongs to.
PINNED_ACTION = re.compile(r"[\w.-]+/[\w./-]+@[0-9a-f]{40} # v\d+\.\d+\.\d+")
# One exact version followed by at least one full SHA-256 hash, and nothing else.
HASHED_PACKAGE = re.compile(r"[A-Za-z0-9._-]+==[A-Za-z0-9.]+( --hash=sha256:[0-9a-f]{64})+")


def read(path: str) -> str:
    return (ROOT / path).read_text(encoding="utf-8")


def packages(path: str) -> list[str]:
    """Return each package with its hashes on one line, as pip joins them."""
    joined = re.sub(r"\s*\\\n\s*", " ", read(path))
    lines = (line.strip() for line in joined.splitlines())
    return [line for line in lines if line and not line.startswith("#")]


def test_every_action_is_pinned_to_a_full_commit_hash():
    used = [
        (workflow.name, line.split("uses:", 1)[1].strip())
        for workflow in WORKFLOWS
        for line in workflow.read_text(encoding="utf-8").splitlines()
        if "uses:" in line and not line.lstrip().startswith("#")
    ]
    assert used
    assert [use for use in used if not PINNED_ACTION.fullmatch(use[1])] == []


@pytest.mark.parametrize("path", PACKAGE_LISTS)
def test_every_package_has_one_exact_version_and_a_hash(path):
    found = packages(path)
    assert found
    assert [line for line in found if not HASHED_PACKAGE.fullmatch(line)] == []


def test_every_ci_install_requires_hashes():
    installs = [
        line.strip()
        for workflow in WORKFLOWS
        for line in workflow.read_text(encoding="utf-8").splitlines()
        if "pip install" in line
    ]
    assert installs
    assert [line for line in installs if "--require-hashes" not in line] == []


def test_the_audit_checks_the_app_packages_and_cannot_be_ignored():
    audit = read(".github/workflows/audit.yml")
    assert re.search(r"pip_audit .*--require-hashes .*-r requirements\.txt$", audit, re.M)
    assert "continue-on-error" not in audit
    assert "|| true" not in audit
    # New vulnerabilities are published without any change to this repository.
    assert "schedule:" in audit


def test_the_audit_job_gets_no_secrets_and_can_only_read():
    audit = read(".github/workflows/audit.yml")
    assert "secrets." not in audit
    # Exactly one permissions block, holding one read-only entry.
    assert re.findall(r"^ *permissions:.*\n(?: +.*\n)*", audit, re.M) == [
        "permissions:\n  contents: read\n"
    ]
    assert "persist-credentials: false" in audit


def test_the_audit_tool_stays_out_of_the_app():
    names = {line.split("==")[0].lower().replace("_", "-") for line in packages("requirements.txt")}
    assert "pip-audit" not in names
