"""The embedding model: checked files, no usage events, and nothing loaded while it is off.

docs/09-embeddings-design.md, sections 5 and 6. The first tests replace the model's packages, so
they run everywhere. The last ones need the real packages and the real model, and are skipped
without them.
"""

import builtins
import hashlib
import importlib.util
import io
import math
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from importlib.machinery import ModuleSpec
from pathlib import Path
from types import ModuleType
from unittest.mock import MagicMock

import pytest

from src.retrieval import embeddings
from src.retrieval.embeddings import EmbeddingModel, EmbeddingModelError

ROOT = Path(__file__).resolve().parents[1]
SETTING = "EMBEDDINGS_MODEL_DIR"
SWITCH = "ORT_DISABLE_TELEMETRY"

MODEL = "onnx/model_quint8_avx2.onnx"
TOKENIZER = "tokenizer.json"
PACKAGES = ("onnxruntime", "tokenizers", "numpy")


# ---------- The files ----------


class FakePackages:
    """Stands in for the model's packages, and notes what the switch was at each import."""

    def __init__(self):
        self.fakes = {name: MagicMock() for name in PACKAGES}
        self.switch_at_import = {}

    def find_spec(self, name, path=None, target=None):
        return ModuleSpec(name, self) if name in self.fakes else None

    def create_module(self, spec):
        module = ModuleType(spec.name)
        module.__getattr__ = lambda attribute: getattr(self.fakes[spec.name], attribute)
        return module

    def exec_module(self, module):
        self.switch_at_import[module.__name__] = os.environ.get(SWITCH)

    @property
    def sessions(self):
        return self.fakes["onnxruntime"].InferenceSession.call_args_list


@pytest.fixture
def fakes(monkeypatch):
    fake = FakePackages()
    for name in PACKAGES:
        # If the real package was loaded by another test, it is put back afterwards.
        monkeypatch.delitem(sys.modules, name, raising=False)
    monkeypatch.setattr(sys, "meta_path", [fake, *sys.meta_path])
    # Set first, so that the value from before the test is restored even if the code changes it.
    monkeypatch.setenv(SWITCH, "before")
    monkeypatch.delenv(SWITCH)
    yield fake
    for name in PACKAGES:
        sys.modules.pop(name, None)


@pytest.fixture
def folder(tmp_path, monkeypatch):
    """A folder with two small files that count as the right ones."""
    contents = {MODEL: b"the model " * 50, TOKENIZER: b'{"the": "tokenizer"}'}
    place = tmp_path / "zebra-folder"
    for name, content in contents.items():
        (place / name).parent.mkdir(parents=True, exist_ok=True)
        (place / name).write_bytes(content)
    monkeypatch.setattr(
        embeddings,
        "MODEL_FILES",
        {name: (len(c), hashlib.sha256(c).hexdigest()) for name, c in contents.items()},
    )
    return place


def test_the_expected_files_are_those_of_the_design():
    design = (ROOT / "docs" / "09-embeddings-design.md").read_text(encoding="utf-8")

    assert set(embeddings.MODEL_FILES) == {MODEL, TOKENIZER}
    for name, (size, digest) in embeddings.MODEL_FILES.items():
        assert f"| `{name}` | {size / 1e6:.1f} MB | `{digest}` |" in design


DAMAGE = {
    "missing": lambda file: file.unlink(),
    "a folder": lambda file: (file.unlink(), file.mkdir()),
    "empty": lambda file: file.write_bytes(b""),
    "cut off": lambda file: file.write_bytes(file.read_bytes()[:-1]),
    "too long": lambda file: file.write_bytes(file.read_bytes() + b"x"),
    # The same size, so only the hash can tell.
    "one byte changed": lambda file: file.write_bytes(b"X" + file.read_bytes()[1:]),
}


@pytest.mark.parametrize("name", [MODEL, TOKENIZER])
@pytest.mark.parametrize("damage", DAMAGE.values(), ids=DAMAGE)
def test_a_missing_or_damaged_file_stops_with_the_setting_and_the_file(
    folder, fakes, name, damage
):
    damage(folder / name)

    with pytest.raises(EmbeddingModelError) as error:
        EmbeddingModel(folder)

    assert SETTING in str(error.value) and name in str(error.value)
    # Start-up messages name a setting, never its value.
    assert "zebra-folder" not in str(error.value)
    # Neither file is given to a package before both have been checked.
    assert fakes.switch_at_import == {}


def test_a_folder_that_does_not_exist_stops_the_same_way(folder, fakes):
    with pytest.raises(EmbeddingModelError, match=SETTING) as error:
        EmbeddingModel(folder / "nowhere")

    assert "nowhere" not in str(error.value)


def test_a_file_of_the_wrong_size_is_not_read(folder, fakes, monkeypatch):
    # The setting may name a folder with something huge in it.
    (folder / MODEL).write_bytes(b"x" * 10_000)
    opened = record_opened_files(monkeypatch, folder)

    with pytest.raises(EmbeddingModelError, match=MODEL):
        EmbeddingModel(folder)

    assert MODEL not in opened


def record_opened_files(monkeypatch, folder):
    opened = []
    real = io.open

    def recording(file, *args, **kwargs):
        if isinstance(file, (str, os.PathLike)) and Path(file).is_relative_to(folder):
            opened.append(Path(file).relative_to(folder).as_posix())
        return real(file, *args, **kwargs)

    # pathlib uses the first name, other code the second.
    monkeypatch.setattr(io, "open", recording)
    monkeypatch.setattr(builtins, "open", recording)
    return opened


def test_each_file_is_read_once_and_loaded_from_the_bytes_that_were_checked(
    folder, fakes, monkeypatch
):
    model, tokenizer = (folder / MODEL).read_bytes(), (folder / TOKENIZER).read_bytes()
    opened = record_opened_files(monkeypatch, folder)

    EmbeddingModel(folder)

    # Given a path, a package would open the file again, and it could have been swapped.
    assert sorted(opened) == [MODEL, TOKENIZER]
    assert [call.args[0] for call in fakes.sessions] == [model]
    loading = fakes.fakes["tokenizers"].Tokenizer
    assert [call.args[0] for call in loading.from_str.call_args_list] == [tokenizer.decode()]
    assert loading.from_file.call_args_list == []


# ---------- The packages ----------


@pytest.mark.parametrize("before", [None, "0", ""])
def test_usage_events_are_off_before_onnx_runtime_is_imported(folder, fakes, monkeypatch, before):
    # Too late afterwards: it may send its first event while it is being imported.
    if before is not None:
        monkeypatch.setenv(SWITCH, before)

    EmbeddingModel(folder)

    assert fakes.switch_at_import["onnxruntime"] == "1"


@pytest.mark.parametrize("name", ["onnxruntime", "tokenizers", "numpy"])
def test_a_package_that_is_not_installed_stops_with_the_list_to_install(
    folder, fakes, monkeypatch, name
):
    # None makes Python report the package as missing.
    monkeypatch.setitem(sys.modules, name, None)

    with pytest.raises(EmbeddingModelError, match="requirements-embeddings.txt"):
        EmbeddingModel(folder)


# Runs in its own process, because other tests may have loaded the packages into this one.
IMPORT_EVERYTHING = """
import sys

class Watch:
    def find_spec(self, name, path=None, target=None):
        if name.split(".")[0] in {names!r}:
            print("imported", name)

sys.meta_path.insert(0, Watch())
import {module}
print("done")
"""


@pytest.mark.parametrize(
    "module",
    ["src.api.app", "src.cli", "eval.run_evaluation", "src.retrieval.embeddings"],
)
def test_importing_our_code_imports_none_of_the_packages(module):
    names = {*PACKAGES, "google", "flatbuffers", "huggingface_hub"}

    result = subprocess.run(
        [sys.executable, "-c", IMPORT_EVERYTHING.format(names=names, module=module)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.split("\n") == ["done", ""]


# ---------- The real model ----------


@pytest.fixture(scope="module")
def real_model():
    missing = [name for name in PACKAGES if importlib.util.find_spec(name) is None]
    if missing:
        pytest.skip(f"{', '.join(missing)} not installed (requirements-embeddings.txt)")
    if not os.environ.get(SETTING):
        pytest.skip(f"{SETTING} does not name a folder with the real model")
    # From here on nothing is skipped: a wrong file is a failure.
    return EmbeddingModel(Path(os.environ[SETTING]))


# From the model's own page: each question belongs to the text at the same place.
QUESTIONS = [
    "What is the tallest mountain in Japan?",
    "Wer hat das Lied Achy Breaky Heart geschrieben?",
    "ドイツの首都はどこですか？",
]
TEXTS = [
    "富士山は、静岡県と山梨県にまたがる活火山で、標高3776.12 mで日本最高峰の独立峰である。",
    "Achy Breaky Heart is a country song written by Don Von Tress. Originally titled Don't Tell My "
    "Heart and performed by The Marcy Brothers in 1991.",
    "Berlin ist die Hauptstadt und ein Land der Bundesrepublik Deutschland. Die Stadt ist mit rund "
    "3,7 Millionen Einwohnern die bevölkerungsreichste Kommune Deutschlands.",
]


def similarity(first, second):
    return math.fsum(float(a) * float(b) for a, b in zip(first, second, strict=True))


def test_the_real_model_ranks_the_examples_of_its_makers_correctly(real_model):
    texts = [real_model.embed(text) for text in TEXTS]

    best = []
    for question in QUESTIONS:
        scores = [similarity(real_model.embed(question), text) for text in texts]
        best.append(scores.index(max(scores)))

    assert best == [0, 1, 2]


def test_a_vector_has_384_finite_numbers_and_length_one(real_model):
    vector = real_model.embed("How many days of leave do I have?")

    assert len(vector) == 384
    assert all(math.isfinite(number) for number in vector)
    # Search compares by multiplying only, which is right only for vectors of length one.
    assert similarity(vector, vector) == pytest.approx(1, abs=1e-5)


def test_a_text_gets_the_same_vector_whatever_else_is_running(real_model):
    # The service answers several people at once. Texts of different lengths, on purpose.
    texts = [f"{text} {'More about this. ' * n}" for n, text in enumerate([*QUESTIONS, *TEXTS] * 3)]
    alone = [list(real_model.embed(text)) for text in texts]

    with ThreadPoolExecutor(6) as threads:
        together = [list(vector) for vector in threads.map(real_model.embed, texts)]

    assert together == alone


def test_a_very_long_text_is_cut_and_not_refused(real_model):
    long = "The backups are restored every day. " * 1_000

    # Both are far over the limit, so what follows the cut changes nothing.
    assert list(real_model.embed(long)) == list(real_model.embed(long + "Ask the payroll team."))
    assert list(real_model.embed(long)) != list(real_model.embed("The backups are restored."))
