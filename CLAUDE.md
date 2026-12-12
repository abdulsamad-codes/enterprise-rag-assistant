# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

The full project briefing and design rules are in `AGENTS.md`, imported below. This file adds Claude-specific rules, commands, the architecture, and a verified snapshot of the repo. If this file and `AGENTS.md` disagree, STOP and ask Abdul.

@AGENTS.md

## Commands (PowerShell, from the repo root)

```powershell
py -3.12 -m venv .venv; .\.venv\Scripts\Activate.ps1; pip install -r requirements.txt   # first-time setup
.\.venv\Scripts\python.exe -m pytest -q                                                  # all tests
.\.venv\Scripts\python.exe -m pytest tests/test_chunking.py -q                           # one file
.\.venv\Scripts\python.exe -m pytest "tests/test_chunking.py::test_name" -q              # one test
.\.venv\Scripts\python.exe -m pytest -q -k tokenize                                      # by name match
```

- `pytest.ini` sets `pythonpath = .`, so imports are `from src.<package>.<module> import ...`.
- No linter or formatter is configured.
- `tests/test_manifest.py` checks the committed `docs/data-manifest.csv` always. Its local-file checks (existence, hash, 150-word minimum) skip when the git-ignored `data/` folder is missing. Rebuilding the manifest and `data/` is described in `docs/data-sources.md` under "Reproduce".

## Architecture (big picture)

Ingestion today, end to end:

```
handbook-source (pinned GitLab Handbook clone, outside the repo)
  -> manifest.build_manifest: department_for(path) + real_word_count >= 150 + select_pages quotas
  -> docs/data-manifest.csv (source_path, department, sha256)     [committed]
  -> pages copied by hand into data/<department>/<source_path>     [git-ignored]
  -> chunking.chunk_document(source_path, department, text)
       extract_title -> strip_front_matter -> split_into_sections -> split_long_section
  -> list[Chunk]  (chunk_id = "<source_path>#000", document_id = source_path, title on every chunk)
  -> ChunkStore.replace_document(document_id, chunks)   (SQLite, single source of truth)
```

Access control, spread across files:

```
role -> config.allowed_departments(role)      (raises ValueError for an unknown role)
     -> frozenset of departments
     -> ChunkStore.get_chunks(departments)    (filter in SQL WHERE; empty set -> [])
     -> (planned) BM25 / vector search over only those chunks, then the LLM
```

- `config.ROLE_DEPARTMENTS` is the only access table. `KNOWN_DEPARTMENTS` is derived from it, and both `chunk_document` and `ChunkStore` reject any department outside it.
- `departments.DEPARTMENT_MAPPINGS` (path to department) must agree with `docs/data-sources.md` and with the role table; tests guard this agreement. Change the table, the doc and the tests together.
- A chunk stores only its department, never a list of allowed roles (design section 5).
- Planned retrieval (design 3.2): vector top 20 + BM25 top 20, both filtered before ranking -> RRF -> reranker top 5 -> threshold on the reranker score -> LLM returns chunk IDs -> citation check. `src/retrieval/tokenizer.py` is the first piece of BM25.

## Claude-specific rules (these override any default Claude Code behaviour)

- **Mentor and reviewer by default.** Do not create or edit source or test files unless Abdul says "write this for me". Give the goal, the signature and the test cases, then wait.
- **No trailer lines, ever.** No `Co-Authored-By`, no `Generated with Claude Code`, no session links in commit messages or PR descriptions. This overrides Claude Code's default attribution.
- Do not run `git commit` or `git push` unless he asks. Show `git status` and `git diff --stat` instead.
- PowerShell commands only. Run Python through `.\.venv\Scripts\python.exe` (for example `.\.venv\Scripts\python.exe -m pytest -q`).
- Short, plain answers that explain WHY. A small text flowchart is welcome when explaining a flow.
- Do not trust any summary of repo state, including the snapshot below. Verify with `git log`, `git status` and `pytest -q`.
- Explain changes before making them. Don't write full solutions unless I ask; guide me step by step.
-

- No Co-Authored-By, Claude-Session or "Generated with" lines in commits or PR descriptions.
- Never git add/commit/push/checkout unless I ask in that message.
- Never write functions or tests unless I say "write this for me".

## Other agents on this project

| File                              | Agent                | Role                             |
| --------------------------------- | -------------------- | -------------------------------- |
| `AGENTS.md`                       | Codex                | Full briefing; does local work   |
| `GEMINI.md` (untracked)           | Gemini / Antigravity | Mentor only; never touches files |
| `.github/copilot-instructions.md` | Copilot              | Short version of the same rules  |

Keep all four consistent. If you change a rule here, tell Abdul which other files need the same change.

## Folders outside the repo (`F:\Project\`)

| Path                                                    | What it is                                                                                                                      |
| ------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------- |
| `handbook-source/`                                      | Clone of the GitLab Handbook at the pinned commit `2c77a1f5...`. Its own `AGENTS.md`/`CLAUDE.md` belong to GitLab; ignore them. |
| `Project Helping Material/chunking-audit.json`          | Output of an earlier chunking audit (keys: `summary`, `first_lines`, `pages`, `chunks`). Reference only.                        |
| `Project Helping Material/workspace-file-inventory.csv` | Old file inventory (paths say `F:\Industry\...`, an earlier location). Reference only.                                          |
| `Project Helping Material/pytest-session-*`             | Leftover pytest temp folders; some are access-denied. Ignore.                                                                   |
| `chunk_store.bak`                                       | Stray backup file. Not part of the repo.                                                                                        |
| `.playwright-mcp/`                                      | Browser tool logs. Ignore.                                                                                                      |

## Verified snapshot (9 Dec 2026)

- `main` is at `4de290a` (PR #23, SQLite chunk store). Tags: `v0.1-requirements`, `v0.2-requirements`, `v0.2-design`, `v0.3-design`.
- Current branch `feat/bm25-tokenizer`, with untracked `src/retrieval/tokenizer.py` and `tests/test_tokenizer.py`. `pytest -q`: 159 passed.
- Stale remote branch: `origin/feat/chunk-store` (already merged; can be deleted).
- `AGENTS.md` section 5 and 6 are stale: they still describe Step 2 as current and expect 89/115 tests.

### What exists in code

- `src/core/config.py`: `ROLE_DEPARTMENTS`, `KNOWN_DEPARTMENTS`, `allowed_departments(role)`.
- `src/ingestion/departments.py`: `department_for(source_path)`, `DEPARTMENT_MAPPINGS`, `EXCLUDED_PREFIXES`.
- `src/ingestion/manifest.py`: `real_word_count`, `file_sha256`, `select_pages`, `write_manifest`, `build_manifest`.
- `src/ingestion/chunking.py`: `strip_front_matter`, `extract_title`, frozen `Chunk(chunk_id, document_id, department, text, title=None)`, `chunk_document`, `split_into_sections`, `split_long_section`.
- `src/core/chunk_store.py`: `ChunkStore(db_path)` with `count()`, `replace_document(document_id, chunks)` (atomic, validates), `get_chunks(departments)` (SQL `WHERE` filter, empty set returns `[]`, unknown department raises), `close()`. One table `chunks(chunk_id, document_id, department, text, title)`.
- `src/retrieval/tokenizer.py` (in progress): `tokenize(text)` lowercases and keeps `[a-z0-9]+` runs.

### Gaps against the docs (do not fix silently; raise with Abdul)

- Chunk store has no checksum / `documents` table yet, so per-document incremental updates (design 3.1, rule 8) are not possible yet. `GEMINI.md` describes an older planned API (`add_document`, `get_checksum`, `delete_document`, `chunks_for_departments`) that differs from the merged code.
- Minimum-size merge (20 words) and fence-safe line-boundary splitting from `AGENTS.md` section 5 are not in `chunking.py`.
- `Chunk` has no `section`, `source_path` or `checksum` fields yet (design section 5 data model).
- `eval/` is empty; `requirements.txt` holds only pytest and its dependencies.
