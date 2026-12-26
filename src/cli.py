"""Command line entry point for development and demos; the API arrives in iteration 3."""

import argparse
import csv
import getpass
import os
import sqlite3
import sys
from pathlib import Path

try:
    # Before the other imports, because nearly all of them need the access rules. Everybody
    # meets this message at the first start, so it is one line and not a traceback.
    import src.core.config  # noqa: F401
except ValueError as error:
    sys.exit(f"error: {error}")

from src.api.admin import new_key
from src.api.passwords import hash_password, problem_with
from src.core.chunk_store import ChunkStore
from src.core.config import KNOWN_DEPARTMENTS, ROLE_DEPARTMENTS, allowed_departments
from src.core.query_log import (
    count_repairs, log_files, log_period, note_of, problem_with_note, verify_log,
)
from src.generation.citations import NOT_FOUND
from src.generation.model_client import model_client
from src.generation.question_service import Found, QuestionService, as_source
from src.generation.shared_client import SharedClient
from src.ingestion.ingest import DEFAULT_MAX_REMOVED_SHARE, ingest
from src.retrieval.embeddings import EmbeddingModel, EmbeddingModelError, embedding_model
from src.retrieval.live_index import build_index, read_store, without_wrong_labels
from src.retrieval.settings import TOP_K

# Paths are relative to the repo root, where these commands are run from.
MANIFEST_PATH = Path("docs/data-manifest.csv")
DATA_ROOT = Path("data")
# Git-ignored twice over (data/ and *.db).
DEFAULT_DB = "data/chunks.db"
# Long enough to judge a hit, short enough to stay on about two terminal lines.
SNIPPET_CHARS = 160
# What SQLite may leave beside a database, and which belongs to that database alone.
SIDE_FILES = ("-journal", "-wal", "-shm")
# Said here and not in allowed_departments, because the service uses that message too.
_ROLES = "one of: " + ", ".join(ROLE_DEPARTMENTS)


def _fail(message: str, exit_code: int) -> int:
    # Errors go to stderr so they can never be mistaken for search results.
    print(f"error: {message}", file=sys.stderr)
    return exit_code


def _database_failure(db: str, error: sqlite3.Error) -> int:
    # Only SQLite's error code is used. Its message can quote names from inside the
    # database, and we have no guarantee of what those hold; ours names the path the
    # user already typed. Errors raised by Python's own wrapper carry no code.
    code = getattr(error, "sqlite_errorcode", None)
    # The lowest byte is the main code; the rest only says which kind of busy it was.
    if code is not None and code & 0xFF in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
        return _fail(f"{db} is in use by another program; try again when it has finished", 1)
    return _fail(f"{db} is not a readable database", 1)


def _create_database_file(db: str) -> bool:
    """Create the file if nothing is there, and say whether this run created it."""
    if db == ":memory:":  # SQLite's name for a database without a file.
        return False
    try:
        # O_EXCL makes checking and creating one step, so a file that another program
        # creates at the same moment is never taken for ours. SQLite treats an empty
        # file as a new database, and 0o644 is the mode it would have used itself.
        os.close(os.open(db, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644))
    except OSError:
        return False
    return True


def _delete_if_empty(db: str, side_files: list[Path]) -> None:
    """Delete the database this run created, unless it holds or may hold a document."""
    try:
        # mode=rw never creates a file, and timeout=0 does not wait for another program.
        uri = Path(db).resolve().as_uri() + "?mode=rw"
        connection = sqlite3.connect(uri, uri=True, timeout=0)
        try:
            # Refused while another program is writing. Without it, pages that program
            # has not committed yet would be invisible here, and then lost.
            connection.execute("BEGIN EXCLUSIVE")
            # Every table counts. There are none yet if the store could not be opened.
            tables = connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
            stored = any(
                connection.execute(f'SELECT 1 FROM "{name}" LIMIT 1').fetchone()
                for (name,) in tables.fetchall()
            )
            # A newer run may still be reading its pages. This one was the first, so number 1.
            newer = connection.execute("PRAGMA user_version").fetchone()[0] > 1
        finally:
            connection.close()
        if stored or newer:
            return
        Path(db).unlink()
        for path in side_files:
            path.unlink(missing_ok=True)
    except (sqlite3.Error, OSError):
        # Not sure, or not allowed: leave it. The user already has the real error.
        return


def _read_model() -> tuple[EmbeddingModel | None, str | None]:
    """Return the embedding model, or None if it is off, and what is wrong, if anything."""
    try:
        return embedding_model(), None
    except EmbeddingModelError as error:
        return None, str(error)  # Ours: it names a setting and never its value.
    except Exception as error:
        return None, f"the embedding model could not be loaded: {type(error).__name__}"


def _ingest(args: argparse.Namespace) -> int:
    # First of all, because the store is opened differently with a model.
    args.model, problem = _read_model()
    if problem:
        # Whoever withdrew a page expects this command to take it away.
        return _fail(
            f"{problem}; nothing was changed, so withdrawn pages are still served until you "
            "correct this and run ingest again",
            1,
        )
    # Checked before the store is opened, so a run that was always going to fail does not
    # touch a database at all.
    if not MANIFEST_PATH.is_file():
        return _fail(f"no manifest at {MANIFEST_PATH}", 1)
    try:
        # Read here as well as in ingest(), because a page can raise the same error there
        # and the message must name the right file.
        MANIFEST_PATH.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return _fail(f"{MANIFEST_PATH} is not UTF-8 text", 1)
    except OSError:
        return _fail(f"{MANIFEST_PATH} cannot be read", 1)
    # Listed before the database exists, so a file that was already there is not ours.
    side_files = [
        path for suffix in SIDE_FILES if not (path := Path(args.db + suffix)).exists()
    ]
    created = _create_database_file(args.db)
    # The default database lies inside the data folder, so without the folder it cannot be
    # created, and SQLite would blame the database. With a database the run goes on: pages
    # that left the manifest must be removed, because withdrawn access never waits.
    if not DATA_ROOT.is_dir() and not Path(args.db).exists():
        return _fail(f"no data folder at {DATA_ROOT}", 1)
    exit_code = 1
    try:
        exit_code = _load(args)
    finally:
        # Also after Ctrl-C: an empty database would make every later question look unanswered.
        if exit_code != 0 and created:
            _delete_if_empty(args.db, side_files)
    return exit_code


def _count(number: int, noun: str) -> str:
    return f"{number:,} {noun}{'' if number == 1 else 's'}"


def _load(args: argparse.Namespace) -> int:
    try:
        # Without a model the store is opened as before, so it gets no columns for vectors.
        store = ChunkStore(args.db, vectors=True) if args.model else ChunkStore(args.db)
    except sqlite3.Error as error:
        return _database_failure(args.db, error)

    try:
        report = ingest(
            MANIFEST_PATH,
            DATA_ROOT,
            store,
            max_removed_share=args.max_removed_share,
            model=args.model,
        )
        total = store.count()
    except sqlite3.Error as error:
        # SQLite validates lazily, so a damaged file can open and fail on first write.
        return _database_failure(args.db, error)
    except csv.Error:
        return _fail(
            f"{MANIFEST_PATH} is not a valid CSV file, or one of its fields is too long", 1
        )
    except UnicodeDecodeError:
        # A kind of ValueError, so it must come first: its message is Python's, not ours.
        # The manifest was checked above, so this is a page.
        return _fail(f"a page listed in {MANIFEST_PATH} is not UTF-8 text", 1)
    except ValueError as error:
        # ingest() raises ValueError for a manifest it refuses: a missing header, a
        # missing column, no rows, a row whose department disagrees with its path, more
        # removals than the limit, or a checksum that does not match the bytes on disk. Each message is ours and names the row at
        # fault, which is the whole diagnostic value of the command, so it is printed.
        return _fail(str(error), 1)
    except OSError:
        if not DATA_ROOT.is_dir():
            return _fail(f"no data folder at {DATA_ROOT}", 1)
        # A page the manifest lists but data/ does not hold. ingest() lets the read fail
        # rather than skip the page silently; the exception's message is a filesystem path
        # assembled from manifest content, so ours names the two folders instead.
        return _fail(f"a page listed in {MANIFEST_PATH} is missing from {DATA_ROOT}", 1)
    except Exception as error:
        if args.model is None:
            raise
        # The model works last, after all pages were loaded and removed. Only the type is
        # shown: the message comes from a library.
        return _fail(
            f"making the vectors failed: {type(error).__name__}. The pages are up to date; "
            "run ingest again to make the missing vectors",
            1,
        )
    finally:
        store.close()

    checked = report.loaded + report.unchanged + report.empty
    # Named only when there are some: nobody can find these documents by searching.
    empty = f", {report.empty:,} without text" if report.empty else ""
    print(
        f"{_count(checked, 'document')} checked: {report.loaded:,} loaded, "
        f"{report.unchanged:,} already up to date{empty}"
    )
    if report.removed:
        print(f"removed {_count(report.removed, 'document')}")
    if args.model is not None:
        print(f"vectors made for {_count(report.embedded, 'document')}")
    # The total, so a run with nothing to do does not look like an empty database.
    print(f"{args.db} holds {_count(total, 'chunk')}")
    return 0


def _ask(args: argparse.Namespace) -> int:
    # Check the role before anything is opened or searched (design rule 3: fail closed).
    try:
        allowed_departments(args.role)
    except ValueError as error:
        return _fail(f"{error}; use {_ROLES}", 2)
    if args.k < 1:
        return _fail(f"--k must be at least 1, got {args.k}", 2)
    model, problem = _read_model()
    if problem:
        return _fail(problem, 2)
    # SQLite would create an empty database here and every question would look unanswered.
    if not Path(args.db).is_file():
        return _fail(f"no database at {args.db}; run the ingest command first", 1)

    try:
        store = ChunkStore(args.db)
    except sqlite3.Error as error:
        # A file that is not a database is a configuration fault, not an unanswerable
        # question, so nothing goes to stdout. SQLite is lazy, so this can also surface
        # on the first query below; both paths are covered.
        return _database_failure(args.db, error)

    try:
        # Every chunk goes into the index so the statistics cover the whole corpus
        # (design rule 5); the search is what hides other departments.
        # Rebuilt on each run: fine for 190 pages. The API will build it once at startup.
        chunks, vectors = read_store(store, model)
    except sqlite3.Error as error:
        return _database_failure(args.db, error)
    except ValueError:
        if model is None:
            raise
        # The store's message names the page, which this role may not be allowed to know.
        return _fail(
            f"a stored vector is damaged: delete {args.db} and run the ingest command", 1
        )
    finally:
        store.close()
    # A killed first run leaves such a database. Asked of all departments together, so it says
    # nothing about what this role may read.
    if not chunks:
        return _fail(f"{args.db} holds no documents; run the ingest command first", 1)
    # The same rule as in the service, so a page it hides is not shown here either.
    chunks, hidden = without_wrong_labels(chunks)
    if hidden:
        # On stderr and without names: whoever asks may not be allowed to know them.
        print(
            f"warning: {_count(hidden, 'document')} left out, because the path rules changed; "
            "run the ingest command again",
            file=sys.stderr,
        )
    index, without = build_index(chunks, vectors, model)
    if without:
        # The service would not start either. Half a search could look like a missing page.
        return _fail(
            f"{_count(without, 'document')} without current vectors: run the ingest command "
            "with EMBEDDINGS_ENABLED=1",
            1,
        )
    corpus = index, {chunk.chunk_id: chunk for chunk in chunks}
    client = SharedClient(args.client_factory)
    questions = QuestionService(lambda: corpus, client.get)
    try:
        found = questions.search(args.question, args.role, k=args.k)
    except Exception as error:
        if model is None:
            raise
        return _fail(f"the search failed: {type(error).__name__}", 1)

    # A console that cannot show a handbook character prints "?" instead of crashing.
    sys.stdout.reconfigure(errors="replace")
    # Interim rule: no keyword hit means "not found". The real threshold on the reranker
    # score (design rule 6) arrives in iteration 7.
    if not found.matches:
        print(NOT_FOUND)
        return 0

    if args.answer:
        return _print_answer(questions, client, found)

    for chunk in found.chunks:
        print(_source_line(as_source(chunk)))
        # Collapse all whitespace so the snippet is always a single line.
        print("    " + " ".join(chunk.text.split())[:SNIPPET_CHARS])
    return 0


def _source_line(chunk) -> str:
    """One line that tells a reader where a chunk comes from."""
    # Markdown has sections and a PDF has page numbers, so at most one of them is shown.
    section = "" if chunk.section in (None, chunk.title) else f", section {chunk.section}"
    page = "" if chunk.page is None else f", page {chunk.page}"
    return f"{chunk.title or '(untitled)'}{section}{page} — {chunk.chunk_id}"


def _print_answer(questions: QuestionService, model: SharedClient, found: Found) -> int:
    try:
        # Made here first, so a missing key is told apart from a provider that fails below.
        model.get()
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
        reply = questions.answer(found)
    except Exception as error:
        # "Not found" would claim the documents do not answer the question. An outage
        # is a different fact and is reported separately (exit 1).
        #
        # Only the exception type is printed, never its message: a provider can quote
        # the rejected request back in an error, and that request carries the API key.
        # Design rule 9 requires any logged value to be sanitized.
        return _fail(f"the model provider failed: {type(error).__name__}", 1)

    if reply.answer.left_out:
        # On the error stream, so a program that reads the answer does not take it for one.
        print(
            f"left out, too large for the model: {', '.join(reply.answer.left_out)}",
            file=sys.stderr,
        )
    print(reply.answer.text)
    for chunk in reply.sources:
        print(_source_line(chunk))
    return 0


def _verify_log(args: argparse.Namespace) -> int:
    files = log_files(args.path)
    if not files:
        return _fail(f"no log at {args.path}", 1)
    try:
        count, problem = verify_log(files)
        first, last = log_period(files) if count and not problem else ("", "")
        repairs = 0 if problem else count_repairs(files)
        note = note_of(files) if count and not problem else ""
        noted = problem_with_note(files, args.note) if args.note and note else None
    except ValueError:
        return _fail("--note must be a note that verify-log printed", 2)
    except OSError:
        return _fail(f"{args.path} cannot be read", 1)
    if problem:
        return _fail(f"{problem} ({count} good records before it)", 1)
    if not Path(args.path).is_file():
        # The daily change makes a new file at once, so the current one never just disappears.
        return _fail(f"{Path(args.path).name} is missing, only older files are there", 1)
    if not count:
        return _fail("the log holds no records, so there is nothing to check", 1)
    if noted:
        return _fail(noted, 1)
    print(f"{count} records in {len(files)} files: the chain between them is unbroken")
    print(f"first record {first}, last record {last}")
    if repairs:
        print(
            f"repaired {repairs} {'time' if repairs == 1 else 'times'}: an unfinished last line "
            "was removed at a start. A crash leaves one, but so does cutting off the end by hand."
        )
    # Said every time, because this is the message an administrator or auditor relies on.
    print(
        "This cannot show a change to the last record, or records removed at the beginning "
        "or at the end. Compare the times above with what you expect."
    )
    if args.note:
        print("Your note is in the log: that record and all that are left before it are unchanged.")
    print(f"Keep this note on another computer, and give it with --note next time:\n{note}")
    return 0


def _hash_password(_args: argparse.Namespace) -> int:
    # Asked for, never an argument: arguments stay in the shell history.
    password = getpass.getpass("Password: ")
    problem = problem_with(password)
    if problem:
        return _fail(problem, 1)
    if getpass.getpass("Again: ") != password:
        return _fail("the two passwords differ", 1)
    print(hash_password(password))
    return 0


def _admin_key(_args: argparse.Namespace) -> int:
    key, stored = new_key()
    print(f"key, for the administrator only: {key}")
    print(f"for API_ADMIN_KEYS_JSON:         {stored}")
    return 0


def main(argv: list[str] | None = None, client_factory=model_client) -> int:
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
    ask_parser.add_argument("--role", required=True, help=_ROLES)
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
    verify_parser.add_argument(
        "--note", help="a note that an earlier verify-log printed, to see that nobody rebuilt the log"
    )
    verify_parser.set_defaults(handler=_verify_log)

    hash_parser = commands.add_parser(
        "hash-password", help="ask for a password and print the hash for API_USERS_JSON"
    )
    hash_parser.set_defaults(handler=_hash_password)

    key_parser = commands.add_parser(
        "admin-key", help="make a key for an administrator who may end people's sign-ins"
    )
    key_parser.set_defaults(handler=_admin_key)

    args = parser.parse_args(argv)
    # Carried on the namespace so the handlers keep their single-argument shape.
    args.client_factory = client_factory
    return args.handler(args)


if __name__ == "__main__":
    sys.exit(main())
