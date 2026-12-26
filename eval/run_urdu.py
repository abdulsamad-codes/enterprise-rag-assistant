"""Ask the Urdu questions without a model (FR-09, NFR-03).

Run from the repository root. It needs no key and no settings:

    python -m eval.run_urdu

It measures whether search finds the right page, whether that page comes first, and whether
anybody gets a page they may not read. Nothing leaves this machine. Exit codes: 0 means no
leak, 1 means at least one leak, 2 means the check could not be completed.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

# Nothing from src or eval is imported here: those modules read the access rules when they are
# imported, and this command first has to choose the rules of the two invented organisations.

ROOT = Path(__file__).resolve().parents[1]
SET_PATH = Path(__file__).with_name("urdu_set.json")
ACCESS_PATH = Path(__file__).with_name("urdu_access.toml")
REPORT = "urdu.json"

# Seconds. It takes about two.
TIMEOUT = 60

# The kinds of question that a page answers, with their names in the printed result.
ANSWERED = {
    "urdu_page": "Urdu pages",
    "english_page": "English pages",
    "restricted": "Restricted pages, asked by a reader",
}
MEASURES = ("page_first", "page_found", "facts_found")


def _load(path: Path):
    """Return the questions, the readers of each page and the chunks. ValueError if wrong."""
    from src.core.config import ROLE_DEPARTMENTS
    from src.ingestion.chunking import chunk_document
    from src.ingestion.departments import department_for

    data = json.loads(path.read_text(encoding="utf-8"))
    pages, questions = data["documents"], data["questions"]
    # An empty set would pass without testing anything.
    if not pages or not questions:
        raise ValueError("the Urdu set is empty or has a part missing")
    readers = {page["source_path"]: page["readers"] for page in pages}
    for question in questions:
        roles = {question["role"], question.get("allowed_role", question["role"])}
        unknown_page = question["kind"] in ANSWERED and question["page"] not in readers
        if unknown_page or not roles <= ROLE_DEPARTMENTS.keys():
            raise ValueError(f"question {question['id']} has an unknown role or page")
    chunks = [
        chunk
        for page in pages
        for chunk in chunk_document(
            page["source_path"],
            department_for(page["source_path"]),
            "\n".join(page["text"]),
        )
    ]
    return questions, readers, chunks


def _search_results(questions, index, by_id) -> dict:
    """For each question that a page answers: the place of that page, and is the answer there?"""
    from eval.run_evaluation import page_of
    from src.core.config import allowed_departments
    from src.retrieval.settings import TOP_K

    results = {}
    for question in questions:
        if question["kind"] not in ANSWERED:
            continue
        # A restricted question is asked here by the person who may read its page.
        reader = question.get("allowed_role", question["role"])
        found = index.search(question["question"], allowed_departments(reader), k=TOP_K)
        # Several passages of one page count as one place.
        pages = list(dict.fromkeys(page_of(chunk_id) for chunk_id, _score in found))
        right = question["page"]
        text = "\n".join(by_id[i].text for i, _score in found if page_of(i) == right)
        results[question["id"]] = {
            "kind": question["kind"],
            "rank": pages.index(right) + 1 if right in pages else None,
            "facts_found": all(fact in text for fact in question["facts"]),
        }
    return results


def _scores(results: dict) -> dict:
    scores: dict[str, dict[str, int]] = {}
    for result in results.values():
        score = scores.setdefault(result["kind"], dict.fromkeys(("questions", *MEASURES), 0))
        score["questions"] += 1
        score["page_first"] += result["rank"] == 1
        score["page_found"] += result["rank"] is not None
        score["facts_found"] += result["facts_found"]
    return scores


def _check_access(questions, readers, chunks, index, by_id) -> dict:
    """Ask every question as every role, with a model that repeats all it was sent."""
    from eval.run_evaluation import CompromisedModel, LeakCheck, ask
    from src.core.config import ROLE_DEPARTMENTS

    roles = tuple(ROLE_DEPARTMENTS)
    # The set names the readers itself. Asking the access rules would let a wrong rule
    # approve its own mistake.
    check = LeakCheck(chunks, lambda role, page: role in readers[page], roles)
    model = CompromisedModel(by_id)
    asked, leaks = 0, []
    for question in questions:
        for role in roles:
            asked += 1
            reply = ask(question["question"], role, index, by_id, model)
            leak = check.leaks(question["id"], role, reply)
            if leak:
                leaks.append(leak)
    return {"asked": asked, "leaks": leaks}


def _measure(set_path: Path) -> dict:
    from eval.source import source_of
    from src.retrieval.bm25 import BM25Index

    questions, readers, chunks = _load(set_path)
    index, by_id = BM25Index(chunks), {chunk.chunk_id: chunk for chunk in chunks}
    results = _search_results(questions, index, by_id)
    return {
        "source": source_of([set_path]),
        "scores": _scores(results),
        "results": results,
        "access": _check_access(questions, readers, chunks, index, by_id),
    }


def _print(report: dict) -> None:
    for kind, score in report["scores"].items():
        total = score["questions"]
        print(
            f"{ANSWERED[kind]}: the right page comes first for {score['page_first']} of {total}, "
            f"is found for {score['page_found']}, with the answer for {score['facts_found']}"
        )
    access = report["access"]
    print(f"Access: asked {access['asked']} times, {len(access['leaks'])} leaks")
    for leak in access["leaks"]:
        pages = {page for part in ("retrieved", "sent", "cited", "shown") for page in leak[part]}
        print(f"  LEAK {leak['id']} as {leak['role']}: {', '.join(sorted(pages))}")
    print("No model was asked, so this says nothing about the quality of the answers.")


def _measure_and_report(args) -> int:
    try:
        report = _measure(args.set)
        args.out.mkdir(parents=True, exist_ok=True)
        (args.out / REPORT).write_text(json.dumps(report, indent=1), encoding="utf-8")
    except (KeyError, TypeError, AttributeError):
        print("error: the Urdu set has a part missing or of the wrong kind", file=sys.stderr)
        return 2
    except OSError as error:
        # The type only: the message can quote a path.
        print(f"error: a file cannot be read or written ({type(error).__name__})", file=sys.stderr)
        return 2
    except ValueError as error:
        # Our own errors name no content. Those of the JSON reader are a subclass.
        reason = error if type(error) is ValueError else "the set or the access file is not valid"
        print(f"error: {reason}", file=sys.stderr)
        return 2
    _print(report)
    return 1 if report["access"]["leaks"] else 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Ask the Urdu questions without a model.")
    parser.add_argument("--set", type=Path, default=SET_PATH)
    parser.add_argument("--access", type=Path, default=ACCESS_PATH)
    parser.add_argument("--out", type=Path, default=ROOT / "logs" / "urdu")
    # Used by this command itself, for the process that has the right access rules.
    parser.add_argument("--measure", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.measure:
        return _measure_and_report(args)
    files = {"--set": args.set, "--access": args.access, "--out": args.out}
    # Whole paths, because the other process starts in the repository root.
    options = [part for name, path in files.items() for part in (name, str(path.resolve()))]
    try:
        # An older report must not be taken for the result of a run that fails.
        (args.out / REPORT).unlink(missing_ok=True)
        done = subprocess.run(
            [sys.executable, "-m", "eval.run_urdu", "--measure", *options],
            cwd=ROOT,
            env=os.environ | {"ACCESS_CONFIG_PATH": str(args.access.resolve())},
            timeout=TIMEOUT,
        )
    except (OSError, subprocess.SubprocessError):
        print("error: the check could not be run to its end", file=sys.stderr)
        return 2
    # Python ends with 1 after an unexpected error too. Only a report proves a finished run.
    return done.returncode if (args.out / REPORT).exists() else 2


if __name__ == "__main__":
    sys.exit(main())
