"""The packages for search by meaning are a separate, optional and checked list.

docs/09-embeddings-design.md, section 7.
"""

import ast
import re
from importlib import metadata

import pytest

from tests.test_supply_chain import HASHED_PACKAGE, ROOT, packages, read

LIST = "requirements-embeddings.txt"

# The Windows files the trial ran with. If one is not on the list, we ship something untried.
# The hash comes first, because the secret scan takes "tokenizers" before a hash for a key.
TRIED = {
    "efe7456952c243a05a53d5b8732953625144642c2f3989094277f6217f0c0c40": "onnxruntime",
    "919eb420662b0b4ba34889df503f3d5329775b0c1d5f7e5f5af4fba8315b1e30": "numpy",
    "55cb7bf9e131b8436c3b22d2c0693cc6d3f596cabbbb46f11a1f8c44f3210662": "tokenizers",
    "95e9203bdda228df098d4edee78602d00d31939189cddebd488e2c3990834cc8": "protobuf",
    "d66fbef33012bcb895eed8254f91ced8c3d5ef4ed6019ae3fe96195edd53e6b3": "flatbuffers",
}

# tokenizers asks for this download client and works without it. Leaving it out is a decision.
LEFT_OUT = "huggingface-hub"


def listed(path):
    """Return the version and hashes of each package, by its normal name."""
    found = {}
    for line in packages(path):
        name, rest = line.split("==", 1)
        version, *hashes = rest.split(" --hash=sha256:")
        found[re.sub(r"[-_.]+", "-", name).lower()] = version, hashes
    return found


def test_every_package_has_one_exact_version_and_a_hash():
    found = packages(LIST)

    assert found
    assert [line for line in found if not HASHED_PACKAGE.fullmatch(line)] == []


def test_the_list_holds_exactly_the_packages_of_the_design():
    assert set(listed(LIST)) == set(TRIED.values())


def test_the_files_we_tried_are_the_files_on_the_list():
    chosen = listed(LIST)

    assert {name: digest for digest, name in TRIED.items() if digest not in chosen[name][1]} == {}


def test_the_app_can_be_installed_without_them():
    assert set(listed("requirements.txt")) & set(TRIED.values()) == set()
    # A list that includes another one would install both.
    assert "-r " not in read("requirements.txt")


def test_the_daily_audit_covers_them_as_strictly_as_the_app():
    commands = re.findall(r"pip_audit (.*)-r (\S+)$", read(".github/workflows/audit.yml"), re.M)
    options = {path: flags.split() for flags, path in commands}

    assert LIST in options
    assert options[LIST] == options["requirements.txt"]


def test_no_package_they_need_was_forgotten():
    """They are installed with --no-deps, so pip does not add what is missing."""
    known = set(listed(LIST)) | set(listed("requirements.txt")) | {LEFT_OUT}
    missing = {}
    for name, (version, _) in listed(LIST).items():
        try:
            installed = metadata.version(name)
        except metadata.PackageNotFoundError:
            pytest.skip(f"{name} is not installed; it is only needed for embeddings ({LIST})")
        assert installed == version, name
        for needed in metadata.requires(name) or []:
            # "numpy>=1.21; extra == 'test'": extras are not installed, so they do not count.
            if "extra ==" in needed:
                continue
            other = re.sub(r"[-_.]+", "-", re.match(r"[\w.-]+", needed)[0]).lower()
            if other not in known:
                missing[other] = name

    assert missing == {}


def test_only_one_file_imports_onnx_runtime():
    """That file switches the usage events off first. An import elsewhere could come before it."""
    importing = set()
    for path in [*(ROOT / "src").rglob("*.py"), *(ROOT / "eval").rglob("*.py")]:
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            names = []
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or ""]
            if any(name.split(".")[0] == "onnxruntime" for name in names):
                importing.add(path.relative_to(ROOT).as_posix())

    assert importing == {"src/retrieval/embeddings.py"}
