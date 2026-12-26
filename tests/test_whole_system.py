"""The whole system together: a customer's folder, the commands of our guides and the real server.

Every program here is a real process, and the database, the log and the network are real too.
Only the model provider is a stand-in on this computer. It keeps every prompt, so a test can see
what would have left the building.
"""

import csv
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest

from eval.run_evaluation import read_prompt
from src.retrieval.tokenizer import tokenize
from tests.hashes import hashed
from tests.pdfs import text_pdf
from tests.replies import model_refusal, model_reply

ROOT = Path(__file__).resolve().parents[1]
PATIENCE = 60  # Seconds. Only a program that hangs needs them.
KEY = "stand-in-key-zebra"
PASSWORD = "four invented words together"
PEOPLE = {"sana": "student", "lodhi": "lecturer", "rabia": "registrar"}

ACCESS = """
departments = ["public", "teaching", "records"]
excluded_paths = ["students/old"]
[roles]
student = ["public"]
lecturer = ["public", "teaching"]
registrar = ["public", "records"]
[[paths]]
path = "students"
department = "public"
[[paths]]
path = "teaching"
department = "teaching"
[[paths]]
path = "registry"
department = "records"
"""

# Pages under 150 words are left out, so each page needs some ordinary text around its fact.
FILLER = " ".join(["The university office is open on every working day and helps with questions."] * 13)


def page(title, section, fact):
    return f"---\ntitle: {title}\n---\n\n# {title}\n\n{FILLER}\n\n## {section}\n\n{fact} {FILLER}\n"


LIBRARY = page("Library Guide", "Borrowing", "Students may borrow six library books for two weeks.")
WAIVERS = page("Fee Waivers", "Decisions", "The waiver committee phrase is silver heron.")
MARKING = page("Marking Guide", "Moderation", "The moderation phrase is copper lantern.")
FEES = text_pdf(
    f"Admission. {FILLER}",
    f"Payment. Tuition instalments are due on 15 March. {FILLER}",
)
TAKEN = {
    "students/library.md": ("public", LIBRARY.encode()),
    "students/fees.pdf": ("public", FEES),
    "teaching/marking.md": ("teaching", MARKING.encode()),
    "registry/waivers.md": ("records", WAIVERS.encode()),
}
LEFT_OUT = {
    "students/notice.md": b"# Notice\n\nThe gate closes at nine.\n",
    "students/timetable.docx": b"PK invented",
    "students/scan.pdf": text_pdf(""),
    "students/old/rules.md": LIBRARY.encode(),
    "sports/cricket.md": LIBRARY.encode(),
}


class Provider(ThreadingHTTPServer):
    """Answers like Groq: with the passage that shares most words with the question."""

    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), _Provider)
        self.prompts, self.keys, self.mode = [], [], "good"

    @property
    def address(self):
        return f"http://127.0.0.1:{self.server_port}"

    def reply_to(self, prompt):
        read = read_prompt(prompt)
        asked = set(tokenize(read.question))
        if "nonsense" in asked:
            return model_refusal()
        best = max(read.documents, key=lambda d: len(asked & set(tokenize(d["text"]))))
        if self.mode == "invents":
            return model_reply("registry/waivers.md#001", answer="From a page I was never given.")
        return model_reply(best["id"], answer=best["text"][:400])


class _Provider(BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        prompt = body["messages"][0]["content"]
        self.server.prompts.append(prompt)
        self.server.keys.append(self.headers["Authorization"])
        if self.server.mode == "broken":
            status, reply = 500, {"error": {"message": "private provider details"}}
        else:
            message = {"role": "assistant", "content": self.server.reply_to(prompt)}
            status, reply = 200, {
                "id": "1", "object": "chat.completion", "created": 1, "model": body["model"],
                "choices": [{"index": 0, "message": message, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 9, "completion_tokens": 3, "total_tokens": 12},
            }
        content = json.dumps(reply).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def log_message(self, *_):
        pass


class University:
    """One installation in a folder of its own, used only through its commands and its address."""

    def __init__(self, folder, provider):
        self.folder, self.server = folder, None
        self.source, self.data = folder / "university-files", folder / "data"
        self.manifest = folder / "docs" / "data-manifest.csv"
        self.log = folder / "logs" / "queries.jsonl"
        self.output = folder / "server.txt"
        # Nothing of this computer's own settings may reach the installation.
        own = ("API_", "OIDC_", "LIMIT_", "GROQ_", "MODEL_", "QUERY_LOG_", "CHUNK_DB_",
               "ACCESS_CONFIG_", "PAGE_DIR", "EMBEDDINGS_", "OPENAI_", "ANTHROPIC_")
        accounts = {n: {"password_hash": hashed(PASSWORD), "role": r} for n, r in PEOPLE.items()}
        self.settings = {
            **{name: value for name, value in os.environ.items() if not name.startswith(own)},
            "PYTHONPATH": str(ROOT), "PYTHONIOENCODING": "utf-8",
            "ACCESS_CONFIG_PATH": str(folder / "access.toml"),
            "GROQ_API_KEY": KEY, "MODEL_ADDRESS": provider.address,
            "API_TOKEN_SECRET": "only-for-this-test-0123456789-0123456789",
            "API_LOCAL_ACCOUNTS": "1", "API_USERS_JSON": json.dumps(accounts),
            "LIMIT_QUESTIONS_PER_MINUTE": "100",
        }

    def create(self):
        self.manifest.parent.mkdir()
        (self.folder / "access.toml").write_text(ACCESS, encoding="utf-8")
        for name, content in {**{n: c for n, (_, c) in TAKEN.items()}, **LEFT_OUT}.items():
            self.put(name, content)

    def put(self, name, content):
        path = self.source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)

    def run(self, *arguments):
        return subprocess.run(
            [sys.executable, *arguments], cwd=self.folder, env=self.settings, timeout=PATIENCE,
            capture_output=True, text=True, encoding="utf-8",
        )

    def cli(self, *arguments):
        return self.run("-m", "src.cli", *arguments)

    # --- the steps of docs/data-sources.md ---

    def build_manifest(self):
        return self.run("-c", (
            "from pathlib import Path; from src.ingestion.manifest import build_manifest; "
            "build_manifest(Path('university-files'), Path('docs/data-manifest.csv'))"
        ))

    def rows(self):
        with self.manifest.open(encoding="utf-8", newline="") as handle:
            return list(csv.DictReader(handle))

    def copy_pages(self):
        for row in self.rows():
            target = self.data / row["department"] / row["source_path"]
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(self.source / row["source_path"], target)

    def load(self, *options):
        done = self.build_manifest()
        assert done.returncode == 0, done.stderr
        self.copy_pages()
        return self.cli("ingest", *options)

    # --- the server ---

    def start(self):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        self.address = f"http://127.0.0.1:{port}"
        with self.output.open("ab") as output:
            self.server = subprocess.Popen(
                [sys.executable, "-m", "uvicorn", "src.api.app:app", "--workers", "1", "--port", str(port)],
                cwd=self.folder, env=self.settings, stdout=output, stderr=output,
            )
        wait_until(lambda: self.server.poll() is not None or self.ready())
        assert self.server.poll() is None, self.output.read_text(encoding="utf-8", errors="replace")

    def ready(self):
        try:
            return httpx.get(f"{self.address}/health/ready", timeout=5).status_code == 200
        except httpx.HTTPError:
            return False

    def kill(self):
        """Like a power cut for the program: it cannot tidy up."""
        if self.server:
            self.server.kill()
            self.server.wait(PATIENCE)

    def sign_in(self, name):
        reply = httpx.post(
            f"{self.address}/auth/login", json={"username": name, "password": PASSWORD}, timeout=PATIENCE
        )
        assert reply.status_code == 200, reply.text
        return reply.json()["token"]

    def ask(self, token, question):
        return httpx.post(
            f"{self.address}/ask", json={"question": question}, timeout=PATIENCE,
            headers={"Authorization": f"Bearer {token}"},
        )

    def records(self):
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()]


def wait_until(ready):
    end = time.monotonic() + PATIENCE
    while not ready():
        assert time.monotonic() < end, "it never happened"
        time.sleep(0.05)


@pytest.fixture(scope="module")
def provider():
    server = Provider()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


@pytest.fixture(scope="module")
def loaded(tmp_path_factory, provider):
    """A folder with every document loaded, and no server yet."""
    found = University(tmp_path_factory.mktemp("loaded"), provider)
    found.create()
    done = found.load()
    assert done.returncode == 0, done.stderr
    return found.folder


@pytest.fixture(scope="module")
def shared(loaded, tmp_path_factory, provider):
    """One running university for the tests that change nothing in it."""
    folder = tmp_path_factory.mktemp("shared") / "university"
    found = University(shutil.copytree(loaded, folder), provider)
    found.start()
    found.tokens = {name: found.sign_in(name) for name in PEOPLE}
    yield found
    found.kill()


@pytest.fixture
def running(shared, provider):
    provider.mode = "good"
    provider.prompts.clear()
    yield shared
    provider.mode = "good"


@pytest.fixture
def own(loaded, tmp_path, provider):
    """A university of its own, for a test that changes it."""
    provider.mode = "good"
    provider.prompts.clear()
    found = University(shutil.copytree(loaded, tmp_path / "university"), provider)
    found.start()
    yield found
    found.kill()


# --- from the customer's folder to the database (FR-01, FR-25) ---


def test_the_usable_files_are_taken_and_every_other_one_is_named(running):
    done = running.build_manifest()
    assert done.returncode == 0, done.stderr
    assert {row["source_path"]: row["department"] for row in running.rows()} == {
        name: department for name, (department, _) in TAKEN.items()
    }
    report = done.stdout + done.stderr
    for name in LEFT_OUT:
        # A Word file is counted by its type, the others by name.
        assert (".docx" if name.endswith(".docx") else name) in report, name


# --- a question, from the page to the source (FR-02, FR-03, FR-04) ---


def test_an_answer_from_a_pdf_names_its_page(running):
    reply = running.ask(running.tokens["sana"], "When are tuition instalments due?").json()
    assert reply["found"] is True
    assert "15 March" in reply["answer"]
    source, = reply["sources"]
    assert source["id"].startswith("students/fees.pdf#")
    assert source["page"] == 2
    assert "15 March" in source["text"]
    assert reply["citations"] == [source["id"]]


def test_an_answer_from_markdown_names_its_title_and_section(running):
    reply = running.ask(running.tokens["sana"], "How many library books may students borrow?").json()
    source, = reply["sources"]
    assert (source["title"], source["section"], source["page"]) == ("Library Guide", "Borrowing", None)
    assert "six library books" in source["text"]


def test_the_command_line_finds_the_same_passage(running):
    done = running.cli("ask", "--role", "student", "When are tuition instalments due?")
    assert done.returncode == 0, done.stderr
    assert "students/fees.pdf" in done.stdout


# --- who may read what (FR-05, FR-10, NFR about leaks) ---

SECRETS = {
    "silver heron": ("What is the waiver committee phrase?", {"rabia"}),
    "copper lantern": ("What is the moderation phrase?", {"lodhi"}),
}


@pytest.mark.parametrize("name", PEOPLE)
@pytest.mark.parametrize("secret", SECRETS)
def test_a_secret_reaches_only_its_readers_and_only_their_prompt(running, provider, name, secret):
    question, readers = SECRETS[secret]
    reply = running.ask(running.tokens[name], question)
    assert reply.status_code == 200
    # In the prompt too: what the provider gets has already left the building.
    seen = secret in reply.text, any(secret in prompt for prompt in provider.prompts)
    assert seen == ((True, True) if name in readers else (False, False))
    command = running.cli("ask", "--role", PEOPLE[name], question)
    assert command.returncode == 0, command.stderr
    assert (secret in command.stdout) == (name in readers)


def test_a_model_that_invents_a_source_gets_no_answer_through(running, provider):
    provider.mode = "invents"
    invented = running.ask(running.tokens["sana"], "What is the waiver committee phrase?")
    provider.mode = "good"
    missing = running.ask(running.tokens["sana"], "Is there any nonsense about the office?")
    assert provider.prompts, "the model was never asked"
    # The same words for a page that is hidden and for one that does not exist.
    assert (invented.status_code, invented.json()) == (missing.status_code, missing.json())
    assert invented.json()["found"] is False and invented.json()["sources"] == []


def test_without_a_sign_in_nobody_gets_an_answer(running, provider):
    for token in ("none", "zebra", running.tokens["sana"][:-3] + "abc"):
        assert running.ask(token, "How many library books may students borrow?").status_code == 401
    assert provider.prompts == []


# --- when the provider fails ---


def test_a_broken_provider_is_an_error_and_never_an_answer(running, provider):
    question = "How many library books may students borrow?"
    provider.mode = "broken"
    reply = running.ask(running.tokens["sana"], question)
    assert reply.status_code == 503
    assert "private" not in reply.text and "found" not in reply.json()
    provider.mode = "good"
    assert running.ask(running.tokens["sana"], question).json()["found"] is True


# --- changes while the service runs (FR-14, FR-15, FR-24) ---


def test_new_changed_and_withdrawn_pages_reach_the_running_service(own, provider):
    sana, rabia = own.sign_in("sana"), own.sign_in("rabia")
    assert "silver heron" in own.ask(rabia, "What is the waiver committee phrase?").text

    own.put("students/library.md", LIBRARY.replace("six library", "nine library").encode())
    own.put("students/hostel.md", page("Hostel", "Rooms", "A shared hostel room costs 18000 rupees.").encode())
    (own.source / "registry/waivers.md").unlink()
    # One of four documents would go. That could be a mistake, so somebody has to confirm it.
    done = own.load()
    assert done.returncode != 0 and "--max-removed-share" in done.stderr
    assert "silver heron" in own.ask(rabia, "What is the waiver committee phrase?").text

    done = own.load("--max-removed-share", "0.5")
    assert done.returncode == 0, done.stderr
    # The first question after a change may still get the old copy. FR-15 allows 60 seconds.
    changed = time.monotonic()
    question = "How many library books may students borrow?"
    wait_until(lambda: "nine library books" in own.ask(sana, question).json()["answer"])
    assert time.monotonic() - changed < 60
    provider.prompts.clear()

    assert "nine library books" in own.ask(sana, question).json()["answer"]
    assert "18000" in own.ask(sana, "What does a shared hostel room cost?").json()["answer"]
    assert "silver heron" not in own.ask(rabia, "What is the waiver committee phrase?").text
    assert not any("silver heron" in p or "six library" in p for p in provider.prompts)


def test_a_failed_load_leaves_the_running_service_as_it_was(own):
    sana = own.sign_in("sana")
    own.put("students/library.md", LIBRARY.replace("six library", "nine library").encode())
    assert own.build_manifest().returncode == 0
    # The page was not copied, so the file in data/ does not fit the manifest.
    done = own.cli("ingest")
    assert done.returncode != 0 and "students/library.md" in done.stderr
    assert "Traceback" not in done.stderr
    assert "six library books" in own.ask(sana, "How many library books may students borrow?").json()["answer"]


# --- the end of the service, and what stays (FR-17, FR-18) ---


def test_after_a_crash_the_log_is_whole_and_old_sign_ins_are_over(own):
    question = "How many library books may students borrow?"
    token = own.sign_in("sana")
    assert own.ask(token, question).status_code == 200
    # The record is written a moment after the reply.
    wait_until(lambda: len(own.records()) == 2)
    own.kill()
    own.start()
    assert own.ask(token, question).status_code == 401
    assert own.ask(own.sign_in("sana"), question).json()["found"] is True
    # Only the answers are counted, because the refused token may get a line of its own.
    wait_until(lambda: [r["status"] for r in own.records()].count("found") == 2)
    done = own.cli("verify-log")
    assert done.returncode == 0, done.stdout + done.stderr


def test_signing_out_ends_the_token(running):
    token = running.sign_in("sana")
    out = httpx.post(f"{running.address}/auth/logout", headers={"Authorization": f"Bearer {token}"}, timeout=PATIENCE)
    assert out.status_code == 204
    assert running.ask(token, "How many library books may students borrow?").status_code == 401


def test_the_log_says_who_asked_and_nothing_private_is_written_anywhere(own, provider):
    token = own.sign_in("rabia")
    assert own.ask(token, "What is the waiver committee phrase?").json()["found"] is True
    wait_until(lambda: len(own.records()) == 2)
    signed_in, asked = own.records()
    assert (signed_in["event"], signed_in["status"], signed_in["user"]) == ("sign_in", "success", "rabia")
    assert (asked["user"], asked["role"]) == ("rabia", "registrar")
    assert any(chunk_id.startswith("registry/waivers.md#") for chunk_id in asked["citations"])
    assert set(provider.keys) == {f"Bearer {KEY}"}

    written = own.log.read_text(encoding="utf-8") + own.output.read_text(encoding="utf-8", errors="replace")
    for private in (KEY, PASSWORD, token, "silver heron", "waiver committee", own.settings["API_TOKEN_SECRET"]):
        assert private not in written
    assert not re.search(r"Traceback|ERROR", written)


def test_an_administrator_ends_the_access_of_one_person_at_once(own):
    question = "How many library books may students borrow?"
    made = own.cli("admin-key")
    assert made.returncode == 0, made.stderr
    key, stored = re.findall(r":\s+(\S+)$", made.stdout, re.MULTILINE)
    own.kill()
    own.settings["API_ADMIN_KEYS_JSON"] = json.dumps({"sara": stored})
    own.start()
    sana, rabia = own.sign_in("sana"), own.sign_in("rabia")

    def end(with_key):
        return httpx.post(
            f"{own.address}/admin/end-access", json={"user": "sana"}, timeout=PATIENCE,
            headers={"Authorization": f"Bearer {with_key}"},
        )

    # Neither a sign-in nor the stored hash is a key.
    assert [end(wrong).status_code for wrong in (rabia, stored)] == [401, 401]
    assert own.ask(sana, question).status_code == 200
    assert end(key).json() == {"user": "sana", "tokens": 1, "tickets": 0}
    assert own.ask(sana, question).status_code == 401
    assert own.ask(rabia, question).status_code == 200
    again = httpx.post(
        f"{own.address}/auth/login", json={"username": "sana", "password": PASSWORD}, timeout=PATIENCE
    )
    assert again.status_code == 401
