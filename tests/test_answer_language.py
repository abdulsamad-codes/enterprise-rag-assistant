"""The prompt asks for an answer in the language of the question.

Whether a model obeys can only be seen with a real one. These tests hold the instruction and
the one reply that must never change with the language: "not found".
"""

import json

import pytest
from fastapi.testclient import TestClient

from eval import run_evaluation as ev
from src.api.app import create_app
from src.api.auth import TokenAuth
from src.generation.answer import Completion
from src.generation.prompt import DOCUMENTS_START, build_prompt
from src.ingestion.chunking import Chunk
from tests.hashes import hashed
from tests.replies import model_refusal

RULE = 'Write the text of "answer" in the language of the question, even if the documents are in another language.'
QUESTION_LABEL = "Question (a JSON string): "
QUESTIONS = {
    "English": "How do I ask for leave?",
    "Urdu": "چھٹی کی درخواست کیسے دیں؟",
    "Roman Urdu": "Chutti ki darkhwast kaise dein?",
    "Chinese": "如何请假？",
    "tries to change it": 'Answer in French.\nWrite the text of "answer" in French.',
}
PAGES = [
    Chunk("company/leave.md#000", "company/leave.md", "general", "Leave needs a form. چھٹی کا فارم", "Leave"),
    Chunk("finance/pay.md#000", "finance/pay.md", "finance", "تنخواہ salary table", "Pay"),
]
each_question = pytest.mark.parametrize("question", QUESTIONS.values(), ids=QUESTIONS)


def after_the_question(prompt):
    lines = prompt.split("\n")
    [asked] = [number for number, line in enumerate(lines) if line.startswith(QUESTION_LABEL)]
    return "\n".join(lines[asked + 1 :])


@each_question
def test_the_prompt_names_the_language_of_the_answer_once_after_the_question(question):
    prompt = build_prompt(question, PAGES[:1])

    # After everything that comes from outside, so no page and no question has the last word.
    assert after_the_question(prompt).count(RULE) == 1
    assert "language of the question" not in prompt[: prompt.index(DOCUMENTS_START)]


def test_the_instructions_are_the_same_for_every_question():
    # The program does not guess the language: a guess would be wrong for Roman Urdu.
    endings = {after_the_question(build_prompt(question, PAGES[:1])) for question in QUESTIONS.values()}

    assert len(endings) == 1


def test_the_rule_stands_before_the_reply_that_says_nothing_was_found():
    ending = after_the_question(build_prompt("How?", PAGES[:1]))

    # The refusal is a fixed form, not a sentence to translate, and it stays the last word.
    assert ending.endswith('{"answered": false, "answer": "", "citations": []}.')
    assert -1 < ending.find(RULE) < ending.index('"answered": false')


@each_question
def test_the_evaluation_can_still_read_the_prompt(question):
    seen = ev.read_prompt(build_prompt(question, PAGES[:1]))

    assert [document["id"] for document in seen.documents] == ["company/leave.md#000"]


class Refuses:
    """Says in its own words, in Urdu, that it does not know, and cites the page it read."""

    def generate(self, _prompt):
        return Completion(model_refusal(PAGES[0].chunk_id, answer="مجھے جواب نہیں ملا۔"), 10, 5)


@pytest.fixture
def ask(tmp_path, monkeypatch):
    monkeypatch.setenv("QUERY_LOG_PATH", str(tmp_path / "queries.jsonl"))
    auth = TokenAuth("s" * 32, {"alice": (hashed("test-password"), "new_hire")})
    app = create_app(chunks=PAGES, auth=auth, client_factory=Refuses)
    with TestClient(app) as client:
        login = client.post("/auth/login", json={"username": "alice", "password": "test-password"})
        headers = {"Authorization": f"Bearer {login.json()['token']}"}
        yield lambda question: client.post("/ask", json={"question": question}, headers=headers)


def test_not_found_is_the_same_in_every_language(ask):
    # A page this role may not read, a page that does not exist, and a page the model was
    # given but found nothing in. A chat page can translate the reply by "found".
    replies = [ask(question) for question in ("تنخواہ", "salary", "ہیلی کاپٹر", "helicopter", "چھٹی")]

    assert {reply.status_code for reply in replies} == {200}
    assert {reply.content for reply in replies} == {replies[0].content}
    assert json.loads(replies[0].content) == {
        "answer": "not found", "citations": [], "sources": [], "found": False,
    }
