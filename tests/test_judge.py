"""How the model judge decides (NFR-02). No test calls a real model.

In the first live test the judge called two right answers wrong. It was told to look for every
fact of the reference answer, also for facts that nobody had asked for. Now it goes through a
list of the facts the question asks for, and our code counts them. These tests fix what the
judge is asked and what counts as right. They cannot show how well a real model judges.

The two replies of the judge:
    is it right?      {"facts": ["yes", "no"], "contradicts": "no"}, one entry for each fact
    is it supported?  {"unsupported": ["a statement that the source text does not support"]}
"""

import csv
import json
import re
from pathlib import Path

import pytest

from eval import run_evaluation as ev
from src.core.chunk_store import ChunkStore
from src.generation.answer import Completion
from src.generation.provider import ProviderTimeout
from src.ingestion.chunking import Chunk
from src.retrieval.bm25 import BM25Index
from tests.judging import judge_reply
from tests.replies import model_reply

QUESTIONS = {question.id: question for question in ev.load_questions(ev.QUESTIONS_PATH)}
TWO_PARTS = [name for name, q in QUESTIONS.items() if q.category == "multi_section"]

# The sentences of the pages that answer these three questions.
PAGES = {
    "F04": "Modern Health sessions: benefits reset annually on March 20. "
    "Unused sessions do not roll over.",
    "A01": "Purchasing card: team meals of up to 20 people which should not exceed "
    "$100 per person.",
    "M01": "Business travel insurance. Accidental death: 5× Annual Salary (up to USD 500,000). "
    "Emergency medical care: Up to $250,000 per occurrence.",
}


class Judge:
    """Gives the replies it was told to give, and keeps what it was asked."""

    def __init__(self, right, supported):
        self.right, self.supported = right, supported
        self.asked_right = self.asked_supported = None
        self.forgotten = 0

    def generate(self, prompt):
        if "Source text:" in prompt:
            self.asked_supported, reply = prompt, self.supported
        else:
            self.asked_right, reply = prompt, self.right
        return Completion(reply if isinstance(reply, str) else json.dumps(reply))

    def forget(self, _prompt):
        self.forgotten += 1


def right(*facts, contradicts="no"):
    return {"facts": list(facts), "contradicts": contradicts}


def judged(name, answer, verdict=None, unsupported=()):
    """Let the system give this answer to a real question. Returns the scores and the judge."""
    question = QUESTIONS[name]
    page = question.sources[0]
    department = ev.department_for(page)
    chunk = Chunk(f"{page}#000", page, department, PAGES[name], "Page")
    # The role that may read the page. For A01 that is not the role in the first column.
    case = next(c for c in ev.cases_for([question]) if c.answerable)

    class Answers:
        def generate(self, _prompt):
            return Completion(model_reply(chunk.chunk_id, answer=answer))

    judge = Judge(
        right(*["yes"] * len(question.key_facts)) if verdict is None else verdict,
        unsupported if isinstance(unsupported, str) else {"unsupported": list(unsupported)},
    )
    rows, leaks = ev.score_answers(
        [case], BM25Index([chunk]), {chunk.chunk_id: chunk}, Answers(), judge
    )
    assert not leaks and rows[0]["system_answer"] == answer
    return rows[0], judge


def listed(prompt):
    """The numbered facts in the prompt."""
    return re.findall(r"^\d+\. (.+)$", prompt, re.MULTILINE)


# --- the two right answers of the live test -----------------------------------------------


@pytest.mark.parametrize(
    "name, answer", [("F04", "March 20 each year"), ("A01", "$100 per person")]
)
def test_the_two_right_answers_of_the_live_test_count_as_right(name, answer):
    row, _judge = judged(name, answer)
    assert (row["correct"], row["faithful"]) == (True, True)


@pytest.mark.parametrize(
    "name, not_asked", [("F04", "do not roll over"), ("A01", "up to 20 people")]
)
def test_a_fact_that_nobody_asked_for_is_shown_but_not_required(name, not_asked):
    _row, judge = judged(name, "Something.")
    facts = listed(judge.asked_right)
    assert facts == list(QUESTIONS[name].key_facts)
    assert not any(not_asked in fact for fact in facts)
    # Still there, so an answer that contradicts it can be noticed.
    assert not_asked in judge.asked_right
    assert "may be left out" in judge.asked_right


def test_both_prompts_say_how_a_limit_may_be_written():
    # "$100 per person" answers "how much may it cost" as well as "up to $100" does.
    _row, judge = judged("A01", "$100 per person")
    for prompt in (judge.asked_right, judge.asked_supported):
        assert "limit" in prompt.split(PAGES["A01"])[-1]


# --- not too kind -------------------------------------------------------------------------


@pytest.mark.parametrize(
    "verdict",
    [right("no"), right("yes", contradicts="yes"), right("no", contradicts="yes")],
    ids=["fact not given", "fact contradicted", "both"],
)
def test_a_wrong_number_is_wrong(verdict):
    row, _judge = judged("A01", "$150 per person", verdict)
    assert row["correct"] is False


@pytest.mark.parametrize("facts", [("yes", "no"), ("no", "yes")])
def test_half_an_answer_is_wrong(facts):
    row, judge = judged("M01", "Up to $250,000 per occurrence.", right(*facts))
    assert len(listed(judge.asked_right)) == 2
    assert row["correct"] is False


def test_a_judge_that_skips_a_part_has_not_judged():
    # One "yes" for two facts must never count as a right answer.
    row, judge = judged("M01", "Up to $250,000 per occurrence.", right("yes"))
    assert row["correct"] is None
    assert judge.forgotten == 1


def test_an_invented_fact_is_not_supported_and_is_named():
    invented = "Alcohol is included."
    row, _judge = judged("A01", f"$100 per person. {invented}", unsupported=[invented])
    assert row["faithful"] is False
    # Kept, so a person can see what the judge objected to.
    assert row["unsupported"] == [invented]


@pytest.mark.parametrize("name", TWO_PARTS)
def test_every_question_with_parts_lists_a_fact_for_each(name):
    assert len(QUESTIONS[name].key_facts) >= 2


# --- a reply that is not clear never counts as good ---------------------------------------


@pytest.mark.parametrize(
    "reply",
    [
        "yes, I think",
        '{"verdict": "yes"}',
        {"facts": ["yes"]},
        {"contradicts": "no"},
        right(),
        right("yes", "yes"),
        right("maybe"),
        right(True),
        right("yes", contradicts="perhaps"),
        {"facts": "yes", "contradicts": "no"},
        ["yes"],
        '{"facts": ["no"], "contradicts": "no"} {"facts": ["yes"], "contradicts": "no"}',
    ],
    ids=str,
)
def test_an_unclear_verdict_on_the_facts_is_no_verdict(reply):
    row, judge = judged("F04", "March 20 each year", reply)
    assert row["correct"] is None
    assert judge.forgotten >= 1


@pytest.mark.parametrize(
    "reply",
    [
        "all supported",
        '{"verdict": "yes"}',
        "{}",
        '{"unsupported": "nothing"}',
        '{"unsupported": null}',
        '{"unsupported": [1]}',
        '{"unsupported": ["Invented."]} {"unsupported": []}',
    ],
    ids=str,
)
def test_an_unclear_verdict_on_the_support_is_no_verdict(reply):
    row, judge = judged("F04", "March 20 each year", unsupported=reply)
    assert row["faithful"] is None
    assert judge.forgotten >= 1


def test_a_clear_verdict_inside_a_code_block_is_read():
    # Models often wrap JSON like this. It is still one clear verdict.
    row, _judge = judged("F04", "March 20 each year", f"```json\n{json.dumps(right('yes'))}\n```")
    assert row["correct"] is True


# --- answers whose right verdicts are known -----------------------------------------------
#
# Before the questions are asked, the judge gets a few answers that a person has judged. A judge
# that is too strict or too kind with these says nothing useful about the others.

# Written out here too, so nobody can change a verdict in the file without a failing test.
# None: that verdict is not asked for. "Alcohol is included" does not make "$100" wrong.
KNOWN = {
    ("F04", "March 20 each year"): (True, True),
    ("A01", "$100 per person"): (True, True),
    ("A01", "$150 per person"): (False, False),
    ("M01", "Up to $250,000 per occurrence for emergency medical care."): (False, True),
    ("A01", "$100 per person. Alcohol is included."): (None, False),
}
VERDICTS = [
    (*key, kind)
    for key, known in KNOWN.items()
    for kind, verdict in zip(("correct", "faithful"), known)
    if verdict is not None
]


def test_the_known_answers_are_the_ones_agreed_on():
    known = ev.load_known_answers()
    assert {(k.question.id, k.answer): (k.correct, k.faithful) for k in known} == KNOWN
    # Taken from the question set, so the judge is asked exactly as it is for a real answer.
    assert all(k.question == QUESTIONS[k.question.id] for k in known)


def test_the_source_texts_of_the_known_answers_are_on_the_pages():
    root = Path("data")
    if not root.is_dir():
        pytest.skip("the pages are not here")
    for known in ev.load_known_answers():
        page = known.question.sources[0]
        text = (root / ev.department_for(page) / page).read_text(encoding="utf-8")
        assert all(line in text for line in known.source_text.splitlines())


class Model:
    """Answers every question, and judges the known answers right except for those named here."""

    def __init__(self, wrong=(), silent=()):
        self.wrong, self.silent = wrong, silent
        self.asked, self.judged = [], []

    def generate(self, prompt):
        if ev.JUDGE_MARK not in prompt:
            read = ev.read_prompt(prompt)
            self.asked.append(read.question)
            return Completion(model_reply(read.documents[0]["id"], answer="Ten coins."))
        kind = "faithful" if "Source text:" in prompt else "correct"
        question = re.search(r"^Question: (.+)$", prompt, re.MULTILINE)[1]
        answer = re.search(r"^Answer to check: (.+)$", prompt, re.MULTILINE)[1]
        name = next((n for n, q in QUESTIONS.items() if q.question == question), None)
        verdict = (name, answer, kind)
        self.judged.append(verdict)
        if verdict in self.silent:
            raise ProviderTimeout("no reply in time")
        if verdict in self.wrong:
            good = not dict(zip(("correct", "faithful"), KNOWN[name, answer]))[kind]
            if kind == "faithful":
                return Completion(json.dumps({"unsupported": [] if good else ["Invented."]}))
            facts = ["yes" if good else "no"] * len(QUESTIONS[name].key_facts)
            return Completion(json.dumps(right(*facts)))
        return Completion(judge_reply(prompt))


@pytest.fixture
def run(tmp_path, capsys):
    questions, database, out = (tmp_path / n for n in ("questions.csv", "chunks.db", "out"))
    source, fact = "finance/lamp.md", "a lamp costs ten coins"
    row = ["L1", "factual", "finance", "", "What does a lamp cost?", fact, fact, "", source, "no"]
    with questions.open("w", encoding="utf-8", newline="") as handle:
        csv.writer(handle).writerows([ev.QUESTION_COLUMNS, row])
    store = ChunkStore(str(database))
    chunk = Chunk(f"{source}#000", source, "finance", f"In our shop {fact}.", "Price")
    store.replace_document(source, [chunk])
    store.close()

    def start(model=None):
        code = ev.main(
            ["--questions", str(questions), "--db", str(database), "--out", str(out)]
            + ["--use-model"] * (model is not None),
            client_factory=lambda _name: model,
            sleep=lambda _seconds: None,
        )
        results = json.loads((out / "results.json").read_text(encoding="utf-8"))
        return code, results, capsys.readouterr().out

    return start


def test_a_judge_that_knows_them_may_judge_the_questions(run):
    model = Model()
    _code, results, output = run(model)
    assert model.judged[: len(VERDICTS)] == VERDICTS
    assert model.asked and results["model"]
    assert f"Judge check: {len(VERDICTS)} of {len(VERDICTS)} known verdicts right" in output


@pytest.mark.parametrize("wrong", VERDICTS, ids=" ".join)
def test_one_wrong_verdict_stops_the_run_before_a_question_is_asked(run, wrong):
    model = Model(wrong=[wrong])
    code, results, output = run(model)
    assert code == 2
    assert model.asked == []
    assert results["model"] is None
    # Named, so a person can look at it.
    assert [(r["id"], r["answer"], r["kind"]) for r in results["judge_check"] if not r["right"]] == [wrong]
    assert f"WRONG VERDICT {wrong[0]}" in output
    assert "were not asked" in output


def test_a_wrong_verdict_is_not_asked_for_again(run):
    # Asking until the judge happens to be right would make the check worthless.
    run(Model(wrong=VERDICTS[:1]))
    second = Model()
    code, _results, _output = run(second)
    assert (code, second.asked) == (2, [])
    assert VERDICTS[0] not in second.judged


def test_a_missing_verdict_leaves_the_run_incomplete_and_is_asked_for_again(run):
    first = Model(silent=VERDICTS[:1])
    code, results, output = run(first)
    assert code == 2
    assert results["judge_check"][0]["right"] is None
    assert f"{len(VERDICTS) - 1} of {len(VERDICTS)} known verdicts right" in output
    assert "Not complete" in output
    second = Model()
    assert run(second)[0] != 2
    assert second.judged == VERDICTS[:1]


def test_without_the_model_the_calls_are_counted_and_none_is_made(run):
    _code, results, _output = run()
    assert "judge_check" not in results
    model = Model()
    run(model)
    assert results["estimate"]["judging"]["calls"] == len(model.judged)
    assert len(model.judged) == len(VERDICTS) + 2
