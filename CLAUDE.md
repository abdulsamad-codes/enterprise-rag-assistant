# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

What is left to build, numbered and in order, is in `docs/03-roadmap.md`. Read it first.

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

ChunkStore.get_chunks(KNOWN_DEPARTMENTS) -> BM25Index over ALL chunks
     -> BM25Index.search(question, departments, k)   (score all, mask departments, THEN top-k)
     -> CLI prints title, chunk_id and a snippet    (no LLM yet)
```

- `config.ROLE_DEPARTMENTS` is the only access table. `KNOWN_DEPARTMENTS` is derived from it, and both `chunk_document` and `ChunkStore` reject any department outside it.
- `departments.DEPARTMENT_MAPPINGS` (path to department) must agree with `docs/data-sources.md` and with the role table; tests guard this agreement. Change the table, the doc and the tests together.
- A chunk stores only its department, never a list of allowed roles (design section 5).
- Planned retrieval (design 3.2): vector top 20 + BM25 top 20, both filtered before ranking -> RRF -> reranker top 5 -> threshold on the reranker score -> LLM returns chunk IDs -> citation check. Built so far: the BM25 part (`src/retrieval/tokenizer.py`, `src/retrieval/bm25.py`).

## Claude-specific rules (these override any default Claude Code behaviour)

- **Claude Code writes the code from my instructions; I direct and review.** Explain changes before making them. Test first, and stop after each step with the diff stat, the pytest line and a mutation check (docs changes need no mutation check).
- **Commits:** ask me before every commit; never push without my say-so. Show `git status` and `git diff --stat` when asking.
- **Staging:** stage files by name; never `git add .`.
- **No trailer lines, ever.** No `Co-Authored-By`, no `Generated with Claude Code`, no session links in commit messages or PR descriptions. This overrides Claude Code's default attribution.
- PowerShell commands only. Run Python through `.\.venv\Scripts\python.exe` (for example `.\.venv\Scripts\python.exe -m pytest -q`).
- Short, plain answers that explain WHY. A small text flowchart is welcome when explaining a flow.
- Do not trust any summary of repo state, including the snapshot below. Verify with `git log`, `git status` and `pytest -q`.

## Folders outside the repo (`F:\Project\`)

| Path                                                    | What it is                                                                                                                      |
| ------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------- |
| `handbook-source/`                                      | Clone of the GitLab Handbook at the pinned commit `2c77a1f5...`. Its own `AGENTS.md`/`CLAUDE.md` belong to GitLab; ignore them. |
| `Project Helping Material/chunking-audit.json`          | Output of an earlier chunking audit (keys: `summary`, `first_lines`, `pages`, `chunks`). Reference only.                        |
| `Project Helping Material/workspace-file-inventory.csv` | Old file inventory (paths say `F:\Industry\...`, an earlier location). Reference only.                                          |
| `Project Helping Material/pytest-session-*`             | Leftover pytest temp folders; some are access-denied. Ignore.                                                                   |
| `chunk_store.bak`                                       | Stray backup file. Not part of the repo.                                                                                        |
| `.playwright-mcp/`                                      | Browser tool logs. Ignore.                                                                                                      |

## Repo state

**`AGENTS.md` section 5 is the state of record: which iterations are merged, what `main` is at, and the measured test counts. This file does not repeat those, so the two can never disagree.** What is left to build is in `docs/03-roadmap.md`.

Verify both against `git log`, `git status` and `pytest -q` before trusting either.

- Tags: `v0.1-requirements`, `v0.2-requirements`, `v0.2-design`, `v0.3-design`. `docs/02-design.md` is at version 0.5 and `v0.5-design` is roadmap item 4, to be tagged on the commit that merges sections 4.7 and 6. 0.4 was deliberately never tagged: the file changed twice while it carried that number, so the tag would have matched no state of it.
- Tests, measured. Two things move the counts: whether `data/` is present, and whether the process may create symlinks.

| Environment | passed | skipped | xfailed |
| --- | --- | --- | --- |
| Abdul's Windows, `data/` present, symlinks refused | 513 | 1 | 16 |
| Abdul's Windows, no `data/`, symlinks refused — **also any fresh clone** | 512 | 2 | 16 |
| CI (Linux and Windows alike), no `data/`, symlinks permitted | 512 | 1 | 17 |

  The `data/` skip is `test_committed_manifest_matches_copied_data_when_present`. The other mover is `test_page_symlink_cannot_read_outside_its_department`: a strict `xfail` that calls `pytest.skip` from inside its body when `symlink_to` raises `OSError`, so it skips where symlinks are refused and xfails where they are not. It is a privilege, not a platform, so CI's two runners agree: measured on `main` at `25629f2`, `ubuntu-latest` and `windows-latest` both reported 512 passed, 1 skipped and 17 xfailed (workflow run `51294544166`). It also means that gap never reaches its assertion on Abdul's machine. An unexpected pass (XPASS) means a gap was fixed and its marker should go.

### What exists in code

- `src/core/config.py`: `ROLE_DEPARTMENTS`, `KNOWN_DEPARTMENTS`, `allowed_departments(role)`.
- `src/ingestion/departments.py`: `department_for(source_path)`, `DEPARTMENT_MAPPINGS`, `EXCLUDED_PREFIXES`.
- `src/ingestion/manifest.py`: `real_word_count`, `file_sha256`, `select_pages`, `write_manifest`, `build_manifest`.
- `src/ingestion/chunking.py`: `strip_front_matter`, `extract_title`, frozen `Chunk(chunk_id, document_id, department, text, title=None)`, `chunk_document`, `split_into_sections`, `split_long_section`.
- `src/ingestion/ingest.py`: `ingest(manifest_path, data_root, store)` returns the number of chunks stored.
- `src/core/chunk_store.py`: `ChunkStore(db_path)` with `count()`, `replace_document(document_id, chunks)` (atomic, validates), `get_chunks(departments)` (SQL `WHERE` filter, empty set returns `[]`, unknown department raises), `close()`. One table `chunks(chunk_id, document_id, department, text, title)`.
- `src/retrieval/tokenizer.py`: `tokenize(text)` lowercases and keeps `[a-z0-9]+` runs.
- `src/retrieval/bm25.py`: `BM25Index(chunks, k1=1.5, b=0.75)` with `score(query, chunk_id)` and `search(query, departments, k=20)`.
- `.github/workflows/tests.yml`: CI runs the tests on Linux and Windows for every pull request, and on pushes to `main`.
- `src/cli.py`: `python -m src.cli ingest [--db PATH]` and `python -m src.cli ask --role ROLE [--db PATH] [--k 10] [--answer] "question"`. Without `--answer` it lists the permitted chunks; with it, those same chunks go to the model and the answer is printed with one citation line each. A missing key exits 2, a provider failure exits 1, and neither is ever reported as "not found".
- `src/generation/`: `prompt.py` (build the prompt, owns `REFUSAL`), `citations.py` (validate the reply's chunk IDs, fail closed), `answer.py` (`answer_question`, the `LLMClient` protocol, and `Completion`), `groq_client.py` (`GroqClient`, key from `GROQ_API_KEY` only). `groq_client` imports `Completion` from `answer`; `answer` imports nothing from `groq_client`, so there is no cycle.

### Gaps against the docs (do not fix silently; raise with Abdul)

- Unbuilt pieces and their effects are listed in `docs/known-limits.md`.
- `Chunk` has no `section`, `source_path` or `checksum` fields yet (design section 5 data model).
- `eval/` holds `benchmark_latency.py` only (roadmap item 16's harness). There is no `eval/questions.csv` and nothing runs the acceptance question set, so FR-09 and NFR-02 are unverified; see the traceability matrix in `docs/01-requirements.md` section 8. `requirements.txt` holds pytest, groq and their dependencies.
- The model is `openai/gpt-oss-120b` (`DEFAULT_MODEL` in `src/generation/groq_client.py`), not the Llama 3.3 70B originally planned, which Groq does not serve to this key. Confirmed working end to end on 19 Dec 2026. No test can catch a wrong model id, since the suite makes no network calls, so after changing it run one real `ask --answer` query.
- `.github/workflows/secrets.yml`: Gitleaks scans every pull request and every branch push, and fails the build on a detection (NFR-07). It scans git history, not the working tree, so gitignored paths are never examined. A real leak is remedied by **rotating the key**, never by rewriting history.
