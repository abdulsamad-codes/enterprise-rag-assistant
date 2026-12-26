"""The packages for Anthropic and OpenAI are a separate, optional and checked list (FR-23)."""

import re
from importlib import metadata

import pytest

from tests.test_embedding_packages import listed
from tests.test_supply_chain import HASHED_PACKAGE, packages, read

LIST = "requirements-providers.txt"
APPROVED = {
    "anthropic": "2.25.0",
    "docstring-parser": "0.18.0",
    "httpcore2": "2.18.2",
    "httpx2": "2.18.2",
    "jiter": "0.21.0",
    "openai": "3.76.1",
    "truststore": "0.10.5",
}


def test_every_package_has_one_exact_version_and_a_hash():
    found = packages(LIST)

    assert found
    assert [line for line in found if not HASHED_PACKAGE.fullmatch(line)] == []


def test_the_list_holds_exactly_the_approved_packages():
    assert {name: version for name, (version, _) in listed(LIST).items()} == APPROVED


def test_the_app_can_be_installed_without_them():
    assert set(listed("requirements.txt")) & set(APPROVED) == set()
    # A list that includes another one would install both.
    assert "-r " not in read("requirements.txt")


def test_the_daily_audit_covers_them_as_strictly_as_the_app():
    commands = re.findall(r"pip_audit (.*)-r (\S+)$", read(".github/workflows/audit.yml"), re.M)
    options = {path: flags.split() for flags, path in commands}

    assert LIST in options
    assert options[LIST] == options["requirements.txt"]


def test_linux_installs_them_and_windows_goes_without():
    # One system tests the real libraries. The other proves that the program starts without them.
    steps = read(".github/workflows/tests.yml").split("\n      - ")
    [step] = [step for step in steps if LIST in step]

    assert "if: runner.os == 'Linux'" in step
    assert "--no-deps --require-hashes" in step


def test_no_package_they_need_was_forgotten():
    """They are installed with --no-deps, so pip does not add what is missing."""
    known = set(listed(LIST)) | set(listed("requirements.txt"))
    missing = {}
    for name, (version, _) in listed(LIST).items():
        try:
            installed = metadata.version(name)
        except metadata.PackageNotFoundError:
            pytest.skip(f"{name} is not installed; only Anthropic and OpenAI need it ({LIST})")
        assert installed == version, name
        for needed in metadata.requires(name) or []:
            # Extras are not installed, and "emscripten" is Python inside a web browser.
            if "extra ==" in needed or re.search("sys_platform == .emscripten", needed):
                continue
            other = re.sub(r"[-_.]+", "-", re.match(r"[\w.-]+", needed)[0]).lower()
            if other not in known:
                missing[other] = name

    assert missing == {}
