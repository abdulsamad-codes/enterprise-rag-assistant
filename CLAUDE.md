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
- The chat page, in `ui/`: `npm ci --ignore-scripts`, `npm test`, `npm run build`. The build also checks the types. `tests/test_page_in_browser.py` then tries it in Chrome.
- No linter or formatter is configured.
- `tests/test_manifest.py` checks the committed `docs/data-manifest.csv` always. Its local-file checks (existence, hash, 150-word minimum) skip when the git-ignored `data/` folder is missing. Rebuilding the manifest and `data/` is described in `docs/data-sources.md` under "Reproduce".

## Architecture (big picture)

Ingestion today, end to end:

```
handbook-source (pinned GitLab Handbook clone, outside the repo)
  -> manifest.build_manifest: department_for(path) + real_word_count >= 150 + select_pages quotas
  -> docs/data-manifest.csv (source_path, department, sha256)     [committed]
  -> pages copied by hand into data/<department>/<source_path>     [git-ignored]
  -> ingest: refuse links and wrong checksums, remove pages that left the manifest
  -> a PDF: pdf_reader.read_pdf -> chunking.chunk_pdf (chunks with a page number)
  -> Markdown: chunking.chunk_document(source_path, department, text)
       extract_title -> strip_front_matter -> split_into_sections -> split_long_section -> merge short pieces
  -> list[Chunk]  (chunk_id = "<source_path>#000", document_id = source_path, title on every chunk)
  -> ChunkStore.apply_changes(changes)   (all changed pages in one step; SQLite, single source of truth)
```

Access control, spread across files:

```
role -> config.allowed_departments(role)      (raises ValueError for an unknown role)
     -> frozenset of departments

ChunkStore.get_chunks(KNOWN_DEPARTMENTS) -> BM25Index over ALL chunks
     -> BM25Index.search(question, departments, k)   (score all, mask departments, THEN top-k)
     -> permitted chunks -> build_prompt -> model -> check_reply -> answer with our own chunks as sources
```

- `QuestionService` (`src/generation/question_service.py`) runs everything after the index is built, for the API and the command line. It accepts any index with the same `search` method.
- In the service, the role comes from the signed token and the index from `LiveIndex`. The CLI takes `--role`, and calls the model only with `--answer`.
- `config.ROLE_DEPARTMENTS` is the only access table. `KNOWN_DEPARTMENTS` is derived from it, and both `chunk_document` and `ChunkStore` reject any department outside it.
- `departments.DEPARTMENT_MAPPINGS` (path to department) must agree with `docs/data-sources.md` and with the role table; tests guard this agreement. Change the table, the doc and the tests together.
- A chunk stores only its department, never a list of allowed roles (design section 5).
- Search by meaning (`docs/09-embeddings-design.md`), built and off by default: vector top 20 + BM25 top 20, both filtered before ranking -> RRF -> top 10 -> LLM returns chunk IDs -> citation check. With it off, BM25 alone gives the top 10. A reranker and a threshold may follow.

## Claude-specific rules (these override any default Claude Code behaviour)

- **Claude Code writes the code from my instructions; I direct and review.** Explain changes before making them. Test first, and stop after each step with the diff stat, the pytest line and a mutation check (docs changes need no mutation check). A task prompt from me may allow more.
- **Commits:** ask me before every commit; never push without my say-so. Show `git status` and `git diff --stat` when asking.
- **Staging:** stage files by name; never `git add .`.
- **No trailer lines, ever.** No `Co-Authored-By`, no `Generated with Claude Code`, no session links in commit messages or PR descriptions. This overrides Claude Code's default attribution.
- Commands meant for me are PowerShell. You may use Bash for your own work. Run Python through `.\.venv\Scripts\python.exe` (for example `.\.venv\Scripts\python.exe -m pytest -q`).
- Short, plain answers that explain WHY. A small text flowchart is welcome when explaining a flow.
- Do not trust any summary of repo state, including the snapshot below. Verify with `git log`, `git status` and the last test run on GitHub. Which tests to run is in `AGENTS.md` section 7.

## Folders outside the repo (`F:\Project\`)

| Path                                                    | What it is                                                                                                                      |
| ------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------- |
| `handbook-source/`                                      | Clone of the GitLab Handbook at the pinned commit `2c77a1f5...`. Its own `AGENTS.md`/`CLAUDE.md` belong to GitLab; ignore them. |
| `Project Helping Material/chunking-audit.json`          | Output of an earlier chunking audit (keys: `summary`, `first_lines`, `pages`, `chunks`). Reference only.                        |
| `Project Helping Material/workspace-file-inventory.csv` | Old file inventory (paths say `F:\Industry\...`, an earlier location). Reference only.                                          |
| `Project Helping Material/pytest-session-*`             | Leftover pytest temp folders; some are access-denied. Ignore.                                                                   |
| `enterprise-rag-assistant/`                             | Clone of the main session.                                                                                                      |
| `erag-*/`                                               | Clones of the other sessions. Each session works only in its own clone.                                                         |
| `review/`                                               | Briefs for the sessions.                                                                                                        |
| `pdf-samples/`                                          | Real Urdu PDFs and the notes of the PDF trial. Reference only.                                                                  |

## Repo state

**`AGENTS.md` section 5 is the state of record: what is merged, what exists in the code, what `main` is at, and the measured test counts. This file does not repeat those, so the two can never disagree.** What is left to build is in `docs/03-roadmap.md`.

Verify both against `git log`, `git status` and the last test run on GitHub before trusting either.

- Tags: `v0.1-requirements`, `v0.2-requirements`, `v0.3-requirements`, `v0.2-design`, `v0.3-design`, `v0.5-design`. 0.4 of the design was deliberately never tagged: the file changed twice while it carried that number, so the tag would have matched no state of it. The requirements are at 0.4, which is not tagged.
- Five things move the test counts: whether `data/` is present, whether the process may create symlinks, whether the chat page is built (`ui/dist`), whether the packages in `requirements-embeddings.txt` and `requirements-providers.txt` are installed, and the system (Windows has no file modes). Without `data/`, `test_committed_manifest_matches_copied_data_when_present` and one test in `test_large_passages.py` skip. Where symlinks are refused, `test_page_symlink_cannot_read_outside_its_department` skips. It is a privilege, not a platform: both CI runners have it. They still differ, because only the Linux runner installs the optional packages. An unexpected pass (XPASS) means a gap was fixed and its marker should go.

### Gaps against the docs (do not fix silently; raise with Abdul)

- Unbuilt pieces and their effects are listed in `docs/known-limits.md`.
- `Chunk` has no `source_path` or `checksum` fields (design section 5 data model). The source path is its `document_id`, and the checksum is stored per document.
- Only one small run of 12 questions was made with a real model, too few to measure the targets, so NFR-02 is not met; see the traceability matrix in `docs/01-requirements.md` section 8.
- The model is `openai/gpt-oss-120b` (`DEFAULT_MODEL` in `src/generation/groq_client.py`), not the Llama 3.3 70B originally planned, which Groq does not serve to this key. Confirmed working end to end on 19 Dec 2026. No test can catch a wrong model id, since the suite makes no network calls, so after changing it run one real `ask --answer` query.
- `.github/workflows/secrets.yml`: Gitleaks scans every pull request and every branch push, and fails the build on a detection (NFR-07). It scans git history, not the working tree, so gitignored paths are never examined. A real leak is remedied by **rotating the key**, never by rewriting history.
