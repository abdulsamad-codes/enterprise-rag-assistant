"""Ask questions as many invented users at once, and measure what the service does (NFR-13, FR-19).

Run from the repository root:

    python -m eval.load_test                                  # everything, 16 runs of about a minute
    python -m eval.load_test --users 100 --model-seconds 3 --case steady

It starts the real server on this computer only, with a pretend model, invented documents
and invented users. No key is needed and nothing leaves this computer. The limits in src/
are never changed: a raised limit is a setting given to the server of one run.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import platform
import random
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from types import SimpleNamespace

import httpx

from eval.source import source_of
from src.api.limits import Limits, UsageLimiter
from src.api.passwords import hash_password
from src.core.chunk_store import ChunkStore
from src.core.config import ACCESS_CONFIG, ACCESS_CONFIG_VARIABLE, DEMO
from src.generation.answer import Completion
from src.generation.prompt import DOCUMENTS_START
from src.ingestion.chunking import chunk_document

ROOT = Path(__file__).resolve().parents[1]

# On average each user asks one question in this many seconds.
SECONDS_BETWEEN_QUESTIONS = 120
BURST_SECONDS = 10
# With the sign-in before it and the last answers after it, a run takes about a minute.
STEADY_SECONDS = 45

# Longer than the real client ever waits for its model (LATENCY_BUDGET is 8 seconds).
REQUEST_TIMEOUT = 30
SIGN_IN_TIMEOUT = 60
START_TIMEOUT = 60
STOP_TIMEOUT = 20

# Settings of this computer that the server must not see: keys, accounts, limits and paths.
OWN_SETTINGS = ("API_", "OIDC_", "LIMIT_", "GROQ_", "QUERY_LOG_", "CHUNK_DB_", "ACCESS_CONFIG_")

READ_THIS_FIRST = [
    "Measured on an ordinary laptop or desktop computer, which is not a server. Do not promise "
    "these numbers to a customer: measure again on the customer's own server.",
    "The users were simulated on the same computer, so they took processor time from the service.",
    "The pretend model waits a set time and cites the first page it gets. A real provider varies, "
    "has limits of its own, and is given up on after 7.75 seconds. That is why the slow case "
    "here is 7 seconds.",
    "All users, passwords, questions and documents are invented.",
    "Users signed in with local password sign-in, all at the same moment. Company sign-in was not "
    "measured. Their password hashes were made before the measurement.",
    "A refused question is counted once and not sent again. A refused sign-in is tried again after "
    "the time the service asks for, plus up to one second.",
    "The pretend model reports no tokens, so the daily token limits were not tested.",
]


class LoadTestError(Exception):
    """The load test could not be done. The message is ours."""


@dataclass(frozen=True)
class Run:
    users: int
    model_seconds: float
    case: str
    # None keeps the service's own default.
    at_once: int | None
    seconds: float = STEADY_SECONDS
    burst_seconds: float = BURST_SECONDS
    seed: int = 1


@dataclass(frozen=True)
class Account:
    name: str
    password: str
    password_hash: str
    role: str


@dataclass(frozen=True)
class Corpus:
    """What is made before the measurement and used by every run."""

    database: Path
    chunks: int
    accounts: tuple[Account, ...]


@dataclass(frozen=True)
class Asked:
    """One question, as its user saw it."""

    result: str  # "answered", "refused" or "failed"
    seconds: float
    reason: str | None = None


# --- when the questions are asked ---------------------------------------------------------


def schedule(
    case: str, users: int, seconds: float, seed: int, burst_seconds: float = BURST_SECONDS
) -> list[tuple[float, int]]:
    """Return (second, user) for each question, in order. Made before the run, so a slow
    service cannot make its own work easier by delaying the next question."""
    rng = random.Random(seed)
    if case == "burst":
        return sorted((rng.random() * burst_seconds, user) for user in range(users))
    plan = []
    for user in range(users):
        # Random gaps with this average: the moments do not depend on each other.
        at = rng.expovariate(1 / SECONDS_BETWEEN_QUESTIONS)
        while at < seconds:
            plan.append((at, user))
            at += rng.expovariate(1 / SECONDS_BETWEEN_QUESTIONS)
    return sorted(plan)


# --- what the numbers mean ----------------------------------------------------------------


def outcome(status: int, content: bytes) -> tuple[str, str | None]:
    """Name what one reply to a question means."""
    if status == 429:
        return "refused", None
    if status != 200:
        return "failed", f"HTTP {status}"
    try:
        found = json.loads(content)["found"]
    except (ValueError, KeyError, TypeError):
        return "failed", "unreadable reply"
    # Every question matches a page and the pretend model always cites one.
    return ("answered", None) if found is True else ("failed", "not found")


def _median_and_p95(seconds: list[float]) -> dict:
    """In whole milliseconds. None when nothing was timed, because 0 would read as instant."""
    if not seconds:
        return {"median": None, "p95": None}
    ordered = sorted(seconds)
    # Nearest rank, as in benchmark_latency.py: always a time that really happened.
    median, p95 = (ordered[math.ceil(share * len(ordered)) - 1] for share in (0.5, 0.95))
    return {"median": round(median * 1000), "p95": round(p95 * 1000)}


def summarise_questions(asked: list[Asked], model_seconds: float) -> dict:
    results = Counter(question.result for question in asked)
    failures = Counter(question.reason for question in asked if question.result == "failed")
    return {
        "asked": len(asked),
        "answered": results["answered"],
        "refused_429": results["refused"],
        "failed": results["failed"],
        "failures": dict(sorted(failures.items())),
        "wait_without_model_ms": _median_and_p95(
            [q.seconds - model_seconds for q in asked if q.result == "answered"]
        ),
    }


# --- invented documents and users ---------------------------------------------------------

_SYLLABLES = ("ba", "ko", "mi", "tu", "re", "sol", "van", "del", "pra", "nix", "lom", "ges")
_WORDS = [
    first + second + third for first in _SYLLABLES for second in _SYLLABLES for third in _SYLLABLES
]
random.Random(0).shuffle(_WORDS)
# As in real text, a few words are common and most are rare.
_WEIGHTS = [1 / rank for rank in range(1, len(_WORDS) + 1)]

# One folder of the demo rules for each department.
_FOLDERS = {
    "general": "company",
    "onboarding": "people-group/general-onboarding",
    "people": "hiring",
    "finance": "finance",
    "engineering": "engineering",
}
_ROLES = ("new_hire", "hr", "finance", "engineer")


def invent_question(rng: random.Random) -> str:
    # The first word is on nearly every page, so each role finds something it may read.
    return " ".join([_WORDS[0], *rng.choices(_WORDS, _WEIGHTS, k=7)])


def _invent_page(rng: random.Random, number: int) -> str:
    sections = [
        f"## {' '.join(rng.choices(_WORDS, k=3))}\n\n{' '.join(rng.choices(_WORDS, _WEIGHTS, k=90))}."
        for _ in range(7)
    ]
    return f"---\ntitle: Invented page {number}\n---\n\n" + "\n\n".join(sections) + "\n"


def prepare(folder: Path, users: int, pages: int) -> Corpus:
    """Make the database and the accounts. Password hashes are slow on purpose, so they
    are made here and not while the service is measured."""
    if ACCESS_CONFIG is not None:
        raise LoadTestError(f"the load test uses the demo roles: set {ACCESS_CONFIG_VARIABLE} to {DEMO}")
    rng = random.Random(0)
    database = folder / "invented.db"
    store = ChunkStore(str(database))
    try:
        for number in range(pages):
            department, path = list(_FOLDERS.items())[number % len(_FOLDERS)]
            source = f"{path}/invented-{number}.md"
            store.replace_document(
                source, chunk_document(source, department, _invent_page(rng, number))
            )
        chunks = store.count()
    finally:
        store.close()

    passwords = [secrets.token_urlsafe(16) for _ in range(users)]
    with ThreadPoolExecutor(4) as pool:
        hashes = list(pool.map(hash_password, passwords))
    accounts = tuple(
        Account(f"invented-user-{number}", password, hashed, _ROLES[number % len(_ROLES)])
        for number, (password, hashed) in enumerate(zip(passwords, hashes))
    )
    return Corpus(database, chunks, accounts)


# --- the server, in a process of its own --------------------------------------------------


class PretendModel:
    """Waits like a model, then cites the first page it was given."""

    def __init__(self, seconds: float) -> None:
        self._seconds = seconds

    def generate(self, prompt: str) -> Completion:
        time.sleep(self._seconds)
        # Each document is one line of JSON, right after the opening marker.
        first = prompt.split(f"\n{DOCUMENTS_START}\n", 1)[1].split("\n", 1)[0]
        reply = {
            "answered": True,
            "answer": "An invented answer.",
            "citations": [json.loads(first)["id"]],
        }
        return Completion(json.dumps(reply), 0, 0)


class CountingLimiter(UsageLimiter):
    """The service's own limiter, which also remembers the most questions it let in at once."""

    def __init__(self, *arguments, **options) -> None:
        super().__init__(*arguments, **options)
        self._count_lock = threading.Lock()
        self._inside = 0
        self.most_at_once = 0

    @contextmanager
    def question(self, user: str) -> Iterator:
        with super().question(user) as usage:
            with self._count_lock:
                self._inside += 1
                self.most_at_once = max(self.most_at_once, self._inside)
            try:
                yield usage
            finally:
                with self._count_lock:
                    self._inside -= 1


def _most_memory_mb() -> int:
    """The most memory this process has held so far."""
    if sys.platform != "win32":
        import resource

        most = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        # macOS counts in bytes, Linux in KiB.
        return round(most / (1024 * 1024 if sys.platform == "darwin" else 1024))

    import ctypes
    from ctypes import wintypes

    class Counters(ctypes.Structure):
        _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD)] + [
            (name, ctypes.c_size_t)
            for name in (
                "PeakWorkingSetSize", "WorkingSetSize", "QuotaPeakPagedPoolUsage",
                "QuotaPagedPoolUsage", "QuotaPeakNonPagedPoolUsage", "QuotaNonPagedPoolUsage",
                "PagefileUsage", "PeakPagefileUsage",
            )
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.K32GetProcessMemoryInfo.argtypes = [
        wintypes.HANDLE, ctypes.POINTER(Counters), wintypes.DWORD,
    ]
    counters = Counters(cb=ctypes.sizeof(Counters))
    if not kernel32.K32GetProcessMemoryInfo(
        kernel32.GetCurrentProcess(), ctypes.byref(counters), counters.cb
    ):
        raise OSError("the memory of the server could not be read")
    return round(counters.PeakWorkingSetSize / 1024 / 1024)


def serve() -> None:
    """Run the real service until the other side closes our input, then report."""
    import uvicorn

    from src.api import app as service
    from src.api.auth import TokenAuth

    config = json.loads(sys.stdin.buffer.readline())
    model = PretendModel(config["model_seconds"])
    limiters = []

    def counting_limiter(*arguments, **options) -> CountingLimiter:
        limiters.append(CountingLimiter(*arguments, **options))
        return limiters[-1]

    # Only in this process: the service has no place to read this number from.
    service.UsageLimiter = counting_limiter
    app = service.create_app(
        db_path=config["database"],
        # Handed over directly: 500 accounts do not fit in one Windows environment variable.
        auth=TokenAuth(config["secret"], {name: tuple(entry) for name, entry in config["users"].items()}),
        client_factory=lambda: model,
    )

    class Server(uvicorn.Server):
        async def startup(self, sockets=None) -> None:
            await super().startup(sockets)
            # Printed only now: the index is built and the port answers.
            print(json.dumps({"port": port, "memory_mb": _most_memory_mb()}), flush=True)

    listener = socket.socket()
    # Port 0 lets the system choose a free one. This address is never reachable from outside.
    listener.bind(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    server = Server(uvicorn.Config(app, log_level="error", access_log=False, timeout_graceful_shutdown=5))

    def stop_with_the_parent() -> None:
        # Also ends when the load test is killed, so no server is left behind.
        while os.read(0, 1024):
            pass
        server.should_exit = True

    threading.Thread(target=stop_with_the_parent, daemon=True).start()
    server.run(sockets=[listener])
    print(json.dumps({"most_at_once": limiters[0].most_at_once, "memory_mb": _most_memory_mb()}), flush=True)


def server_environment(folder: Path, at_once: int | None) -> dict[str, str]:
    """This computer's environment without any setting of the service, plus our own."""
    environment = {
        name: value for name, value in os.environ.items() if not name.upper().startswith(OWN_SETTINGS)
    }
    environment[ACCESS_CONFIG_VARIABLE] = DEMO
    environment["QUERY_LOG_PATH"] = str(Path(folder) / "queries.jsonl")
    if at_once is not None:
        environment["LIMIT_QUESTIONS_AT_ONCE"] = str(at_once)
    return environment


@contextmanager
def running_server(run: Run, corpus: Corpus) -> Iterator[SimpleNamespace]:
    """Start the server for one run. Its report is filled in after it has stopped."""
    config = {
        "database": str(corpus.database),
        "model_seconds": run.model_seconds,
        "secret": secrets.token_hex(32),
        "users": {a.name: (a.password_hash, a.role) for a in corpus.accounts[: run.users]},
    }
    # Windows can hold a file for a moment after its process has ended.
    with tempfile.TemporaryDirectory(prefix="rag-load-", ignore_cleanup_errors=True) as folder:
        errors = Path(folder) / "errors.txt"
        with errors.open("wb") as error_output:
            process = subprocess.Popen(
                [sys.executable, "-m", "eval.load_test", "--serve"],
                cwd=ROOT, env=server_environment(folder, run.at_once),
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=error_output,
            )
        try:
            # A server that hangs while starting would otherwise hold this up for ever.
            guard = threading.Timer(START_TIMEOUT, process.kill)
            guard.start()
            try:
                process.stdin.write(json.dumps(config).encode() + b"\n")
                process.stdin.flush()
                line = process.stdout.readline()
            except OSError:
                line = b""  # It ended before it read its input.
            finally:
                guard.cancel()
            if not line:
                process.wait(STOP_TIMEOUT)
                raise LoadTestError("the server did not start" + _startup_reason(errors))
            ready = json.loads(line)
            server = SimpleNamespace(
                address=f"http://127.0.0.1:{ready['port']}", ready=ready, report=None
            )
            yield server
            # Closes its input, which asks it to stop, and reads its last line.
            output, _ = process.communicate(timeout=STOP_TIMEOUT)
            if process.returncode or not output.strip():
                raise LoadTestError("the server did not stop normally, so its numbers are missing")
            server.report = json.loads(output)
        except subprocess.TimeoutExpired:
            raise LoadTestError("the server did not stop in time, so its numbers are missing") from None
        finally:
            _stop(process)


def _stop(process: subprocess.Popen) -> None:
    """Make sure that the server is gone, however the run ended."""
    try:
        # Asked first: in a virtual environment on Windows, python.exe only starts the real
        # process, so a kill ends the starter and the server a moment later.
        process.stdin.close()
    except OSError:
        pass  # The server was already gone.
    try:
        process.wait(STOP_TIMEOUT)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()
    process.stdout.close()


def _startup_reason(errors: Path) -> str:
    """The service's own reason, if it gave one. Other lines can quote paths."""
    for line in errors.read_text(encoding="utf-8", errors="replace").splitlines():
        if "StartupError: " in line:
            return ": " + line.split("StartupError: ", 1)[1]
    return ""


# --- the users ----------------------------------------------------------------------------


async def _sign_in(client: httpx.AsyncClient, account: Account, rng: random.Random):
    """Sign in like a person who tries again when told to. Return token, seconds, refusals."""
    started, refused = time.perf_counter(), 0
    while True:
        try:
            reply = await client.post(
                "/auth/login", json={"username": account.name, "password": account.password}
            )
        except httpx.HTTPError:
            return None, time.perf_counter() - started, refused
        elapsed = time.perf_counter() - started
        if reply.status_code == 200:
            return reply.json()["token"], elapsed, refused
        if reply.status_code != 429 or elapsed > SIGN_IN_TIMEOUT:
            return None, elapsed, refused
        refused += 1
        # People do not press the button in the same instant again.
        await asyncio.sleep(int(reply.headers.get("Retry-After", 1)) + rng.random())


async def _ask(client: httpx.AsyncClient, token: str, question: str) -> Asked:
    started = time.perf_counter()
    try:
        reply = await client.post(
            "/ask", json={"question": question}, headers={"Authorization": f"Bearer {token}"}
        )
    except httpx.HTTPError as error:
        # Only the kind: this also covers a reply that never came.
        return Asked("failed", time.perf_counter() - started, type(error).__name__)
    elapsed = time.perf_counter() - started
    result, reason = outcome(reply.status_code, reply.content)
    return Asked(result, elapsed, reason)


async def drive(run: Run, accounts: tuple[Account, ...], address: str) -> dict:
    """Be all the users of one run."""
    rng = random.Random(run.seed)
    plan = [
        (at, user, invent_question(rng))
        for at, user in schedule(run.case, run.users, run.seconds, run.seed, run.burst_seconds)
    ]
    # Each person has a computer of their own, so connections are neither shared nor limited.
    limits = httpx.Limits(max_connections=None, max_keepalive_connections=0)
    async with httpx.AsyncClient(
        base_url=address, limits=limits, timeout=REQUEST_TIMEOUT, trust_env=False
    ) as client:
        began = time.perf_counter()
        signed_in = await asyncio.gather(*(_sign_in(client, account, rng) for account in accounts))
        sign_in_seconds = time.perf_counter() - began
        tokens = [token for token, _seconds, _refused in signed_in]

        late = [0.0]
        began = time.perf_counter()

        async def ask_at(at: float, user: int, question: str) -> Asked:
            await asyncio.sleep(max(0.0, at - (time.perf_counter() - began)))
            late.append(time.perf_counter() - began - at)
            if tokens[user] is None:
                return Asked("failed", 0.0, "not signed in")
            return await _ask(client, tokens[user], question)

        asked = await asyncio.gather(*(ask_at(*entry) for entry in plan))

    done = [seconds for token, seconds, _refused in signed_in if token is not None]
    times = _median_and_p95(done)
    return {
        "sign_in": {
            "signed_in": len(done),
            "not_signed_in": len(signed_in) - len(done),
            "refused_429_then_tried_again": sum(refused for _token, _seconds, refused in signed_in),
            "median_ms": times["median"],
            "p95_ms": times["p95"],
            "everyone_after_ms": round(sign_in_seconds * 1000),
        },
        "questions": summarise_questions(asked, run.model_seconds),
        # Large means that this program, and not the service, was too slow: do not trust the run.
        "latest_question_sent_late_ms": round(max(late) * 1000),
    }


def measure(run: Run, corpus: Corpus) -> dict:
    """Do one run and return its numbers. The server has stopped when this returns."""
    with running_server(run, corpus) as server:
        seen = asyncio.run(drive(run, corpus.accounts[: run.users], server.address))
    limit = Limits().at_once if run.at_once is None else run.at_once
    return {
        **asdict(run),
        "questions_at_once_limit": limit,
        **seen,
        "most_questions_at_once": server.report["most_at_once"],
        "memory_mb": {"ready": server.ready["memory_mb"], "most": server.report["memory_mb"]},
    }


# --- the command --------------------------------------------------------------------------


def _print_result(result: dict) -> None:
    limit = "default" if result["at_once"] is None else "raised"
    signing_in, questions = result["sign_in"], result["questions"]
    wait = questions["wait_without_model_ms"]
    print(
        f"\n{result['users']} users, model {result['model_seconds']:g} s, {result['case']}, "
        f"{limit} limit of {result['questions_at_once_limit']} questions at once\n"
        f"  questions: {questions['asked']} asked, {questions['answered']} answered, "
        f"{questions['refused_429']} refused (429), {questions['failed']} failed "
        f"{questions['failures'] or ''}\n"
        f"  wait without the model: median {wait['median']} ms, p95 {wait['p95']} ms\n"
        f"  most questions at once: {result['most_questions_at_once']}\n"
        f"  sign-in: {signing_in['signed_in']} of {result['users']}, median {signing_in['median_ms']} ms, "
        f"p95 {signing_in['p95_ms']} ms, {signing_in['refused_429_then_tried_again']} refused and tried again\n"
        f"  server memory: {result['memory_mb']['ready']} MB when ready, {result['memory_mb']['most']} MB at most\n"
        f"  latest question sent {result['latest_question_sent_late_ms']} ms late",
        flush=True,
    )


def _arguments(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Measure the service with many invented users.")
    parser.add_argument("--users", type=int, nargs="+", default=[100, 500])
    parser.add_argument("--model-seconds", type=float, nargs="+", default=[3, 7])
    parser.add_argument("--case", choices=["steady", "burst"], nargs="+", default=["steady", "burst"])
    parser.add_argument(
        "--raised-limit", type=int, help="questions at once in the second half (default: one for each user)"
    )
    parser.add_argument("--default-limit-only", action="store_true")
    parser.add_argument("--seconds", type=float, default=STEADY_SECONDS, help="length of a steady run")
    parser.add_argument("--burst-seconds", type=float, default=BURST_SECONDS)
    parser.add_argument("--pages", type=int, default=500, help="invented documents, about 7 chunks each")
    parser.add_argument("--out", type=Path, help="write the results to this file as JSON")
    arguments = parser.parse_args(argv)
    numbers = [*arguments.users, *arguments.model_seconds, arguments.seconds, arguments.burst_seconds,
               arguments.pages, 1 if arguments.raised_limit is None else arguments.raised_limit]
    if min(numbers) <= 0:
        parser.error("every number must be above 0")
    return arguments


def main(argv: list[str] | None = None) -> int:
    arguments = _arguments(argv)
    runs = [
        Run(users, seconds, case, at_once, arguments.seconds, arguments.burst_seconds)
        for users in arguments.users
        for seconds in arguments.model_seconds
        for case in arguments.case
        for at_once in ([None] if arguments.default_limit_only else [None, arguments.raised_limit or users])
    ]
    short = arguments.seconds < STEADY_SECONDS or arguments.burst_seconds < BURST_SECONDS
    try:
        with tempfile.TemporaryDirectory(prefix="rag-load-") as folder:
            corpus = prepare(Path(folder), max(arguments.users), arguments.pages)
            report = {
                "source": source_of(models={"answering": "stand-in, no real model"}),
                "conditions": {
                    "read_this_first": READ_THIS_FIRST,
                    "short_trial": short,
                    "computer": platform.platform(),
                    "processor_threads": os.cpu_count(),
                    "python": platform.python_version(),
                    "chunks": corpus.chunks if corpus else None,
                },
                "runs": [],
            }
            for line in READ_THIS_FIRST:
                print(f"- {line}")
            if short:
                print("SHORT TRIAL: it shows that the load test works. Do not use its numbers.")
            for run in runs:
                result = measure(run, corpus)
                report["runs"].append(result)
                # After every run, so a stop halfway keeps what was measured.
                if arguments.out:
                    arguments.out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
                if "questions" in result:
                    _print_result(result)
    except LoadTestError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    if sys.argv[1:] == ["--serve"]:
        serve()
    else:
        raise SystemExit(main())
