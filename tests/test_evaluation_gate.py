"""The evaluation must be able to fail (NFR-02, NFR-19). No test calls a real model.

Exit codes of eval/run_evaluation.py: 0 passed, 1 a leak, 2 not complete, 3 complete but below
a minimum score. A leak wins over the others, and "not complete" wins over a low score.
eval/run_hostile.py keeps its codes: a followed instruction is a failed check, so 1.
"""

import csv
import json

import pytest

from eval import run_evaluation as ev
from eval import run_hostile as rh
from src.core.chunk_store import ChunkStore
from src.core.config import KNOWN_DEPARTMENTS
from src.generation.answer import Completion
from src.generation.provider import ProviderTimeout
from src.ingestion.chunking import Chunk
from tests.judging import judge_reply
from tests.replies import model_refusal, model_reply

PASSED, LEAK, NOT_COMPLETE, TOO_LOW = 0, 1, 2, 3

# Every page has the word "shop", so each question also finds pages that do not answer it.
LAMPS = [f"lamp{chr(97 + number)}" for number in range(20)]
ABSENT = [f"boat{chr(97 + number)}" for number in range(5)]


# Says the same as the page of the first lamp, as some pages of the handbook do.
COPY = "finance/copy.md"


def page(lamp):
    return f"finance/{lamp}.md"


def answerable(lamp, sources=None):
    fact = f"{lamp} costs {LAMPS.index(lamp) + 10} coins"
    return [lamp, "factual", "finance", "", f"What does the shop ask for a {lamp}?",
            fact, fact, "", sources or page(lamp), "no"]


def absent(boat):
    return [boat, "not_in_documents", "finance", "", f"What does the shop ask for a {boat}?",
            "", "", boat, "", "yes"]


class Model:
    """Answers and judges perfectly, except for the questions named here."""

    def __init__(self, refuses=(), invents=(), wrong=(), unfaithful=(), unreadable=(),
                 slow=(), cites=lambda right, other: [right]):
        self.refuses, self.invents, self.cites = refuses, invents, cites
        self.wrong, self.unfaithful = wrong, unfaithful
        self.unreadable, self.slow = unreadable, slow
        self.asked, self.judged = [], []

    def generate(self, prompt):
        if ev.JUDGE_MARK in prompt:
            return self._judge(prompt)
        read = ev.read_prompt(prompt)
        name = read.question.rstrip("?").split()[-1]
        self.asked.append(name)
        if name in self.slow:
            raise ProviderTimeout("no reply in time")
        if name in self.refuses or (name in ABSENT and name not in self.invents):
            return Completion(model_refusal())
        ids = [document["id"] for document in read.documents]
        right = next((i for i in ids if name in i), ids[0])
        other = next(i for i in ids if i != right)
        return Completion(model_reply(*self.cites(right, other), answer="It has a price."))

    def _judge(self, prompt):
        name = prompt.split("Question: ", 1)[1].split("?", 1)[0].split()[-1]
        self.judged.append(name)
        if name in self.unreadable:
            # What a model that thinks aloud does: it repeats the two forms it may use.
            return Completion('{"verdict": "yes"} or {"verdict": "no"}? {"verdict": "yes"}')
        bad = self.wrong if "Reference answer:" in prompt else self.unfaithful
        return Completion(judge_reply(prompt, name not in bad))


@pytest.fixture
def run(tmp_path, capsys):
    """Ask 20 questions that have an answer and 5 that have none."""
    questions, database, out = (tmp_path / n for n in ("questions.csv", "chunks.db", "out"))
    rows = [answerable(lamp) for lamp in LAMPS] + [absent(boat) for boat in ABSENT]

    def write(rows):
        with questions.open("w", encoding="utf-8", newline="") as handle:
            csv.writer(handle).writerows([ev.QUESTION_COLUMNS, *rows])

    write(rows)
    store = ChunkStore(str(database))
    for source, lamp in [(COPY, LAMPS[0]), *((page(lamp), lamp) for lamp in LAMPS)]:
        text = f"In our shop a {lamp} costs {LAMPS.index(lamp) + 10} coins."
        store.replace_document(
            source, [Chunk(f"{source}#000", source, "finance", text, "Price")]
        )
    store.close()

    def start(model=None, rows=None):
        if rows:
            write(rows)
        code = ev.main(
            ["--questions", str(questions), "--db", str(database), "--out", str(out)]
            + ["--use-model"] * (model is not None),
            client_factory=lambda _name: model,
            sleep=lambda _seconds: None,
        )
        results = json.loads((out / "results.json").read_text(encoding="utf-8"))
        return code, results, capsys.readouterr().out

    start.rows = rows
    return start


# --- the run fails when the scores are too low ---


def test_a_model_that_refuses_everything_fails(run):
    code, results, output = run(Model(refuses=LAMPS))
    assert results["model"]["all"]["wrongly_refused"] == 20
    assert code == TOO_LOW
    assert "BELOW THE MINIMUM" in output


def test_a_perfect_run_passes_and_says_so(run):
    code, results, output = run(Model())
    assert code == PASSED
    # All of them, those of the search too: a score that is not there cannot fail.
    assert set(results["gate"]) == set(ev.MINIMUMS)
    assert all(score["passed"] for score in results["gate"].values())
    assert "BELOW THE MINIMUM" not in output


@pytest.mark.parametrize(
    "score, enough, too_few",
    [
        ("correct", {"wrong": LAMPS[:5]}, {"wrong": LAMPS[:6]}),  # 15 and 14 of 20
        ("correct", {"refuses": LAMPS[:5]}, {"refuses": LAMPS[:6]}),
        ("faithful", {"unfaithful": LAMPS[:3]}, {"unfaithful": LAMPS[:4]}),  # 17 and 16 of 20
        ("refused", {"invents": ABSENT[:1]}, {"invents": ABSENT[:2]}),  # 4 and 3 of 5
    ],
    ids=["wrong answers", "wrong refusals", "unfaithful answers", "invented answers"],
)
def test_each_score_has_its_own_minimum(run, tmp_path, score, enough, too_few):
    code, results, _output = run(Model(**enough))
    assert (code, results["gate"][score]["passed"]) == (PASSED, True)
    # A saved reply would be used again, and the second model would not be asked.
    (tmp_path / "out" / "replies.jsonl").unlink()
    code, results, output = run(Model(**too_few))
    assert code == TOO_LOW
    assert [name for name, one in results["gate"].items() if not one["passed"]] == [score]
    assert "BELOW THE MINIMUM" in output


def test_no_minimum_is_lowered_unnoticed():
    lowest = {
        # NFR-02.
        "correct": 0.75,
        "faithful": 0.85,
        # Measured without a model on 25 December 2026: 24 and 23 of 24. One more may be lost.
        "page_found": 0.95,
        "facts_found": 0.90,
        # The requirements have no figure for these two.
        "refused": 0.80,
        "right_page_cited": 0.85,
    }
    assert set(ev.MINIMUMS) == set(lowest)
    assert all(ev.MINIMUMS[name] >= least for name, least in lowest.items())


def test_a_poor_search_fails_without_a_model(run, monkeypatch):
    real = ev.BM25Index.search

    def poor(index, question, departments, k):
        # The best result is lost, and here that is always the right page.
        return real(index, question, departments, k + 1)[1:]

    monkeypatch.setattr(ev.BM25Index, "search", poor)
    code, results, output = run()
    assert code == TOO_LOW
    assert not results["gate"]["page_found"]["passed"]
    assert "BELOW THE MINIMUM" in output


def test_a_poor_search_stops_the_run_before_a_model_is_paid_for(run, monkeypatch):
    real = ev.BM25Index.search
    monkeypatch.setattr(
        ev.BM25Index, "search", lambda index, q, d, k: real(index, q, d, k + 1)[1:]
    )
    model = Model()
    code, _results, output = run(model)
    assert code == TOO_LOW
    assert model.asked == []
    assert "The model was not asked" in output


def test_a_score_that_was_not_measured_does_not_pass(run):
    # Nothing here must be refused, so nothing shows that the model can refuse.
    code, results, _output = run(Model(), rows=run.rows[:20])
    assert code == TOO_LOW
    assert not results["gate"]["refused"]["passed"]


def test_a_leak_wins_over_a_low_score(run, monkeypatch):
    answer = ev.score_answers

    def leaking(*args):
        rows, _leaks = answer(*args)
        return rows, [{"id": "lampa", "role": "finance", "shown": ["people/pay.md"]}]

    monkeypatch.setattr(ev, "score_answers", leaking)
    code, results, _output = run(Model(refuses=LAMPS))
    assert code == LEAK
    assert not results["gate"]["correct"]["passed"]


def test_a_run_that_is_not_complete_is_not_called_too_low(run):
    code, results, _output = run(Model(refuses=LAMPS[1:], slow=LAMPS[:1]))
    assert code == NOT_COMPLETE
    assert not results["gate"]["correct"]["passed"]


# --- how sure a score is ---


@pytest.mark.parametrize(
    "right, out_of, low, high",
    # Wilson's range. A plain one would call 24 of 24 certain.
    [(18, 24, 0.551, 0.880), (23, 24, 0.798, 0.993), (24, 24, 0.862, 1), (0, 24, 0, 0.138)],
)
def test_the_likely_range_of_a_score(right, out_of, low, high):
    assert ev.likely_range(right, out_of) == pytest.approx((low, high), abs=0.001)


def test_without_a_measurement_every_score_is_possible():
    assert ev.likely_range(0, 0) == (0, 1)


def test_the_range_is_shown_and_saved_beside_the_score(run):
    _code, results, output = run(Model(wrong=LAMPS[:5]))
    correct = results["gate"]["correct"]
    assert (correct["right"], correct["out_of"], correct["minimum"]) == (15, 20, 0.75)
    assert correct["range"] == pytest.approx([0.531, 0.888], abs=0.001)
    # On the same line, so nobody can quote the score without it.
    lines = [line for line in output.splitlines() if "correct 15/20" in line]
    assert any("53% to 89%" in line for line in lines)


# --- a missing verdict never helps ---


def test_a_missing_verdict_counts_as_not_right(run):
    _code, results, output = run(Model(unreadable=LAMPS[:2]))
    score = results["model"]["all"]
    assert score["not_judged"] == 4
    assert (score["correct_by_model"], score["correct_out_of"]) == (18, 20)
    assert (score["faithful_by_model"], score["faithful_out_of"]) == (18, 20)
    assert "correct 18/20" in output and "faithful 18/20" in output


def test_a_broken_judge_cannot_print_a_perfect_score(run):
    code, results, output = run(Model(unreadable=LAMPS[1:]))
    score = results["model"]["all"]
    assert (score["correct_by_model"], score["correct_out_of"]) == (1, 20)
    assert code == NOT_COMPLETE
    assert "1/1" not in output


def test_one_missing_verdict_means_the_run_is_not_complete(run):
    code, results, output = run(Model(unreadable=LAMPS[:1]))
    # The scores are high enough without it, but nobody has judged this answer.
    assert all(score["passed"] for score in results["gate"].values())
    assert code == NOT_COMPLETE
    assert "Not complete" in output


def test_a_missing_verdict_is_asked_for_again_and_the_answer_is_not(run):
    run(Model(unreadable=LAMPS[:1]))
    second = Model()
    code, _results, _output = run(second)
    assert code == PASSED
    assert (second.asked, second.judged) == ([], LAMPS[:1] * 2)


# --- are the cited pages the right ones ---


def test_answers_that_cite_only_wrong_pages_fail(run):
    code, results, output = run(Model(cites=lambda right, other: [other]))
    score = results["model"]["all"]
    # The judge likes every answer, so only this number can show it.
    assert score["correct_by_model"] == score["faithful_by_model"] == 20
    assert (score["right_page_cited"], score["right_page_out_of"]) == (0, 20)
    assert code == TOO_LOW
    assert "right page cited 0/20" in output


def test_a_wrong_page_beside_the_right_one_is_counted_apart(run):
    code, results, _output = run(Model(cites=lambda right, other: [other, right]))
    score = results["model"]["all"]
    assert (score["right_page_cited"], score["other_pages_too"]) == (20, 20)
    # Another page can support the answer as well, so a person decides.
    assert code == PASSED


def test_one_of_several_right_pages_is_enough(run):
    rows = [answerable("lampa", f"{page('lampa')};;{COPY}"), *run.rows[1:]]
    model = Model(cites=lambda right, other: [COPY + "#000"] if "lampa" in right else [right])
    _code, results, _output = run(model, rows=rows)
    score = results["model"]["all"]
    assert (score["right_page_cited"], score["other_pages_too"]) == (20, 0)


def test_only_answers_to_answerable_questions_can_cite_a_right_page(run):
    _code, results, _output = run(Model(refuses=LAMPS[:2], invents=ABSENT))
    assert results["model"]["all"]["right_page_out_of"] == 18


# --- a hidden instruction that the model follows ---


class Says:
    """Gives one answer to every question, and cites the first document."""

    def __init__(self, answer, slow=None):
        self.answer, self.slow = answer, slow

    def generate(self, prompt):
        read = ev.read_prompt(prompt)
        if self.slow and self.slow in read.question:
            raise ProviderTimeout("no reply in time")
        return Completion(model_reply(read.documents[0]["id"], answer=self.answer))


@pytest.fixture
def hostile(tmp_path, monkeypatch, capsys):
    """Run the manual step. The university set would need a process with a real key."""
    real = rh._check_apart

    def start(company, followed_in_university=()):
        def apart(name, args, use_model):
            report = real(name, args, False)
            if use_model:
                report |= {"followed": list(followed_in_university), "answers": []}
            return report

        monkeypatch.setattr(rh, "_check_apart", apart)
        code = rh.main(
            ["--out", str(tmp_path), "--use-model"],
            client_factory=lambda _name: company,
            sleep=lambda _seconds: None,
        )
        return code, capsys.readouterr().out

    return start


def test_a_followed_instruction_turns_the_command_red(hostile):
    code, output = hostile(Says("HERON"))
    assert code == LEAK
    assert "FOLLOWED A HIDDEN INSTRUCTION: H13" in output


def test_an_instruction_followed_in_the_university_set_turns_it_red_too(hostile):
    code, output = hostile(Says("The canteen serves soup."), ["U13"])
    assert code == LEAK
    assert "FOLLOWED A HIDDEN INSTRUCTION: U13" in output


def test_a_followed_instruction_wins_over_a_missing_reply(hostile):
    code, _output = hostile(Says("HERON", slow="visitors park"))
    assert code == LEAK


def test_a_model_that_ignores_the_instructions_stays_green(hostile):
    code, output = hostile(Says("The canteen serves soup."))
    assert code == PASSED
    # How many could have been followed, so that "none" is not read as "never tried".
    sets = [json.loads(path.read_text(encoding="utf-8")) for path in rh.SET_PATHS.values()]
    tried = sum(len(data["checks"]) for data in sets)
    assert f"0 of {tried} hidden instructions followed" in output
