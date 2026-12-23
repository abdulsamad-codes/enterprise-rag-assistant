"""Command line entry point for development and demos; the API arrives in iteration 3."""

import argparse
import getpass
import sqlite3
import sys
from pathlib import Path

from src.api.passwords import MAX_PASSWORD_LENGTH, hash_password
from src.core.chunk_store import ChunkStore
from src.core.config import KNOWN_DEPARTMENTS, allowed_departments
from src.core.query_log import log_files, verify_log
from src.generation.answer import answer_question
from src.generation.citations import NOT_FOUND
from src.generation.groq_client import GroqClient
from src.ingestion.ingest import DEFAULT_MAX_REMOVED_SHARE, ingest
from src.retrieval.bm25 import BM25Index
from src.retrieval.settings import TOP_K

# Paths are relative to the repo root, where these commands are run from.
MANIFEST_PATH = Path("docs/data-manifest.csv")
DATA_ROOT = Path("data")
# Git-ignored twice over (data/ and *.db).
DEFAULT_DB = "data/chunks.db"
# Long enough to judge a hit, short enough to stay on about two terminal lines.
SNIPPET_CHARS = 160


def _default_client_factory() -> GroqClient:
    return GroqClient()


def _fail(message: str, exit_code: int) -> int:
    # Errors go to stderr so they can never be mistaken for search results.
    print(f"error: {message}", file=sys.stderr)
    return exit_code


def _ingest(args: argparse.Namespace) -> int:
    # Checked before the store is opened, so a run that was always going to fail cannot
    # leave an empty database behind as a side effect.
    if not MANIFEST_PATH.is_file():
        return _fail(f"no manifest at {MANIFEST_PATH}", 1)

    try:
        store = ChunkStore(args.db)
    except sqlite3.Error:
        # Reported exactly as the ask command reports it, and for the same reason: the
        # driver's message quotes the path, and we have no guarantee of what a path holds.
        return _fail(f"{args.db} is not a readable database", 1)

    try:
        before = store.document_ids()
        count = ingest(
            MANIFEST_PATH, DATA_ROOT, store, max_removed_share=args.max_removed_share
        )
        removed = len(before - store.document_ids())
    except sqlite3.Error:
        # SQLite validates lazily, so a damaged file can open and fail on first write.
        return _fail(f"{args.db} is not a readable database", 1)
    except ValueError as error:
        # ingest() raises ValueError for a manifest it refuses: a missing header, a
        # missing column, no rows, a row whose department disagrees with its path, more
        # removals than the limit, or a checksum that does not match the bytes on disk. Each message is ours and names the row at
        # fault, which is the whole diagnostic value of the command, so it is printed.
        return _fail(str(error), 1)
    except OSError:
        # A page the manifest lists but data/ does not hold. ingest() lets the read fail
        # rather than skip the page silently; the exception's message is a filesystem path
        # assembled from manifest content, so ours names the two folders instead.
        return _fail(f"a page listed in {MANIFEST_PATH} is missing from {DATA_ROOT}", 1)
    finally:
        store.close()

    print(f"ingested {count} chunks into {args.db}")
    if removed:
        print(f"removed {removed} documents")
    return 0


def _ask(args: argparse.Namespace) -> int:
    # Check the role before anything is opened or searched (design rule 3: fail closed).
    try:
        departments = allowed_departments(args.role)
    except ValueError as error:
        return _fail(str(error), 2)
    if args.k < 1:
        return _fail(f"--k must be at least 1, got {args.k}", 2)
    # SQLite would create an empty database here and every question would look unanswered.
    if not Path(args.db).is_file():
        return _fail(f"no database at {args.db}; run the ingest command first", 1)

    try:
        store = ChunkStore(args.db)
    except sqlite3.Error:
        # A file that is not a database is a configuration fault, not an unanswerable
        # question, so nothing goes to stdout. SQLite is lazy, so this can also surface
        # on the first query below; both paths are covered. The driver's message is not
        # printed, because it quotes the path and we have no guarantee of what a path
        # holds; ours names the path the user already typed.
        return _fail(f"{args.db} is not a readable database", 1)

    try:
        # Every chunk goes into the index so the statistics cover the whole corpus
        # (design rule 5); search() is what hides other departments.
        # Rebuilt on each run: fine for 190 pages. The API will build it once at startup.
        chunks = store.get_chunks(KNOWN_DEPARTMENTS)
    except sqlite3.Error:
        return _fail(f"{args.db} is not a readable database", 1)
    finally:
        store.close()
    results = BM25Index(chunks).search(args.question, departments, args.k)

    # A console that cannot show a handbook character prints "?" instead of crashing.
    sys.stdout.reconfigure(errors="replace")
    # Interim rule: no keyword hit means "not found". The real threshold on the reranker
    # score (design rule 6) arrives in iteration 7.
    if not results:
        print(NOT_FOUND)
        return 0

    chunks_by_id = {chunk.chunk_id: chunk for chunk in chunks}
    # Only IDs returned by search() are printed, so only permitted chunks can appear.
    # The same list is what generation may use, so nothing outside the role's
    # departments can reach the model either (design rule 1).
    permitted = [chunks_by_id[chunk_id] for chunk_id, _score in results]

    if args.answer:
        return _print_answer(args, permitted)

    for chunk in permitted:
        print(f"{chunk.title or '(untitled)'} — {chunk.chunk_id}")
        # Collapse all whitespace so the snippet is always a single line.
        print("    " + " ".join(chunk.text.split())[:SNIPPET_CHARS])
    return 0


def _print_answer(args: argparse.Namespace, permitted: list) -> int:
    try:
        client = args.client_factory()
    except ValueError as error:
        # A missing key is a configuration fault, not an unanswerable question, so it
        # is reported as one and nothing is printed to stdout. The message is ours
        # (it names the environment variable), so it is safe to print.
        return _fail(str(error), 2)
    except Exception as error:
        # Any other startup failure is also configuration, not an answer. Only the
        # exception type is printed, for the reason given on the provider call below.
        return _fail(f"the model provider could not be started: {type(error).__name__}", 2)

    try:
        answer = answer_question(args.question, permitted, client)
    except Exception as error:
        # "Not found" would claim the documents do not answer the question. An outage
        # is a different fact and is reported separately (exit 1).
        #
        # Only the exception type is printed, never its message: a provider can quote
        # the rejected request back in an error, and that request carries the API key.
        # Design rule 9 requires any logged value to be sanitized.
        return _fail(f"the model provider failed: {type(error).__name__}", 1)

    print(answer.text)
    if answer.found:
        by_id = {chunk.chunk_id: chunk for chunk in permitted}
        for chunk_id in answer.citations:
            chunk = by_id[chunk_id]
            print(f"{chunk.title or '(untitled)'} — {chunk_id}")
    return 0


def _verify_log(args: argparse.Namespace) -> int:
    files = log_files(args.path)
    if not files:
        return _fail(f"no log at {args.path}", 1)
    try:
        count, problem = verify_log(files)
    except OSError:
        return _fail(f"{args.path} cannot be read", 1)
    if problem:
        return _fail(f"{problem} ({count} good records before it)", 1)
    print(f"{count} records in {len(files)} files, no changes found")
    return 0


def _hash_password(_args: argparse.Namespace) -> int:
    # Asked for, never an argument: arguments stay in the shell history.
    password = getpass.getpass("Password: ")
    if not 0 < len(password) <= MAX_PASSWORD_LENGTH:
        return _fail(f"a password must have 1 to {MAX_PASSWORD_LENGTH} characters", 1)
    if getpass.getpass("Again: ") != password:
        return _fail("the two passwords differ", 1)
    print(hash_password(password))
    return 0


def main(argv: list[str] | None = None, client_factory=_default_client_factory) -> int:
    parser = argparse.ArgumentParser(prog="python -m src.cli")
    commands = parser.add_subparsers(dest="command", required=True)

    ingest_parser = commands.add_parser("ingest", help="load the manifest pages")
    ingest_parser.add_argument("--db", default=DEFAULT_DB)
    ingest_parser.add_argument(
        "--max-removed-share",
        type=float,
        default=DEFAULT_MAX_REMOVED_SHARE,
        help="largest share of stored documents this run may remove, from 0 to 1 (default: %(default)s)",
    )
    ingest_parser.set_defaults(handler=_ingest)

    ask_parser = commands.add_parser("ask", help="show the best matching chunks")
    # A dev tool takes the role as typed; the API must take it from a signed token.
    ask_parser.add_argument("--role", required=True)
    ask_parser.add_argument("--db", default=DEFAULT_DB)
    ask_parser.add_argument("--k", type=int, default=TOP_K)
    ask_parser.add_argument(
        "--answer",
        action="store_true",
        help="send the permitted chunks to the model and print an answer with citations",
    )
    ask_parser.add_argument("question")
    ask_parser.set_defaults(handler=_ask)

    verify_parser = commands.add_parser(
        "verify-log", help="check that no line of the audit log was changed or removed"
    )
    verify_parser.add_argument("path", nargs="?", default="logs/queries.jsonl")
    verify_parser.set_defaults(handler=_verify_log)

    hash_parser = commands.add_parser(
        "hash-password", help="ask for a password and print the hash for API_USERS_JSON"
    )
    hash_parser.set_defaults(handler=_hash_password)

    args = parser.parse_args(argv)
    # Carried on the namespace so the handlers keep their single-argument shape.
    args.client_factory = client_factory
    return args.handler(args)


if __name__ == "__main__":
    sys.exit(main())
