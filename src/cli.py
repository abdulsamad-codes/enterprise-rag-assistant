"""Command line entry point for development and demos; the API arrives in iteration 3."""

import argparse
import sys
from pathlib import Path

from src.core.chunk_store import ChunkStore
from src.core.config import KNOWN_DEPARTMENTS, allowed_departments
from src.ingestion.ingest import ingest
from src.retrieval.bm25 import BM25Index

# Paths are relative to the repo root, where these commands are run from.
MANIFEST_PATH = Path("docs/data-manifest.csv")
DATA_ROOT = Path("data")
# Git-ignored twice over (data/ and *.db).
DEFAULT_DB = "data/chunks.db"
# Long enough to judge a hit, short enough to stay on about two terminal lines.
SNIPPET_CHARS = 160


def _fail(message: str, exit_code: int) -> int:
    # Errors go to stderr so they can never be mistaken for search results.
    print(f"error: {message}", file=sys.stderr)
    return exit_code


def _ingest(args: argparse.Namespace) -> int:
    store = ChunkStore(args.db)
    try:
        count = ingest(MANIFEST_PATH, DATA_ROOT, store)
    finally:
        store.close()
    print(f"ingested {count} chunks into {args.db}")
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

    store = ChunkStore(args.db)
    try:
        # Every chunk goes into the index so the statistics cover the whole corpus
        # (design rule 5); search() is what hides other departments.
        # Rebuilt on each run: fine for 190 pages. The API will build it once at startup.
        chunks = store.get_chunks(KNOWN_DEPARTMENTS)
    finally:
        store.close()
    results = BM25Index(chunks).search(args.question, departments, args.k)

    # A console that cannot show a handbook character prints "?" instead of crashing.
    sys.stdout.reconfigure(errors="replace")
    # Interim rule: no keyword hit means "not found". The real threshold on the reranker
    # score (design rule 6) arrives in iteration 7.
    if not results:
        print("not found")
        return 0

    chunks_by_id = {chunk.chunk_id: chunk for chunk in chunks}
    # Only IDs returned by search() are printed, so only permitted chunks can appear.
    for chunk_id, _score in results:
        chunk = chunks_by_id[chunk_id]
        print(f"{chunk.title or '(untitled)'} — {chunk_id}")
        # Collapse all whitespace so the snippet is always a single line.
        print("    " + " ".join(chunk.text.split())[:SNIPPET_CHARS])
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m src.cli")
    commands = parser.add_subparsers(dest="command", required=True)

    ingest_parser = commands.add_parser("ingest", help="load the manifest pages")
    ingest_parser.add_argument("--db", default=DEFAULT_DB)
    ingest_parser.set_defaults(handler=_ingest)

    ask_parser = commands.add_parser("ask", help="show the best matching chunks")
    # A dev tool takes the role as typed; the API must take it from a signed token.
    ask_parser.add_argument("--role", required=True)
    ask_parser.add_argument("--db", default=DEFAULT_DB)
    ask_parser.add_argument("--k", type=int, default=3)
    ask_parser.add_argument("question")
    ask_parser.set_defaults(handler=_ask)

    args = parser.parse_args(argv)
    return args.handler(args)


if __name__ == "__main__":
    sys.exit(main())
