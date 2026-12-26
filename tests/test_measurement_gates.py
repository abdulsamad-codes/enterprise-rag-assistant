"""What a measurement must say and when it must fail (NFR-01, FR-09). No test calls a model.

1. The speed benchmark fails when the answers are slower than NFR-01 allows.
2. Search is also scored by how high the right page stands, not only by whether it was found.
3. Every result names the code version, the question sets and the models it came from. A result
   that reads a stored database names its documents too.
"""

import csv
import dataclasses
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

from eval import benchmark_latency as bl
from eval import load_test as lt
from eval import run_evaluation as ev
from eval import run_hostile as rh
from src.core.chunk_store import ChunkStore
from src.generation.answer import Completion
from src.ingestion.chunking import Chunk
from tests.hashes import hashed
from tests.judging import judge_reply
from tests.replies import model_refusal, model_reply

ROOT = Path(__file__).resolve().parents[1]


def sha256(path: Path) -> str:
    # With the same line endings everywhere, so Windows and Linux agree on a file.
    return hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()


# --- 1. speed -----------------------------------------------------------------------------
#
# NFR-01: 95% of successful answers within 8 seconds, and every request ends within 10.


def sample(seconds, status=200):
    return {
        "status_code": status,
        "found": True if status == 200 else None,
        "latency_ms": None if seconds is None else seconds * 1000,
    }


@pytest.mark.parametrize(
    "samples, met",
    [
        ([sample(8.0)] * 20, True),
        ([sample(8.001)] * 20, False),
        # One of twenty is 5%, two are more.
        ([sample(1)] * 19 + [sample(9)], True),
        ([sample(1)] * 18 + [sample(9)] * 2, False),
        ([sample(1)] * 19 + [sample(10.0)], True),
        ([sample(1)] * 19 + [sample(10.001)], False),
        # An error is not a successful answer, but it must end in time too.
        ([sample(1)] * 8 + [sample(9, 503)] * 2, True),
        ([sample(1)] * 8 + [sample(11, 503)], False),
        # Quick errors must not hide slow answers.
        ([sample(9)] + [sample(0.1, 503)] * 99, False),
        # Nothing was measured, so nothing was shown.
        ([], False),
        ([sample(1, 503)], False),
        ([sample(None, None)], False),
    ],
    ids=["exactly 8 s", "just over 8 s", "5% slow", "10% slow", "exactly 10 s", "just over 10 s",
         "slow error", "error after 10 s", "errors hide slow answers", "no sample", "only errors",
         "nothing timed"],
)
def test_the_speed_requirement_is_checked_as_it_is_written(samples, met):
    assert bl.response_time(samples)["met"] is met


def test_the_limits_are_those_of_the_requirement():
    text = (ROOT / "docs" / "01-requirements.md").read_text(encoding="utf-8")
    row = next(line for line in text.splitlines() if line.startswith("| NFR-01 | Response"))
    limits = [int(seconds) * 1000 for seconds in re.findall(r"within (\d+) seconds", row)]
    result = bl.response_time([sample(1)])
    assert [result["p95_limit_ms"], result["slowest_limit_ms"]] == limits == [8000, 10000]


class SlowProvider:
    """Answers right after some seconds of a pretend clock, so no test really waits."""

    seconds, now, fails = 0.0, 0.0, False
    model = "stand-in/model"

    def generate(self, prompt):
        SlowProvider.now += self.seconds
        if self.fails:
            raise RuntimeError("private provider details")
        read = ev.read_prompt(prompt)
        case = next(c for c in bl.BENCHMARK_CASES if c.question == read.question)
        if not case.answerable:
            return Completion(model_refusal(), 10, 1)
        return Completion(model_reply(read.documents[0]["id"], answer="Like this."), 10, 1)


@pytest.fixture
def benchmark(tmp_path, monkeypatch, capsys):
    """Run the whole command with four pages, invented accounts and the pretend clock."""
    pages = {
        "new_hire": ("people-group/general-onboarding/start.md", "onboarding"),
        "hr": ("total-rewards/leave.md", "people"),
        "finance": ("finance/expenses.md", "finance"),
        "engineer": ("engineering/deploy.md", "engineering"),
    }
    database = tmp_path / "benchmark.db"
    chunks = [
        Chunk(f"{page}#000", page, department, case.question)
        for case in bl.BENCHMARK_CASES
        if case.answerable
        for page, department in [pages[case.role]]
    ]
    store = ChunkStore(str(database))
    for chunk in chunks:
        store.replace_document(chunk.document_id, [chunk])
    store.close()
    entry = hashed("invented-password")
    settings = {
        "GROQ_API_KEY": "not-a-real-key",
        "API_TOKEN_SECRET": "benchmark-test-secret-that-is-long-enough",
        "API_LOCAL_ACCOUNTS": "1",
        "API_USERS_JSON": json.dumps(
            {role: {"password_hash": entry, "role": role} for role in pages}
        ),
        "BENCHMARK_PASSWORDS_JSON": json.dumps(dict.fromkeys(pages, "invented-password")),
        "CHUNK_DB_PATH": str(database),
    }
    for name, value in settings.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(bl, "model_client", SlowProvider)
    monkeypatch.setattr(bl, "perf_counter", lambda: SlowProvider.now)
    monkeypatch.setattr(SlowProvider, "now", 0.0)

    def start(seconds, fails=False):
        monkeypatch.setattr(SlowProvider, "seconds", seconds)
        monkeypatch.setattr(SlowProvider, "fails", fails)
        capsys.readouterr()  # What another command printed before is not part of the report.
        code = bl.main()
        return code, json.loads(capsys.readouterr().out)

    start.chunks = chunks
    return start


def test_a_quick_benchmark_passes(benchmark):
    code, report = benchmark(7.5)
    # Every case went as planned, so only the speed can decide in the next test.
    assert (code, report["failures"], report["p95_ms"]) == (0, [], 7500)
    assert report["nfr_01"]["met"] is True


def test_a_benchmark_that_is_too_slow_fails(benchmark):
    code, report = benchmark(9.0)
    assert (report["failures"], report["p95_ms"]) == ([], 9000)
    assert code == 1
    assert report["nfr_01"]["met"] is False


# --- 2. how high the right page stands ----------------------------------------------------

LAMPS = [f"finance/lamp{letter}.md" for letter in "abcdefghij"]


def question(name, *sources, refuse=False):
    # Marked "no" and with sources, a question has an answer. The others must be refused.
    return ev.Question(
        id=name, category="not_in_documents" if refuse else "factual", role="finance",
        allowed_role="", question=name, expected_answer="", key_facts=(), absent_terms=(),
        sources=sources, should_refuse=refuse,
    )


class Results:
    """A search that returns the lists of chunk IDs it was given."""

    def __init__(self, **lists):
        self.lists = lists

    def search(self, asked, _departments, k):
        return [(chunk_id, 1.0) for chunk_id in self.lists[asked][:k]]


def ranking(questions, **lists):
    return ev.score_ranking(ev.cases_for(questions), Results(**lists))


def parts(*pages):
    return [f"{page}#{number:03}" for number, page in enumerate(pages)]


def test_the_place_of_the_right_page_is_scored():
    asked = [question(name, LAMPS[0]) for name in ("first", "fourth", "missing")]
    result = ranking(
        asked,
        first=parts(*LAMPS),
        fourth=parts(*LAMPS[1:4], LAMPS[0]),
        missing=parts(*LAMPS[1:]),
    )
    # Kept for each question, so two searches can be compared question by question.
    assert result["places"] == {"first": 1, "fourth": 4, "missing": None}
    score = result["scores"]["factual"]
    assert (score["questions"], score["page_first"]) == (3, 1)
    # The mean of 1/1, 1/4 and 0. 1.0 means that the right page always comes first.
    assert score["mean_reciprocal_rank"] == pytest.approx((1 + 0.25 + 0) / 3)
    assert result["scores"]["all"] == score


def test_several_passages_of_one_page_take_one_place():
    result = ranking([question("q", LAMPS[1])], q=parts(LAMPS[0], LAMPS[0], LAMPS[0], LAMPS[1]))
    assert result["places"] == {"q": 2}


def test_with_two_right_pages_the_higher_one_counts():
    result = ranking([question("q", LAMPS[3], LAMPS[1])], q=parts(*LAMPS))
    assert result["places"] == {"q": 2}


def test_a_question_without_an_answer_has_no_place():
    asked = [question("q", LAMPS[0]), question("absent", refuse=True)]
    result = ranking(asked, q=parts(*LAMPS), absent=parts(*LAMPS))
    assert result["places"] == {"q": 1}
    assert set(result["scores"]) == {"factual", "all"}


def test_only_the_results_that_the_service_uses_count():
    result = ranking([question("q", LAMPS[0])], q=parts(*[f"finance/x{n}.md" for n in range(ev.TOP_K)], LAMPS[0]))
    assert result["places"] == {"q": None}


# --- 3. where a result came from ----------------------------------------------------------


def code_version(root):
    from eval.source import code_version as version  # Here, so the other tests can run without it.

    return version(root)


def git(folder, *arguments):
    done = subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.com",
         "-c", "commit.gpgsign=false", "-c", "core.autocrlf=false", *arguments],
        cwd=folder, capture_output=True, text=True, check=True,
    )
    return done.stdout.strip()


@pytest.fixture
def repository(tmp_path):
    folder = tmp_path / "repository"
    folder.mkdir()
    git(folder, "init", "-q")
    (folder / ".gitignore").write_text("logs/\n", encoding="utf-8")
    (folder / "code.py").write_text("a = 1\n", encoding="utf-8")
    git(folder, "add", ".gitignore", "code.py")
    git(folder, "commit", "-q", "-m", "first")
    return folder


def test_the_code_version_is_the_whole_commit(repository):
    assert code_version(repository) == {
        "commit": git(repository, "rev-parse", "HEAD"), "changed": False,
    }


@pytest.mark.parametrize("name", ["code.py", "new.py"])
def test_code_that_is_not_committed_is_admitted(repository, name):
    # Otherwise the result would name a version that did not produce it.
    (repository / name).write_text("a = 2\n", encoding="utf-8")
    assert code_version(repository)["changed"] is True


def test_results_and_other_ignored_files_are_not_a_change(repository):
    (repository / "logs").mkdir()
    (repository / "logs" / "results.json").write_text("{}", encoding="utf-8")
    assert code_version(repository)["changed"] is False


def test_a_folder_inside_another_repository_does_not_borrow_its_version(repository):
    copy = repository / "logs" / "copy"
    copy.mkdir(parents=True)
    assert code_version(copy) == {"commit": None, "changed": None}


def test_without_git_the_version_is_unknown_and_the_run_goes_on(repository, monkeypatch):
    monkeypatch.setenv("PATH", "")
    assert code_version(repository) == {"commit": None, "changed": None}


CHUNKS = [
    Chunk("finance/lamp.md#000", "finance/lamp.md", "finance", "A lamp costs ten coins.", "Lamps"),
    Chunk("finance/lamp.md#001", "finance/lamp.md", "finance", "A shade costs two.", "Lamps"),
]


def documents_of(chunks):
    from eval.source import documents_of as documents  # Here for the same reason as above.

    return documents(chunks)


def test_the_documents_are_named_by_the_number_and_a_checksum_of_the_chunks():
    named = documents_of(CHUNKS)
    assert named["chunks"] == 2
    assert re.fullmatch("[0-9a-f]{64}", named["sha256"])
    # The order in which the database returns them says nothing about the documents.
    assert documents_of(reversed(CHUNKS)) == named


@pytest.mark.parametrize(
    "change",
    [{"chunk_id": "finance/lamp.md#002"}, {"department": "general"},
     {"text": "A shade costs three."}, {"title": "Shades"}],
    ids=lambda change: next(iter(change)),
)
def test_a_change_in_one_chunk_gives_another_checksum(change):
    changed = [CHUNKS[0], dataclasses.replace(CHUNKS[1], **change)]
    assert documents_of(changed)["sha256"] != documents_of(CHUNKS)["sha256"]


def test_the_same_page_cut_differently_gives_another_checksum():
    # The page and its own checksum stay the same. What search finds does not.
    page = "finance/lamp.md"
    whole = [Chunk(f"{page}#000", page, "finance", "One. Two. Three.")]
    after_one, after_two = (
        [Chunk(f"{page}#{n:03}", page, "finance", text) for n, text in enumerate(texts)]
        for texts in (("One. ", "Two. Three."), ("One. Two. ", "Three."))
    )
    assert "".join(c.text for c in after_one) == "".join(c.text for c in after_two) == whole[0].text
    named = [documents_of(chunks)["sha256"] for chunks in (whole, after_one, after_two)]
    assert len(set(named)) == 3


def test_text_cannot_move_between_two_chunks_unnoticed():
    # Joined without a clear border, these two would look the same.
    one = [dataclasses.replace(CHUNKS[0], title="ab", text="c")]
    two = [dataclasses.replace(CHUNKS[0], title="a", text="bc")]
    assert documents_of(one)["sha256"] != documents_of(two)["sha256"]


def test_the_evaluation_and_the_benchmark_name_the_documents_in_their_database(
    evaluate, benchmark
):
    page = "finance/lamp.md"
    stored = Chunk(f"{page}#000", page, "finance", "Here a lamp costs ten coins.")
    assert evaluate()["source"]["documents"] == documents_of([stored])
    _code, report = benchmark(1.0)
    assert report["source"]["documents"] == documents_of(benchmark.chunks)


class Model:
    """Answers from the first page. As the judge it likes everything, or nothing."""

    def __init__(self, strict=False):
        self.strict = strict

    def generate(self, prompt):
        if ev.JUDGE_MARK in prompt:
            if self.strict:
                return Completion('{"facts": ["no"], "contradicts": "no"}')
            return Completion(judge_reply(prompt))
        first = ev.read_prompt(prompt).documents[0]["id"]
        return Completion(model_reply(first, answer="Ten coins."))


@pytest.fixture
def evaluate(tmp_path):
    questions, database, out = (tmp_path / n for n in ("my-questions.csv", "chunks.db", "out"))
    page, fact = "finance/lamp.md", "a lamp costs ten coins"
    row = ["L1", "factual", "finance", "", "What does a lamp cost?", fact, fact, "", page, "no"]
    with questions.open("w", encoding="utf-8", newline="") as handle:
        csv.writer(handle).writerows([ev.QUESTION_COLUMNS, row])
    store = ChunkStore(str(database))
    store.replace_document(page, [Chunk(f"{page}#000", page, "finance", f"Here {fact}.")])
    store.close()

    def start(model=None):
        options = ["--questions", str(questions), "--db", str(database), "--out", str(out)]
        if model:
            options += ["--use-model", "--model", "some/model", "--judge-model", "some/judge"]
        ev.main(options, client_factory=lambda _name: model, sleep=lambda _seconds: None)
        return json.loads((out / "results.json").read_text(encoding="utf-8"))

    start.questions = questions
    return start


def test_the_evaluation_reports_the_places_and_prints_them(evaluate, capsys):
    results = evaluate()
    assert results["ranking"]["places"] == {"L1": 1}
    assert "right page first 1/1, mean reciprocal rank 1.00" in capsys.readouterr().out


def test_the_evaluation_names_its_code_and_question_sets(evaluate):
    source = evaluate()["source"]
    assert source["code"] == code_version(ROOT)
    # File names only: a path can hold the name of a person or a customer.
    assert source["question_sets"] == {
        "my-questions.csv": sha256(evaluate.questions),
        "hostile_set.json": sha256(ev.HOSTILE_PATH),
        "judge_set.json": sha256(ev.JUDGE_PATH),
    }


def test_the_evaluation_names_both_models_and_none_when_none_was_asked(evaluate):
    assert evaluate()["source"]["models"] == {}
    models = {"answering": "some/model", "judging": "some/judge"}
    assert evaluate(Model())["source"]["models"] == models


def test_a_run_that_the_judge_check_stopped_names_its_models_too(evaluate):
    results = evaluate(Model(strict=True))
    assert results["model"] is None
    assert results["source"]["models"]["judging"] == "some/judge"


def test_the_hostile_check_names_its_code_sets_and_model(tmp_path, monkeypatch):
    real = rh._check_apart
    # The university set would need a real key, so it gets the check without a model.
    monkeypatch.setattr(
        rh, "_check_apart", lambda name, args, _live: real(name, args, False) | {"followed": []}
    )

    def source(*options):
        rh.main(
            ["--out", str(tmp_path), "--model", "some/model", *options],
            client_factory=lambda _name: Model(),
            sleep=lambda _seconds: None,
        )
        return json.loads((tmp_path / rh.REPORT).read_text(encoding="utf-8"))["source"]

    without = source()
    assert without["code"] == code_version(ROOT)
    assert without["question_sets"] == {
        path.name: sha256(path) for path in rh.SET_PATHS.values()
    }
    assert without["models"] == {}
    assert source("--use-model")["models"] == {"answering": "some/model"}


def test_the_urdu_check_names_its_code_and_set(tmp_path):
    subprocess.run(
        [sys.executable, "-m", "eval.run_urdu", "--out", str(tmp_path)],
        cwd=ROOT, check=True, capture_output=True, timeout=60,
    )
    source = json.loads((tmp_path / "urdu.json").read_text(encoding="utf-8"))["source"]
    assert source == {
        "code": code_version(ROOT),
        "question_sets": {"urdu_set.json": sha256(ROOT / "eval" / "urdu_set.json")},
        "models": {},
    }


def test_the_benchmark_names_its_code_questions_and_model(benchmark, monkeypatch):
    _code, report = benchmark(1.0)
    assert report["source"]["code"] == code_version(ROOT)
    assert report["source"]["models"] == {"answering": SlowProvider.model}
    # Its questions are in the code. Changing one must change the name of the set.
    ((name, before),) = report["source"]["question_sets"].items()
    monkeypatch.setattr(bl, "BENCHMARK_CASES", bl.BENCHMARK_CASES[:-1])
    _code, report = benchmark(1.0)
    assert report["source"]["question_sets"][name] != before


def test_the_load_test_names_its_code_and_says_that_no_real_model_answered(tmp_path, monkeypatch):
    monkeypatch.setattr(lt, "prepare", lambda *_arguments, **_options: None)
    monkeypatch.setattr(lt, "measure", lambda _run, _corpus: {})
    lt.main(["--out", str(tmp_path / "load.json")])
    source = json.loads((tmp_path / "load.json").read_text(encoding="utf-8"))["source"]
    assert source["code"] == code_version(ROOT)
    assert source["models"] == {"answering": "stand-in, no real model"}
    # Its questions are made up while it runs, by the code that is named above.
    assert source["question_sets"] == {}
