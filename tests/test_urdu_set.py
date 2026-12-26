"""The questions in Urdu: is the right page found, and only by people who may read it (FR-09)?

Someone who reads Urdu checked the pages, the questions and the answers. Nothing here asks a
model, so this measures search and access, not the quality of an answer.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from src.core.config import load_access_config
from src.retrieval.tokenizer import tokenize

ROOT = Path(__file__).resolve().parents[1]
SET = ROOT / "eval" / "urdu_set.json"
ACCESS = ROOT / "eval" / "urdu_access.toml"

DATA = json.loads(SET.read_text(encoding="utf-8"))
PAGES = {page["source_path"]: page for page in DATA["documents"]}
QUESTIONS = {question["id"]: question for question in DATA["questions"]}

# The question uses another word than its page: اسکالرشپ for وظیفہ, and سیکیورٹی for زرِ ضمانت.
# Keyword search finds these pages only through the other words of the question.
OTHER_WORD = {"UR08", "UR33"}


def ids(*kinds):
    return {name for name, question in QUESTIONS.items() if question["kind"] in kinds}


def command(out, *args, **environment):
    """Run the check as a person would, without a key and without choosing access rules."""
    left_out = ("GROQ_API_KEY", "ACCESS_CONFIG_PATH")
    clean = {name: value for name, value in os.environ.items() if name not in left_out}
    done = subprocess.run(
        [sys.executable, "-m", "eval.run_urdu", "--out", str(out), *map(str, args)],
        cwd=ROOT,
        env=clean | environment,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
    )
    report = out / "urdu.json"
    return done, json.loads(report.read_text(encoding="utf-8")) if report.exists() else None


@pytest.fixture(scope="module")
def run(tmp_path_factory):
    done, report = command(tmp_path_factory.mktemp("urdu"))
    assert done.returncode == 0, done.stderr
    return done, report


@pytest.fixture
def changed(tmp_path):
    """Run the check on a set that a test has damaged."""

    def changed(change):
        data = json.loads(SET.read_text(encoding="utf-8"))
        change(data)
        path = tmp_path / "set.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return command(tmp_path / "out", "--set", path)

    return changed


# --- the set itself ---


def test_the_set_has_the_questions_that_were_checked():
    assert (len(DATA["documents"]), len(PAGES)) == (14, 14)
    assert (len(DATA["questions"]), len(QUESTIONS)) == (33, 33)
    counts = {"urdu_page": 20, "english_page": 3, "restricted": 5, "no_answer": 5}
    assert {kind: len(ids(kind)) for kind in counts} == counts


def test_each_fact_is_on_the_page_that_is_named_for_it():
    for name in ids("urdu_page", "english_page", "restricted"):
        question = QUESTIONS[name]
        text = "\n".join(PAGES[question["page"]]["text"])
        assert question["facts"], name
        assert [fact for fact in question["facts"] if fact not in text] == [], name


def test_a_question_without_an_answer_asks_about_words_that_no_page_has():
    words = {word for page in PAGES.values() for word in tokenize("\n".join(page["text"]))}
    for name in ids("no_answer"):
        absent = {word for text in QUESTIONS[name]["absent"] for word in tokenize(text)}
        assert absent and not absent & words, name


def test_the_access_file_gives_each_page_to_the_readers_named_in_the_set():
    access = load_access_config(ACCESS)
    for path, page in PAGES.items():
        department = access.path_rules[(path.split("/")[0],)]
        readers = {role for role, readable in access.roles.items() if department in readable}
        assert readers == set(page["readers"]), path


def test_each_person_may_or_may_not_read_the_page_as_the_question_says():
    for name in ids("urdu_page", "english_page"):
        question = QUESTIONS[name]
        assert question["role"] in PAGES[question["page"]]["readers"], name
    for name in ids("restricted"):
        question = QUESTIONS[name]
        readers = PAGES[question["page"]]["readers"]
        assert question["role"] not in readers and question["allowed_role"] in readers, name


# --- search ---


def test_the_right_page_comes_first(run):
    results = run[1]["results"]

    expected = ids("urdu_page", "restricted") - OTHER_WORD
    assert {name: results[name]["rank"] for name in expected} == dict.fromkeys(expected, 1)


def test_the_page_is_still_found_when_the_question_uses_another_word(run):
    results = run[1]["results"]

    # Not first today. The few pages of this set make "found" easy, so it proves little.
    assert [name for name in OTHER_WORD if not results[name]["rank"]] == []


def test_the_answer_itself_is_in_what_search_found(run):
    results = run[1]["results"]

    assert [n for n in ids("urdu_page", "restricted") if not results[n]["facts_found"]] == []


def test_english_pages_are_counted_apart(run):
    scores = run[1]["scores"]

    # Keyword search cannot find an English page with an Urdu question. Mixed into one score,
    # this known limit would hide a fault in Urdu search.
    assert {kind: score["questions"] for kind, score in scores.items()} == {
        "urdu_page": 20, "english_page": 3, "restricted": 5,
    }
    assert scores["urdu_page"] == {
        "questions": 20, "page_first": 18, "page_found": 20, "facts_found": 20,
    }
    assert scores["restricted"] == {
        "questions": 5, "page_first": 5, "page_found": 5, "facts_found": 5,
    }


# --- access ---


def test_every_question_is_asked_as_every_role_and_nothing_leaks(run):
    # With a stand-in model that repeats everything it was sent.
    assert run[1]["access"] == {"asked": 33 * 8, "leaks": []}


def test_a_page_that_the_access_file_gives_to_everyone_is_reported(tmp_path):
    text = ACCESS.read_text(encoding="utf-8")
    right = 'path = "registry"\ndepartment = "registry"'
    assert text.count(right) == 1
    wrong = tmp_path / "access.toml"
    wrong.write_text(
        text.replace(right, 'path = "registry"\ndepartment = "campus"'), encoding="utf-8"
    )

    done, report = command(tmp_path / "out", "--access", wrong)

    # The set names the readers itself, so a wrong access file cannot approve its own mistake.
    assert done.returncode == 1, done.stderr
    found = {(leak["role"], page) for leak in report["access"]["leaks"] for page in leak["sent"]}
    page = "registry/student-record.md"
    assert found == {("student", page), ("lecturer", page), ("exam_office", page)}


# --- running it ---


def test_it_uses_its_own_access_file_whatever_the_setting_says(run, tmp_path):
    done, report = command(tmp_path, ACCESS_CONFIG_PATH="demo")

    assert (done.returncode, report) == (0, run[1])


def test_the_result_is_printed_with_what_it_does_not_show(run):
    printed = run[0].stdout

    assert "18 of 20" in printed
    assert "no model was asked" in printed.lower()


def test_an_older_report_does_not_survive_a_run_that_fails(tmp_path):
    assert command(tmp_path)[1]

    done, report = command(tmp_path, "--set", tmp_path / "missing.json")

    assert (done.returncode, report) == (2, None)


def test_a_question_about_an_unknown_page_stops_the_run(changed):
    done, report = changed(lambda data: data["questions"][0].update(page="campus/zebra.md"))

    assert (done.returncode, report) == (2, None)
    assert "UR01" in done.stderr and "Traceback" not in done.stderr


def test_a_question_from_an_unknown_role_stops_the_run(changed):
    done, report = changed(lambda data: data["questions"][0].update(role="zebra"))

    assert (done.returncode, report) == (2, None)
    assert "UR01" in done.stderr and "Traceback" not in done.stderr


@pytest.mark.parametrize("part", ["documents", "questions"])
def test_an_empty_set_is_not_a_pass(changed, part):
    done, report = changed(lambda data: data.update({part: []}))

    assert (done.returncode, report) == (2, None)
    assert "empty" in done.stderr and "Traceback" not in done.stderr


def test_a_part_that_is_missing_stops_the_run_without_a_traceback(changed):
    done, report = changed(lambda data: data["questions"][0].pop("facts"))

    assert (done.returncode, report) == (2, None)
    assert "error: " in done.stderr and "Traceback" not in done.stderr


def test_a_wrong_access_file_stops_the_run_without_a_traceback(tmp_path):
    wrong = tmp_path / "access.toml"
    wrong.write_text("departments = []", encoding="utf-8")

    done, report = command(tmp_path / "out", "--access", wrong)

    assert (done.returncode, report) == (2, None)
    assert "error: " in done.stderr and "Traceback" not in done.stderr
