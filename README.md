# Enterprise RAG Assistant

A production-style assistant that answers employee questions from company documents with citations and role-based access control.

## Status

Phase 3 is in progress. The CLI supports ingestion, keyword search and generated answers. The FastAPI service uses signed role tokens for login and questions. The web UI is still planned.

## Stack

- **In use:** Python, FastAPI, SQLite, BM25 keyword search, Groq
- **Planned:** search by meaning with a local model ([design](docs/09-embeddings-design.md)), Streamlit, Docker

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
# "demo" chooses the demo roles below. For your own documents, name your access file here.
$env:ACCESS_CONFIG_PATH = "demo"
.\.venv\Scripts\python.exe -m src.cli ingest
.\.venv\Scripts\python.exe -m src.cli ask --role hr "How do I request time off?"
```

Without `ACCESS_CONFIG_PATH` nothing starts, so nobody runs the demo rules by accident. It lasts until you close the window.

Roles in the demo: `new_hire`, `hr`, `finance`, `engineer`.

The `data/` folder is not in Git, so a fresh clone has none and `ingest` fails until you create it. The steps are under [Reproduce](docs/data-sources.md#reproduce).

Run the tests with `.\.venv\Scripts\python.exe -m pytest -q`. CI runs the same tests on Linux and Windows for every pull request.

## Query logs

Authenticated API queries write JSON lines asynchronously to `logs/queries.jsonl`.
The log contains the sanitized role, permitted chunk IDs and scores, citations,
latency, token counts and status. Missing token counts are `null`.

Question and answer text are excluded by default. Set `QUERY_LOG_CONTENT=1`
only when content logging is appropriate. Set `QUERY_LOG_PATH` to change the
location. Restrict access to the log directory.

Logs rotate at UTC midnight on the next write. The writer keeps seven rotated
daily files plus the active file and removes older rotations. Inactive files
are not rotated until another write occurs. A full queue or a detected write
failure makes subsequent requests return service unavailable.

## Documentation

- [Requirements](docs/01-requirements.md)
- [Design](docs/02-design.md)
- [Search by meaning (planned)](docs/09-embeddings-design.md)
- [Data sources](docs/data-sources.md)
- [Known limits](docs/known-limits.md)

## Attribution

Demo documents come from the public [GitLab Handbook](https://handbook.gitlab.com), licensed under the [Creative Commons Attribution-ShareAlike 4.0 International license](https://creativecommons.org/licenses/by-sa/4.0/).
