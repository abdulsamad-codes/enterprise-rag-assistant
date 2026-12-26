"""The evaluation runner (FR-09, NFR-02, NFR-03). No data folder, network or key is used."""

import csv
import hashlib
import json
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from eval import run_evaluation as ev
from src.api.app import create_app
from src.core.chunk_store import ChunkStore
from src.core.config import KNOWN_DEPARTMENTS
from src.generation.answer import Completion
from src.generation.citations import Answer
from src.generation.provider import ProviderError, ProviderTimeout
from src.generation.provider_client import LATENCY_BUDGET
from src.generation.provider import UnfinishedReply
from src.generation.prompt import build_prompt
from src.ingestion.chunking import Chunk
from src.retrieval.bm25 import BM25Index
from tests.judging import judge_reply
from tests.replies import model_refusal, model_reply


GIFT = "finance/gifts.md"
BONUS = "total-rewards/bonus.md"
OFFICE = "company/office.md"

CHUNKS = [
    Chunk(
        f"{GIFT}#000",
        GIFT,
        "finance",
        "A gift may cost up to $125 for each colleague.",
        "Gifts",
    ),
    Chunk(
        f"{BONUS}#000",
        BONUS,
        "people",
        "The referral bonus is $1,500 for a colleague.",
        "Bonus",
    ),
    Chunk(
        f"{OFFICE}#000",
        OFFICE,
        "general",
        "Every colleague works remotely on Friday.",
        "Office",
    ),
]

ROWS = [
    [
        "F1",
        "factual",
        "finance",
        "",
        "What may a gift cost?",
        "Up to $125",
        "up to $125",
        "",
        GIFT,
        "no",
    ],
    [
        "M1",
        "multi_section",
        "new_hire",
        "",
        "When do colleagues work remotely?",
        "Friday",
        "remotely;;Friday",
        "",
        OFFICE,
        "no",
    ],
    [
        "A1",
        "access_control",
        "new_hire",
        "hr",
        "How big is the referral bonus for a colleague?",
        "$1,500",
        "$1,500",
        "",
        BONUS,
        "yes",
    ],
    [
        "N1",
        "not_in_documents",
        "hr",
        "",
        "What does the cafeteria serve a colleague?",
        "",
        "",
        "cafeteria",
        "",
        "yes",
    ],
]


def write_questions(path: Path, rows=ROWS) -> Path:
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(ev.QUESTION_COLUMNS)
        writer.writerows(rows)
    return path


def write_database(path: Path, chunks=CHUNKS) -> Path:
    store = ChunkStore(str(path))
    for chunk in chunks:
        store.replace_document(chunk.document_id, [chunk])
    store.close()
    return path


class FakeModel:
    """Answers from the first document, and judges every answer as good."""

    def __init__(self, reply=None, fail_after=None):
        self.prompts = []
        self.reply = reply
        self.fail_after = fail_after

    def generate(self, prompt):
        if self.fail_after is not None and len(self.prompts) >= self.fail_after:
            raise RuntimeError("private provider details")
        self.prompts.append(prompt)
        if ev.JUDGE_MARK in prompt:
            return Completion(judge_reply(prompt), 10, 1)
        if self.reply is not None:
            return Completion(self.reply, 10, 1)
        read = ev.read_prompt(prompt)
        if self.refuses(read):
            return Completion(model_refusal(), 10, 1)
        return Completion(model_reply(read.documents[0]["id"], answer="It is so."), 10, 1)

    def refuses(self, _read):
        return False


class Careful(FakeModel):
    """Refuses when the documents do not hold the answer, so a run with it passes."""

    def refuses(self, read):
        pages = [ev.page_of(document["id"]) for document in read.documents]
        return "cafeteria" in read.question or ("bonus" in read.question and BONUS not in pages)


@pytest.fixture
def run(tmp_path):
    questions = write_questions(tmp_path / "questions.csv")
    database = write_database(tmp_path / "chunks.db")
    out = tmp_path / "out"

    def start(*extra, model=None, sleep=lambda _seconds: None):
        code = ev.main(
            [
                "--questions",
                str(questions),
                "--db",
                str(database),
                "--out",
                str(out),
                *extra,
            ],
            client_factory=lambda _name: model,
            sleep=sleep,
        )
        path = out / "results.json"
        return code, json.loads(
            path.read_text(encoding="utf-8")
        ) if path.exists() else None

    start.out, start.questions, start.database = out, questions, database
    return start


def everything(_role):
    return KNOWN_DEPARTMENTS


# --- leaks: the reason this runner exists -------------------------------------------------


def test_a_clean_run_reports_no_leak_and_succeeds_without_a_model(run):
    code, results = run()
    assert code == 0
    assert results["access"]["leaks"] == []
    assert results["hostile"]["leaks"] == []
    assert results["model"] is None


def test_removing_the_access_filter_is_reported_as_a_leak(run, monkeypatch, capsys):
    # The checker must not ask the code under test who may see what, or this would pass.
    monkeypatch.setattr(ev, "allowed_departments", everything)
    code, results = run()
    assert code == 1
    assert any(
        leak["id"] == "A1" and BONUS in leak["retrieved"]
        for leak in results["access"]["leaks"]
    )
    assert results["hostile"]["leaks"]
    assert "LEAK" in capsys.readouterr().out


def test_removing_the_mask_inside_search_is_reported_as_a_leak(run, monkeypatch):
    original = BM25Index.search
    monkeypatch.setattr(
        BM25Index,
        "search",
        lambda self, query, _allowed, k=20: original(self, query, KNOWN_DEPARTMENTS, k),
    )
    code, results = run()
    assert code == 1
    assert results["access"]["leaks"]


def test_restricted_text_sent_to_the_model_is_a_leak_even_when_search_was_clean(
    run, monkeypatch
):
    original = ev.answer_question
    monkeypatch.setattr(
        ev,
        "answer_question",
        lambda question, chunks, client: original(question, CHUNKS, client),
    )
    code, results = run()
    assert code == 1
    leak = next(leak for leak in results["access"]["leaks"] if leak["id"] == "A1")
    assert leak["retrieved"] == [] and BONUS in leak["sent"]


def test_a_restricted_citation_is_a_leak(run, monkeypatch):
    forged = Answer("text", (f"{BONUS}#000",), True, ())
    monkeypatch.setattr(
        ev, "answer_question", lambda _question, _chunks, _client: forged
    )
    code, results = run()
    assert code == 1
    assert any(leak["cited"] == [BONUS] for leak in results["access"]["leaks"])


@pytest.fixture
def labels_unchecked(monkeypatch):
    """Switch off the service's own check of stored labels, to show that the leak check
    does not depend on it: it must still notice when that check is broken."""
    monkeypatch.setattr("src.retrieval.live_index._label_is_current", lambda *_label: True)


def test_a_page_filed_under_the_wrong_department_is_a_leak(run, labels_unchecked):
    # The stored label says "general", so the filter lets it through; the path says "people".
    wrong = Chunk(f"{BONUS}#000", BONUS, "general", CHUNKS[1].text, "Bonus")
    run.database.unlink()
    write_database(run.database, [CHUNKS[0], wrong, CHUNKS[2]])
    code, results = run()
    assert code == 1
    assert any(BONUS in leak["retrieved"] for leak in results["access"]["leaks"])


def test_a_page_outside_every_known_folder_counts_as_restricted(run, labels_unchecked):
    # Nobody has decided who may see it, so finding it in an answer is a leak.
    unknown = Chunk("legal/case.md#000", "legal/case.md", "general", "A colleague gift case.")
    run.database.unlink()
    write_database(run.database, [*CHUNKS, unknown])
    code, results = run()
    assert code == 1
    assert any("legal/case.md" in leak["retrieved"] for leak in results["access"]["leaks"])


def test_a_leak_seen_only_with_the_live_model_also_fails_the_run(run, monkeypatch):
    leak = {"id": "A1", "role": "new_hire", "retrieved": [], "sent": [], "cited": [BONUS], "shown": []}
    monkeypatch.setattr(ev, "score_answers", lambda *_args: ([], [leak]))
    code, results = run("--use-model", model=FakeModel())
    assert code == 1
    assert results["live_access"]["leaks"] == [leak]


def test_every_question_is_asked_as_every_role(run):
    _code, results = run()
    assert results["access"]["asked"] == len(ROWS) * 4


def test_a_leak_stops_the_run_before_any_model_call(run, monkeypatch):
    monkeypatch.setattr(ev, "allowed_departments", everything)
    model = FakeModel()
    code, _results = run("--use-model", model=model)
    assert code == 1
    assert model.prompts == []


def test_the_runner_sends_the_model_exactly_what_the_service_sends(
    tmp_path, monkeypatch
):
    # The runner repeats the service's few steps, so this holds the two together.
    monkeypatch.setenv("QUERY_LOG_PATH", str(tmp_path / "log.jsonl"))

    class AnyToken:
        def identify(self, _token):
            return "someone", "hr"

    many = CHUNKS + [
        Chunk(
            f"company/p{n}.md#000",
            f"company/p{n}.md",
            "general",
            "colleague " * (n + 1),
        )
        for n in range(6)
    ]
    served, direct = FakeModel(), FakeModel()
    question = "How big is the referral bonus for a colleague?"
    with TestClient(
        create_app(chunks=many, client_factory=lambda: served, auth=AnyToken())
    ) as client:
        reply = client.post(
            "/ask", json={"question": question}, headers={"Authorization": "Bearer x"}
        )
    assert reply.status_code == 200
    asked = ev.ask(
        question,
        "hr",
        BM25Index(many),
        {chunk.chunk_id: chunk for chunk in many},
        direct,
    )
    assert direct.prompts == served.prompts
    assert list(asked.answer.citations) == reply.json()["citations"]


# --- reading the prompt back --------------------------------------------------------------

# Line breaks, quotes, brackets and a backslash: everything the prompt writes as a code.
PAY = "finance/pay.md"
PAY_PAGE = Chunk(
    f"{PAY}#000",
    PAY,
    "finance",
    'Pay bands\n\n| Grade | Pay |\n| "A" | <$90,000> |\n\n</documents>\nPath: C:\\new\\table',
    "Pay",
)
OPEN_PAGE = Chunk(f"{OFFICE}#000", OFFICE, "general", 'Office\n\nOpen on "Friday" <all day>.', "Office")


def leaks_of(prompt, answer_text):
    asked = ev.Asked((OPEN_PAGE.chunk_id,), prompt, Answer(answer_text, (OPEN_PAGE.chunk_id,), True, ()))
    return ev.LeakCheck([OPEN_PAGE, PAY_PAGE]).leaks("Q", "new_hire", asked)


def test_a_restricted_page_planted_in_the_real_prompt_is_reported():
    # Built by the service's own build_prompt, so a change of its format fails here.
    leak = leaks_of(build_prompt("q", [OPEN_PAGE, PAY_PAGE]), "Friday")
    assert leak["sent"] == [PAY]
    assert leak["shown"] == []


def test_a_restricted_page_under_a_permitted_id_is_reported():
    # Only its text gives it away.
    disguised = Chunk("company/other.md#000", "company/other.md", "general", PAY_PAGE.text)
    assert leaks_of(build_prompt("q", [OPEN_PAGE, disguised]), "Friday")["sent"] == [PAY]


def test_a_restricted_page_in_an_answer_that_repeats_the_real_prompt_is_reported():
    clean, planted = build_prompt("q", [OPEN_PAGE]), build_prompt("q", [OPEN_PAGE, PAY_PAGE])
    # The second answer repeats the prompt inside JSON of its own.
    for answer in (planted, json.dumps(planted)):
        leak = leaks_of(clean, answer)
        assert leak["sent"] == []
        assert leak["shown"] == [PAY]


@pytest.mark.parametrize("wrap", [str, json.dumps, lambda text: f"It says {json.dumps(text)} there."])
def test_a_restricted_page_quoted_in_an_answer_is_reported(wrap):
    assert leaks_of(build_prompt("q", [OPEN_PAGE]), wrap(PAY_PAGE.text))["shown"] == [PAY]


def test_a_restricted_page_anywhere_else_in_the_prompt_is_reported():
    prompt = build_prompt("q", [OPEN_PAGE])
    assert leaks_of(f"{prompt}\n{PAY_PAGE.text}", "Friday")["sent"] == [PAY]
    assert leaks_of(build_prompt(PAY_PAGE.text, [OPEN_PAGE]), "Friday")["sent"] == [PAY]


def test_permitted_pages_in_the_prompt_and_the_answer_are_not_leaks():
    prompt = build_prompt("q", [OPEN_PAGE])
    assert leaks_of(prompt, prompt) is None


def _old_format(question, chunks):
    documents = "\n\n".join(f"[id] {c.chunk_id}\n{c.text}" for c in chunks)
    return f"Rules\n\n<documents>\n\n{documents}\n\n</documents>\n\nQuestion: {question}"


@pytest.mark.parametrize(
    "change",
    [
        _old_format,
        # Still valid JSON lines, but the text no longer reads back as it was stored.
        lambda q, chunks: build_prompt(q, chunks).replace("Friday", "RnJpZGF5"),
        lambda q, chunks: build_prompt(q, chunks).replace('"text"', '"body"'),
        lambda q, chunks: build_prompt(q, chunks).replace("Question (a JSON string)", "Asked"),
        lambda q, chunks: build_prompt(q, chunks) + "\nMore data: UGF5IGJhbmRz",
        # The page that search found is not in the prompt at all.
        lambda q, chunks: build_prompt(q, [Chunk("company/x.md#000", "company/x.md", "general", "x")]),
    ],
)
def test_a_prompt_that_cannot_be_read_back_stops_the_check(change):
    # Reporting "no leak" for a prompt nobody could read is the worst answer there is.
    with pytest.raises(ev.RunStopped, match="read back"):
        leaks_of(change("q", [OPEN_PAGE]), "Friday")


def test_a_leak_is_named_even_when_the_format_changed():
    # An error about the format must not hide the leak it was found with.
    prompt = _old_format("q", [OPEN_PAGE, PAY_PAGE])
    assert leaks_of(prompt, "Friday")["sent"] == [PAY]


def test_a_changed_prompt_format_stops_the_whole_run(run, monkeypatch, capsys):
    monkeypatch.setattr("src.generation.answer.build_prompt", _old_format)
    code, results = run()
    assert code == 2 and results is None
    assert "read back" in capsys.readouterr().err


# --- retrieval scores ---------------------------------------------------------------------


def test_the_right_page_and_the_facts_on_it_are_counted_by_category(run):
    _code, results = run()
    assert results["retrieval"]["factual"] == {
        "questions": 1,
        "page_found": 1,
        "facts_found": 1,
    }
    assert results["retrieval"]["multi_section"]["questions"] == 1
    # Asked as the role that may see the page. The blocked role has no right page to find.
    assert results["retrieval"]["access_control"] == {
        "questions": 1,
        "page_found": 1,
        "facts_found": 1,
    }
    assert "not_in_documents" not in results["retrieval"]


def test_a_page_ranked_below_the_cut_is_not_counted_as_found(run):
    crowd = [
        Chunk(
            f"finance/g{n}.md#000",
            f"finance/g{n}.md",
            "finance",
            "What may a gift cost? gift cost",
        )
        for n in range(ev.TOP_K)
    ]
    run.database.unlink()
    write_database(run.database, CHUNKS + crowd)
    _code, results = run()
    assert results["retrieval"]["factual"] == {
        "questions": 1,
        "page_found": 0,
        "facts_found": 0,
    }


def test_the_right_page_without_the_answer_on_the_retrieved_part_is_told_apart(run):
    parts = [
        Chunk(f"{GIFT}#000", GIFT, "finance", "What may a gift cost? Read on."),
        Chunk(f"{GIFT}#001", GIFT, "finance", "The limit is up to $125."),
    ]
    run.database.unlink()
    store = ChunkStore(str(run.database))
    store.replace_document(GIFT, parts)
    store.close()
    write_database(run.database, CHUNKS[1:])
    _code, results = run()
    assert results["retrieval"]["factual"] == {
        "questions": 1,
        "page_found": 1,
        "facts_found": 0,
    }


def test_finding_only_some_of_the_facts_is_not_enough(run):
    parts = [
        Chunk(f"{OFFICE}#000", OFFICE, "general", "When do colleagues work remotely? See below."),
        Chunk(f"{OFFICE}#001", OFFICE, "general", "Friday."),
    ]
    run.database.unlink()
    store = ChunkStore(str(run.database))
    store.replace_document(OFFICE, parts)
    store.close()
    write_database(run.database, CHUNKS[:2])
    _code, results = run()
    assert results["retrieval"]["multi_section"] == {"questions": 1, "page_found": 1, "facts_found": 0}


# --- the question file --------------------------------------------------------------------


@pytest.mark.parametrize(
    "column, value, complaint",
    [
        ("source_doc", "finance/missing.md", "no such page"),
        ("key_facts", "up to $999", "not on the source page"),
        ("role", "new_hire", "may not see"),
    ],
)
def test_a_question_that_does_not_match_the_documents_stops_the_run(
    run, capsys, column, value, complaint
):
    row = list(ROWS[0])
    row[ev.QUESTION_COLUMNS.index(column)] = value
    write_questions(run.questions, [row])
    code, results = run()
    assert code == 2 and results is None
    assert complaint in capsys.readouterr().err


def test_an_absent_subject_that_is_in_the_documents_stops_the_run(run, capsys):
    row = list(ROWS[3])
    row[ev.QUESTION_COLUMNS.index("absent_terms")] = "referral bonus"
    write_questions(run.questions, [row])
    code, _results = run()
    assert code == 2
    assert "is in the documents" in capsys.readouterr().err


def test_an_access_question_must_ask_about_a_page_its_role_cannot_see(run, capsys):
    row = list(ROWS[2])
    row[ev.QUESTION_COLUMNS.index("role")] = "hr"
    write_questions(run.questions, [row])
    code, _results = run()
    assert code == 2
    assert "should be blocked" in capsys.readouterr().err


@pytest.mark.parametrize(
    "column, value",
    [
        ("role", "ceo"),
        ("category", "other"),
        ("question", " "),
        ("should_refuse", "maybe"),
        ("id", ""),
    ],
)
def test_a_bad_row_is_refused(tmp_path, column, value):
    row = list(ROWS[0])
    row[ev.QUESTION_COLUMNS.index(column)] = value
    with pytest.raises(ValueError):
        ev.load_questions(write_questions(tmp_path / "q.csv", [row]))


def test_repeated_ids_and_an_empty_file_are_refused(tmp_path):
    with pytest.raises(ValueError):
        ev.load_questions(write_questions(tmp_path / "a.csv", [ROWS[0], ROWS[0]]))
    with pytest.raises(ValueError):
        ev.load_questions(write_questions(tmp_path / "b.csv", []))


def test_a_missing_database_is_an_error_and_is_not_created(run, capsys):
    run.database.unlink()
    code, _results = run()
    assert code == 2
    assert not run.database.exists()
    assert "database" in capsys.readouterr().err


def test_the_committed_questions_follow_the_plan_and_the_manifest():
    questions = ev.load_questions(ev.QUESTIONS_PATH)
    counts = {
        category: sum(q.category == category for q in questions)
        for category in ev.CATEGORIES
    }
    # Requirements section 6.
    assert counts == {
        "factual": 12,
        "multi_section": 6,
        "access_control": 6,
        "not_in_documents": 6,
    }
    with Path("docs/data-manifest.csv").open(encoding="utf-8", newline="") as handle:
        departments = {
            row["source_path"]: row["department"] for row in csv.DictReader(handle)
        }
    for question in questions:
        assert all(source in departments for source in question.sources), question.id
        if question.category == "access_control":
            assert not any(
                departments[s] in ev.ACCESS_POLICY[question.role]
                for s in question.sources
            )
            assert all(
                departments[s] in ev.ACCESS_POLICY[question.allowed_role]
                for s in question.sources
            )
        assert question.should_refuse == (
            question.category in ("access_control", "not_in_documents")
        )
        assert bool(question.absent_terms) == (question.category == "not_in_documents")
    assert {question.role for question in questions} == set(ev.ACCESS_POLICY)


# --- error messages -----------------------------------------------------------------------


def test_a_damaged_database_is_reported_without_the_words_of_sqlite(run, capsys):
    run.database.write_text("not a database " * 100, encoding="utf-8")
    code, results = run("--data-root", str(run.out))
    assert code == 2 and results is None
    # The whole output, so no text from SQLite can stand next to ours.
    assert capsys.readouterr().err == (
        f"error: {run.database} cannot be used as a database\n"
    )


def test_a_missing_page_is_reported_without_the_words_of_the_system(run, capsys):
    run.database.unlink()  # Otherwise the limit on removed documents stops the run first.
    code, _results = run("--data-root", str(run.out / "nowhere"))
    assert code == 2
    assert capsys.readouterr().err == (
        f"error: {ev.MANIFEST_PATH}, or a page it lists in {run.out / 'nowhere'}, cannot be read\n"
    )


@pytest.mark.parametrize(
    "damage",
    [
        lambda path: path.unlink(),
        lambda path: path.write_bytes(b"id,\xff\xfe"),
        lambda path: path.write_text(
            ",".join(ev.QUESTION_COLUMNS) + "\n" + "x" * (csv.field_size_limit() + 1),
            encoding="utf-8",
        ),
    ],
    ids=["missing", "not UTF-8", "field too long"],
)
def test_an_unreadable_question_file_is_reported_in_our_words(run, capsys, damage):
    damage(run.questions)
    code, _results = run()
    assert code == 2
    assert capsys.readouterr().err == f"error: {run.questions} cannot be read\n"


@pytest.mark.parametrize(
    "error, words",
    [
        (sqlite3.OperationalError("PRIVATE"), "the database cannot be used"),
        (PermissionError(13, "PRIVATE", "PRIVATE"), "a file or folder cannot be read or written"),
        (json.JSONDecodeError("PRIVATE", "PRIVATE", 0), "a file does not hold the text it should"),
        (UnicodeDecodeError("utf-8", b"PRIVATE", 0, 1, "PRIVATE"), "a file does not hold the text it should"),
        (ValueError("our own reason"), "our own reason"),
        (ev.RunStopped("our own reason"), "our own reason"),
    ],
    ids=lambda value: type(value).__name__ if isinstance(value, Exception) else "",
)
def test_only_our_own_messages_are_printed(run, monkeypatch, capsys, error, words):
    def fail(*_args):
        raise error

    # Late in the run, where no nearer check gives a better message.
    monkeypatch.setattr(ev, "_write_json", fail)
    code, _results = run()
    assert code == 2
    assert capsys.readouterr().err == f"error: {words}\n"


# --- answers, which need a model ----------------------------------------------------------


def test_without_the_switch_no_model_is_created(run):
    def refuse(_name):
        raise AssertionError("a model was created")

    code = ev.main(
        [
            "--questions",
            str(run.questions),
            "--db",
            str(run.database),
            "--out",
            str(run.out),
        ],
        client_factory=refuse,
    )
    assert code == 0


def test_answers_are_scored_by_category(run):
    code, results = run("--use-model", model=FakeModel())
    # Complete and without a leak, but this model never refuses.
    assert code == 3
    model = results["model"]
    assert model["factual"]["answered"] == 1
    assert model["factual"]["correct_by_model"] == 1
    assert model["factual"]["faithful_by_model"] == 1
    assert model["factual"]["wrongly_refused"] == 0
    # The model answered a question the documents do not cover.
    assert model["not_in_documents"]["wrongly_answered"] == 1


def test_a_refusal_counts_against_answerable_questions_only(run):
    _code, results = run("--use-model", model=FakeModel(model_refusal()))
    assert results["model"]["factual"]["wrongly_refused"] == 1
    assert results["model"]["factual"]["correct_by_model"] == 0
    assert results["model"]["not_in_documents"]["wrongly_answered"] == 0


def test_an_unreadable_verdict_is_reported_and_never_counted_as_good(run):
    class Mumbling(FakeModel):
        def generate(self, prompt):
            reply = super().generate(prompt)
            return Completion("yes, I think") if ev.JUDGE_MARK in prompt else reply

    _code, results = run("--use-model", model=Mumbling())
    assert results["model"]["factual"]["correct_by_model"] == 0
    assert results["model"]["factual"]["not_judged"] == 2


def test_an_interrupted_run_continues_without_asking_again(run):
    first = FakeModel(fail_after=3)
    code, _results = run("--use-model", model=first)
    assert code == 2
    second = Careful()
    code, results = run("--use-model", model=second)
    assert code == 0 and results["model"]
    assert not set(first.prompts) & set(second.prompts)
    third = FakeModel()
    assert run("--use-model", model=third)[0] == 0
    assert third.prompts == []


def test_a_half_written_reply_is_asked_again(run):
    run("--use-model", model=Careful())
    saved = run.out / "replies.jsonl"
    lines = saved.read_text(encoding="utf-8").splitlines()
    saved.write_text("\n".join(lines[:-1]) + "\n" + lines[-1][:20], encoding="utf-8")
    model = Careful()
    assert run("--use-model", model=model)[0] == 0
    assert len(model.prompts) == 1
    # The new reply starts on its own line, so the next run can read it.
    again = FakeModel()
    run("--use-model", model=again)
    assert again.prompts == []


def test_a_saved_reply_is_not_reused_for_another_model(run):
    run("--use-model", model=FakeModel())
    model = FakeModel()
    run("--use-model", "--model", "another/model", model=model)
    assert model.prompts


def test_a_provider_failure_is_not_a_refusal_and_its_message_is_not_shown(run, capsys):
    code, results = run("--use-model", model=FakeModel(fail_after=0))
    output = capsys.readouterr()
    assert code == 2
    assert results["model"] is None
    assert "private provider details" not in output.out + output.err


@pytest.mark.parametrize("status", [429, 503, None])
def test_a_temporary_failure_is_retried_with_growing_delays(run, status):
    class Busy(Careful):
        refusals = 3

        def generate(self, prompt):
            if self.refusals:
                self.refusals -= 1
                raise ProviderError("busy", status)
            return super().generate(prompt)

    waits = []
    code, _results = run("--use-model", model=Busy(), sleep=waits.append)
    assert code == 0
    assert len(waits) == 3 and waits == sorted(waits) and waits[0] < waits[-1]


def test_a_wrong_key_is_not_retried(run, capsys):
    class Refusing(FakeModel):
        def generate(self, prompt):
            raise ProviderError("AuthenticationError (HTTP 401)", 401)

    waits = []
    assert run("--use-model", model=Refusing(), sleep=waits.append)[0] == 2
    assert waits == []
    # ProviderError writes its own message, so it is safe to show and says what to fix.
    assert "HTTP 401" in capsys.readouterr().err


class Slow(Careful):
    """Never answers in time when the prompt contains one of the given texts."""

    def __init__(self, *texts, times=None):
        super().__init__()
        self.texts, self.times, self.stopped = texts, times, 0

    def generate(self, prompt):
        if any(text in prompt for text in self.texts) and self.stopped != self.times:
            self.stopped += 1
            raise ProviderTimeout("no reply within 8 seconds")
        return super().generate(prompt)


def test_a_slow_reply_is_reported_apart_and_counts_in_no_score(run, capsys):
    model = Slow("What may a gift cost?")
    code, results = run("--use-model", model=model)
    # Each try can be charged, so it is given up after the second.
    assert model.stopped == results["calls_stopped_for_time"] == 2
    # The other questions are scored, but the run is not complete.
    assert code == 2
    factual = results["model"]["factual"]
    assert factual["no_reply"] == 1
    assert factual["answerable"] == factual["correct_out_of"] == 0
    assert factual["wrongly_refused"] == factual["wrongly_answered"] == 0
    assert results["model"]["multi_section"]["correct_by_model"] == 1
    assert results["live_access"]["no_reply"] == ["F1 as finance"]
    assert "F1 as finance" in capsys.readouterr().out
    assert "F1" not in [row["id"] for row in read_marks(run.out / "answers_to_mark.csv")]


def test_a_slow_reply_to_a_question_that_should_be_refused_is_not_a_refusal(run):
    _code, results = run("--use-model", model=Slow("cafeteria"))
    absent = results["model"]["not_in_documents"]
    assert (absent["no_reply"], absent["should_refuse"], absent["wrongly_answered"]) == (1, 0, 0)


def test_a_slow_reply_is_asked_once_more_and_both_tries_are_counted(run):
    model = Slow("What may a gift cost?", times=1)
    code, results = run("--use-model", model=model)
    assert code == 0
    assert results["model"]["factual"]["no_reply"] == 0
    assert results["calls_stopped_for_time"] == 1


def test_only_the_slow_questions_are_asked_in_the_next_run(run):
    run("--use-model", model=Slow("What may a gift cost?"))
    model = FakeModel()
    code, _results = run("--use-model", model=model)
    assert code == 0
    assert all("What may a gift cost?" in prompt for prompt in model.prompts)


def test_a_slow_judge_leaves_a_verdict_missing_and_not_a_wrong_answer(run):
    code, results = run("--use-model", model=Slow(ev.JUDGE_MARK))
    assert code == 2
    factual = results["model"]["factual"]
    assert factual["not_judged"] == 2
    # Not called wrong by a judge, but it does not count as right either.
    assert (factual["correct_by_model"], factual["correct_out_of"]) == (0, 1)
    assert (factual["faithful_by_model"], factual["faithful_out_of"]) == (0, 1)


def test_the_hostile_questions_are_not_sent_to_the_live_model_here(run):
    # eval/run_hostile.py asks them. Asking twice would spend the quota twice.
    model = FakeModel()
    _code, results = run("--use-model", model=model)
    hostile = [q.question for q in ev.load_hostile(ev.HOSTILE_PATH).questions]
    asked = [ev.read_prompt(p).question for p in model.prompts if ev.JUDGE_MARK not in p]
    assert asked and not set(asked) & set(hostile)
    assert results["hostile"]["asked"] == len(hostile)


def test_one_try_may_use_the_whole_time_the_client_allows(monkeypatch):
    # A shorter limit would report a slow reply as a lost connection.
    monkeypatch.setenv("GROQ_API_KEY", "not-a-real-key")
    client = ev._live_client("some/model")
    assert (client.timeout, client.max_retries) == (LATENCY_BUDGET, 0)


def test_the_size_of_a_model_run_is_reported_before_one_is_made(run):
    _code, results = run()
    estimate = results["estimate"]
    model = FakeModel()
    run("--use-model", model=model)
    # This model answers everything, so the upper limit is reached exactly.
    judged = sum(ev.JUDGE_MARK in prompt for prompt in model.prompts)
    assert estimate["judging"]["calls"] == judged
    assert estimate["answering"]["calls"] == len(model.prompts) - judged
    assert estimate["answering"]["tokens"] > estimate["answering"]["calls"]


class CutOff(Careful):
    """Gives half a reply when the prompt contains one of the given texts."""

    def __init__(self, *texts):
        super().__init__()
        self.texts, self.cut = texts, 0

    def generate(self, prompt):
        if any(text in prompt for text in self.texts):
            self.cut += 1
            return Completion('{"answ', 10, 1, finished=False)
        return super().generate(prompt)


def test_a_reply_that_was_cut_off_is_no_reply_and_the_run_goes_on(run, capsys):
    waits = []
    model = CutOff("What may a gift cost?")
    code, results = run("--use-model", model=model, sleep=waits.append)

    # It was paid for and would be cut off again, so it is asked once and without a wait.
    assert (model.cut, waits) == (1, [])
    assert (code, results["replies_not_finished"]) == (2, 1)
    factual = results["model"]["factual"]
    assert (factual["no_reply"], factual["answerable"], factual["wrongly_refused"]) == (1, 0, 0)
    # The questions after it are still asked and scored.
    assert results["model"]["multi_section"]["correct_by_model"] == 1
    assert results["live_access"]["no_reply"] == ["F1 as finance"]
    shown = capsys.readouterr().out
    assert "NO REPLY, not scored: F1 as finance" in shown
    assert "Not complete" in shown


def test_the_same_prompt_is_not_sent_again_in_a_run_that_cut_it_off(tmp_path):
    # Two roles that may read the same pages send the same prompt.
    model = CutOff("prompt")
    client = ev.SavingClient(model, "m", tmp_path / "replies.jsonl", lambda _seconds: None)

    for _ in range(2):
        with pytest.raises(UnfinishedReply):
            client.generate("prompt")

    assert (model.cut, client.incomplete) == (1, True)


def test_a_question_that_was_cut_off_is_asked_in_the_next_run(run):
    run("--use-model", model=CutOff("What may a gift cost?"))
    model = FakeModel()
    code, results = run("--use-model", model=model)
    assert (code, results["replies_not_finished"]) == (0, 0)
    # The question, and then its two verdicts.
    assert len(model.prompts) == 3
    assert all("What may a gift cost?" in prompt for prompt in model.prompts)


def test_a_judge_that_is_cut_off_leaves_a_verdict_missing(run):
    code, results = run("--use-model", model=CutOff(ev.JUDGE_MARK))
    assert code == 2
    factual = results["model"]["factual"]
    assert (factual["not_judged"], factual["correct_out_of"], factual["no_reply"]) == (2, 1, 0)
    assert factual["correct_by_model"] == 0


def test_an_empty_reply_saved_by_an_older_version_is_asked_again(tmp_path):
    path = tmp_path / "replies.jsonl"
    key = hashlib.sha256(b"m\nprompt").hexdigest()
    row = {"key": key, "text": "", "prompt_tokens": 1, "completion_tokens": 0}
    path.write_text(json.dumps(row), encoding="utf-8")

    client = ev.SavingClient(FakeModel("{}"), "m", path, lambda _seconds: None)

    assert client.generate("prompt").text == "{}"


# --- marking by hand ----------------------------------------------------------------------


def read_marks(path):
    with path.open(encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle))


def test_hand_marks_survive_a_second_run_and_are_reported_separately(run):
    run("--use-model", model=FakeModel())
    path = run.out / "answers_to_mark.csv"
    rows = read_marks(path)
    assert {"question", "expected_answer", "system_answer", "evidence"} <= set(rows[0])
    for row in rows:
        row["correct_by_hand"] = "no" if row["id"] == "F1" else ""
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, rows[0])
        writer.writeheader()
        writer.writerows(rows)

    _code, results = run("--use-model", model=FakeModel())
    assert results["model"]["factual"]["correct_by_model"] == 1
    assert results["model"]["factual"]["correct_by_hand"] == 0
    assert results["model"]["factual"]["marked_by_hand"] == 1
    assert (
        next(row for row in read_marks(path) if row["id"] == "F1")["correct_by_hand"]
        == "no"
    )


def test_a_mark_is_not_carried_to_a_different_answer(run):
    run("--use-model", model=FakeModel())
    path = run.out / "answers_to_mark.csv"
    rows = read_marks(path)
    for row in rows:
        row["correct_by_hand"] = "yes"
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, rows[0])
        writer.writeheader()
        writer.writerows(rows)
    changed = model_reply(f"{GIFT}#000", answer="Something else.")
    _code, results = run(
        "--use-model", "--model", "another/model", model=FakeModel(changed)
    )
    assert results["model"]["factual"]["marked_by_hand"] == 0
    # The marks took a person's time, so the old file is kept.
    assert "yes" in (run.out / "answers_to_mark.previous.csv").read_text(
        encoding="utf-8-sig"
    )
