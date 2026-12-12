# Enterprise RAG Assistant

A production-style assistant that answers employee questions from company documents with citations and role-based access control.

## Status

Phase 3 (implementation) is in progress. Iteration 1 is done: a command-line tool that loads the demo pages and returns the best keyword (BM25) matches that a role is allowed to see. There is no LLM answer, API, login or web UI yet. The role is typed on the command line, so this is not real access control yet.

## Planned stack

Python, FastAPI, ChromaDB, BM25, reranker, Groq, Streamlit, Docker

## Setup and tests

Use Python 3.12 and PowerShell from the project root:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
pytest
```

## How to run

From the project root, after the setup above:

```powershell
.\.venv\Scripts\python.exe -m src.cli ingest
.\.venv\Scripts\python.exe -m src.cli ask --role hr "How do I request time off?"
```

Roles: `new_hire`, `hr`, `finance`, `engineer`.

The `data/` folder is not in Git, so a fresh clone has none and `ingest` fails until you create it. The steps are under [Reproduce](docs/data-sources.md#reproduce).

Run the tests with `.\.venv\Scripts\python.exe -m pytest -q`. CI runs the same tests on Linux and Windows for every pull request.

## Documentation

- [Requirements](docs/01-requirements.md)
- [Design](docs/02-design.md)
- [Data sources](docs/data-sources.md)
- [Known limits](docs/known-limits.md)

## Attribution

Demo documents come from the public [GitLab Handbook](https://handbook.gitlab.com), licensed under the [Creative Commons Attribution-ShareAlike 4.0 International license](https://creativecommons.org/licenses/by-sa/4.0/).
