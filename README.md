# Thalven

A production-style assistant that answers employee questions from company documents with citations and role-based access control.

## Status

Phase 3 is in progress. The command line supports ingestion, keyword search and generated answers. The service has sign-in, questions with sources, usage limits and an audit log. On the chat page, people sign in, ask questions and read the sources.

## Stack

- **In use:** Python, FastAPI, SQLite, BM25 keyword search, Groq
- **Optional, off by default:** search by meaning with a local model ([design](docs/09-embeddings-design.md))
- **In progress:** the chat page in Urdu
- **Planned:** Docker

## Setup and tests

Use Python 3.12 and PowerShell from the project root:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
pytest
```

## Load the documents and search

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

Run the tests with `.\.venv\Scripts\python.exe -m pytest -q`. CI runs the same tests on Linux and Windows for every pull request. If the chat page is built and Chrome is installed, they also try the page in Chrome.

## Run the service

Load the documents first, as above. These PowerShell commands start the service on this computer with one local account. The settings last until you close the window.

```powershell
$python = ".\.venv\Scripts\python.exe"
$env:ACCESS_CONFIG_PATH = "demo"  # Or the path of your access file, the same as for ingest.
$env:GROQ_API_KEY = Read-Host "Groq API key"
$env:API_TOKEN_SECRET = & $python -c "import secrets; print(secrets.token_urlsafe(48))"

# One local account. The second line asks for its password twice: at least 15 characters, best
# several unrelated words. If it shows an error, run that line again.
$env:API_LOCAL_ACCOUNTS = "1"
$hash = & $python -m src.cli hash-password
$env:API_USERS_JSON = @{ alice = @{ password_hash = "$hash"; role = "hr" } } | ConvertTo-Json -Compress

& $python -m uvicorn src.api.app:app --workers 1
```

It is ready when it shows `Uvicorn running on http://127.0.0.1:8000`. If a setting is wrong, it stops and names the setting. Press Ctrl+C to stop it.

Ask a question from a second window:

```powershell
$service = "http://127.0.0.1:8000"
$login = @{ username = "alice"; password = Read-Host "Password" } | ConvertTo-Json
$token = (Invoke-RestMethod "$service/auth/login" -Method Post -ContentType "application/json" -Body $login).token

$question = @{ question = "How do I request time off?" } | ConvertTo-Json
# Sent as UTF-8, so that Urdu and other languages arrive unchanged.
$body = [Text.Encoding]::UTF8.GetBytes($question)
Invoke-RestMethod "$service/ask" -Method Post -ContentType "application/json" -Headers @{ Authorization = "Bearer $token" } -Body $body
```

The question and the passages found for it are sent to the model provider: Groq, unless you choose [another one](docs/settings.md#the-model).

- **All settings:** [Settings](docs/settings.md)
- **Always one worker:** the service keeps sign-ins and limits in memory, and a second process cannot share them. To update it, stop the old one first.
- **Is it running?** `/health/live` says that the process runs, `/health/ready` that it can answer questions.
- **Your own documents:** set the access rules first, as described in [Data sources](docs/data-sources.md#using-a-customers-documents).
- **Before real people use it:** read [Before you load real data](docs/06-threat-model.md#before-you-load-real-data). Among other things, the service needs a proxy in front that encrypts connections.

## Open the chat page

Building the page needs [Node.js](https://nodejs.org) 24.15 or newer; running it does not. Build it once, and again after each update:

```powershell
cd ui
npm ci --ignore-scripts
npm run build
cd ..
```

In the window with the settings from above, name the folder and start the service again:

```powershell
$env:PAGE_DIR = "ui/dist"
```

Then open `http://localhost:8000`. On any other computer the page needs `https`, because the browser keeps the protected sign-in only there.

## Search by meaning (optional)

This finds pages that use other words than the question. It is off unless you switch it on:

1. Install its packages: `pip install --no-deps --require-hashes -r requirements-embeddings.txt`.
2. Download the two model files and check their SHA-256. [Section 6 of the design](docs/09-embeddings-design.md#6-the-model-file) names both. Keep `model_quint8_avx2.onnx` in a folder called `onnx`, beside `tokenizer.json`.
3. Set both settings, for `ingest` and for the service, then run `ingest`. The first run can take many minutes.

```powershell
$env:EMBEDDINGS_ENABLED = "1"
$env:EMBEDDINGS_MODEL_DIR = "C:\models\granite97m"
.\.venv\Scripts\python.exe -m src.cli ingest
```

**Privacy:** the model runs on your own computer. But with this on, a question that shares no word with any page is also sent to the model provider, together with the closest pages the person may read.

## The log

The service writes every question, sign-in and sign-out to `logs/queries.jsonl`, one JSON
object per line. A question is stored with the user, their role, the access rules in use, the
request ID, the IDs and scores of the passages found, the citations, the time it took, the
token counts and the result. Missing token counts are `null`. Requests with a wrong or ended token
are recorded too. In a flood of these or of failed company sign-ins, most are only counted.

`python -m src.cli verify-log` checks whether lines were changed or removed. It also prints a note.
Keep it on another computer and check it next time with `--note "<the note>"`: it shows whether
somebody rebuilt the log since then. Changes after the last saved note stay invisible.

Question and answer text are excluded by default. Set `QUERY_LOG_CONTENT=1`
only when content logging is appropriate. Set `QUERY_LOG_PATH` to change the
location. On Linux only the account that runs the service can read the files. On Windows,
restrict the folder yourself.

Logs rotate at UTC midnight on the next write. The writer keeps seven rotated
daily files plus the active file and removes older rotations. Inactive files
are not rotated until another write occurs. A full queue or a detected write
failure makes subsequent requests return service unavailable, and `/health/ready` fails.

## Documentation

- [Settings](docs/settings.md)
- [Requirements](docs/01-requirements.md)
- [Design](docs/02-design.md)
- [Search by meaning (off by default)](docs/09-embeddings-design.md)
- [Data sources](docs/data-sources.md)
- [Threat model](docs/06-threat-model.md)
- [PDF support](docs/07-pdf-design.md)
- [Dependencies](docs/05-dependencies.md)
- [Known limits](docs/known-limits.md)

## Licence

Copyright (c) 2026 Abdul Samad. All rights reserved. See [LICENSE](LICENSE).

## Attribution

Demo documents come from the public [GitLab Handbook](https://handbook.gitlab.com), by GitLab Inc. and its contributors, licensed under the [Creative Commons Attribution-ShareAlike 4.0 International license](https://creativecommons.org/licenses/by-sa/4.0/). This program splits the pages into passages, so what it stores and shows is a changed version. The pages are not part of this repository and stay under their own licence.
