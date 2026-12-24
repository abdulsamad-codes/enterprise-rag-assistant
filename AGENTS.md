# AGENTS.md: Enterprise RAG Assistant

Read this whole file before doing anything. It is the briefing for any AI coding agent working in this repository.

## 1. Who you work with and your role

- Owner: Abdul Samad, BS Software Engineering student, based in Peshawar, Pakistan. GitHub: `abdulsamad-codes`.
- This is his first real-world-style project. It is a portfolio piece for GitHub, LinkedIn and later pitches to AI firms, so quality and clear reasoning matter more than speed.
- **Claude Code writes the code from his instructions; he directs and reviews.** He needs to understand every change (when agents wrote whole changes unexplained, he stopped understanding the code), so work in small steps and explain each one before making it.
- Repo: `https://github.com/abdulsamad-codes/enterprise-rag-assistant`. It is **public**, confirmed 19 Dec 2026. Two consequences: branch protection is free on a public repository (it would need Pro on a private one), and a committed secret is readable by anyone the moment it lands, which is why CI scans for them.

### How to respond

- Be short and direct. No long essays, no unrequested code dumps.
- Explain in plain language, from the ground up, and explain WHY, not only what.
- For a coding task, take ONE small step at a time: state the goal, the function signature and the test cases, then write the tests and the code, and stop for his review.
- Change source or test files only for what he asked. Comment every non-obvious line with why it exists.
- When asked to edit documents, follow the source text exactly. Never invent content. If something is missing, ask.
- Say "I am not sure" when you are not sure. Never guess file contents; open the file and read it.
- If you must deviate from these instructions or from `docs/02-design.md`, say so clearly BEFORE doing it.
- Do not trust any earlier AI summary of repo state. Verify with `git log`, `git status`, and by running the tests.

## 2. Source of truth

- `docs/01-requirements.md` (v0.2): what the system does. Functional requirements FR-01..FR-13, non-functional NFR-01..07, roles, test-question plan, traceability table.
- `docs/02-design.md` (v0.3): how it is built. Its section 11 lists design-level limitations; gaps that are still to be built are in `docs/known-limits.md`.
- `docs/data-sources.md`: the pinned data source, the department mapping table, the excluded paths.
- Code must follow these documents. If code needs a design change, STOP and tell him. Never change the design silently.
- Each requirement (FR-xx / NFR-xx) should end up covered by a test.

## 3. What the project is

A production-style RAG assistant that answers employee questions from company documents, with citations and role-based access control (RBAC).

- Demo data: the public GitLab Handbook (CC BY-SA 4.0, attribution is in the README).
- Pinned handbook commit: `2c77a1f5b8c8a80cb7b5151ff11cfad84f98bfbb`.
- Roles: `new_hire`, `hr`, `finance`, `engineer`. Departments: `onboarding`, `general`, `people`, `finance`, `engineering`.
- Role to departments (one table in `src/core/config.py`): new_hire = onboarding + general; hr = people + onboarding + general; finance = finance + onboarding + general; engineer = engineering + onboarding + general.

### Planned stack

Python 3.12, FastAPI, ChromaDB behind a `VectorStore` interface, BM25 keyword search, small cross-encoder reranker, Groq behind an `LLMClient` interface, Streamlit UI, SQLite chunk store, Docker later.

The model is `openai/gpt-oss-120b`, set by `DEFAULT_MODEL` in `src/generation/groq_client.py`. This plan originally said Llama 3.3 70B, but Groq serves no Llama model to this project's API key, checked against the provider's own model list on 19 Dec 2026. The model id is configuration, not design: the interface is what the design fixes, so changing it is one line and no new class.

## 4. Non-negotiable design rules

1. The access filter is applied BEFORE retrieval results reach the LLM (both vector and keyword search). Never rely on prompt instructions for security.
2. The user role comes from a signed token verified by the backend. The UI contains no permission logic.
3. Fail closed: an unknown role or unknown path raises an error. Never fall back to a default access level.
4. Blocked documents and missing documents give the same generic "not found" reply.
5. Keyword search: score all chunks, mask disallowed departments, THEN take top-k.
6. "Not found" uses the reranker score (or best vector similarity when the reranker is off), never the fused RRF score.
7. The LLM returns chunk IDs. Remove IDs that were not given to it. If none remain, return "not found". Do not re-prompt.
8. The chunk store is the single source of truth. Both indexes are rebuilt or updated from it. Updates are per document (by checksum), not full re-embedding.
9. Query logs store role, chunk IDs, scores, latency, token count. Question and answer text only when content logging is switched on. Truncate and sanitize any logged role value.
10. Single API worker in v1 (embedded ChromaDB limitation).

## 5. Current state (update this section after every merged PR)

Phases 1 and 2 (requirements, design) are finished and tagged (`v0.2-requirements`, `v0.3-design`). Phase 3 (implementation) is in progress. Iteration 1 is merged (`fc83fc7`, PR #28). Iteration 2 (generation) is merged: PR #33 (`3ac9d07`) landed it one commit short, and PR #34 (`d5e001b`) carried the missing model fix. PR #35 (`5a64d57`) closed a fail-open path in `check_reply` and added `docs/03-roadmap.md`. Eleven more have landed since, across two sessions and three agents: #36 (`c476b5d`) token counts, #37 (`13eac44`) a manifest-header gap record, #38 (`9e3ed82`) the known-limits writeup, #39 (`14bbaed`) chunk-title sanitizing, #40 (`ea80a90`) secret scanning in CI, #41 and #42 (`0575e9b`) the requirements corrections and the API contracts in design section 6, #44 (`bd0e8ae`) `ChunkStore.delete_document`, #43 (`a32bc84`) the latency budget, and #45 (`03e2627`) the chunking minimum-size merge. PR #46 (`8cb08d5`) added the handover and PR #47 (`6487411`) added the signed-token API. PR #48 (`0c5ed6b`) added query logging, and PR #49 (`0f3f6e6`) added latency benchmarking and the Gitleaks pull-request permission. Four more have landed this session: #50 (`f71ff92`) incremental ingestion by checksum, #51 (`90f6af9`) a citation-fence false refusal, #52 (`088d46d`) fail-closed handling of a malformed manifest and an unreadable database, and #53 (`9e2878a`) the ingest command's own error reporting, which #52 had left raising tracebacks. Two more followed: #54 (`9dfba46`) corrected this section's own recorded state, and #55 (`a3e9551`) made the query log recover instead of refusing every later request. `main` is at `25629f2`. `v0.3-requirements` and `v0.5-design` are tagged on `0575e9b`. Branch protection on `main` is on, requiring both pytest checks.

**`docs/04-handover.md` governed the pause when Claude Code was unavailable; that pause ended on 23 Dec 2026.** Claude Code writes the code again and Codex verifies it, so the handover's clone assignments still apply but its two-agent rotation does not. Its one rule that still binds is the reason it was written: no agent reports a figure it has not measured, and stopping on a baseline mismatch is always correct.

Test counts depend on the presence of `data/` and symlink privileges. Measured on `main` at `25629f2` with symlinks refused: 513 passed, 1 skipped and 16 xfailed with `data/`, and 512 passed, 2 skipped and 16 xfailed without it. CI, where symlinks are permitted, measured 512 passed, 1 skipped and 17 xfailed on both `ubuntu-latest` and `windows-latest` (workflow run `51294544166`). Measure the figure; never infer it from the last one plus the tests you added.

Done:

- `src/core/config.py`: `ROLE_DEPARTMENTS` (immutable table role -> departments), `allowed_departments(role)` (raises `ValueError` for unknown roles), and `KNOWN_DEPARTMENTS` (derived from the table, so there is one source of truth). `load_access_config(path)` reads a customer's own departments, roles and path rules (FR-25) from the file named by `ACCESS_CONFIG_PATH`. That file replaces the demo tables completely; a wrong file stops the program and never falls back to them. `config/access.example.toml` is the demo written as such a file.
- `src/ingestion/departments.py`: `department_for(source_path)`. Segment-based, longest prefix wins, strict character allowlist (letters and digits of any language, spaces and `. _ - ( ) & ' ’ ,`), refuses traversal, empty segments, leading space, trailing dot/space, invisible characters, names Windows reserves, excluded paths (`finance/readmes`, `finance/jihu-support` in the demo), unmapped paths, and paths that only look like their most specific rule (case, spacing or look-alike letters, see `src/core/look_alikes.py`). The rules come from the customer's file when one is set.
- `src/ingestion/manifest.py`: `real_word_count`, `file_sha256` (LF-normalized), `select_pages` (deterministic round-robin across sibling folders), `write_manifest`, `build_manifest`. Without quotas, the demo takes its sample and a customer file takes every eligible page. Quotas given to `build_manifest` must name every department. It reports every skipped page by reason. To change a customer's rules safely, follow `docs/data-sources.md`: stop the service, change the file, rebuild the manifest, ingest, start.
- `docs/data-manifest.csv`: 190 pages (engineering 60, finance 35, people 50, onboarding 5, general 40), sorted, with SHA-256. `data/` (git-ignored) holds the copied pages locally.
- `src/ingestion/chunking.py`: `strip_front_matter`, `extract_title`, `split_into_sections` (new section at `#`..`######` followed by a space; `#` lines inside backtick code fences are not headings), `split_long_section` (packs whole paragraphs under a soft word limit), frozen `Chunk` (chunk_id, document_id, department, text, title) and `chunk_document(source_path, department, text, max_words=300)`, which raises `ValueError` for an unknown department. `document_id` is the page's `source_path`; `chunk_id` is `source_path#000`, `#001`, and so on.
- `src/core/chunk_store.py`: SQLite chunk store, the single source of truth. Replaces one document's chunks and checksum/department state atomically, deletes document state with its chunks, and filters by department.
- `src/retrieval/tokenizer.py` and `src/retrieval/bm25.py`: BM25 keyword search. Statistics cover all chunks; disallowed departments are masked before top-k.
- `src/ingestion/ingest.py`: validates page bytes against the manifest checksum, skips unchanged checksum/department pairs, and updates changed pages in the chunk store.
- `src/cli.py`: `ingest` and `ask` commands, plus `--answer` on `ask` (iteration 2).
- `src/generation/prompt.py`: `build_prompt(question, chunks)`. Fails on no chunks or a duplicate `chunk_id`; strips the closing document marker out of chunk text so a page cannot end the fence early; asks for one JSON object with `answer` and `citations`.
- `src/generation/citations.py`: `check_reply(reply, supplied_ids) -> Answer`. Fails closed on anything unparseable, drops citation IDs that were not supplied, and returns "not found" when none survive, when the answer is empty or whitespace, or when the answer is the refusal phrase itself. Never re-prompts (design rule 7). The refusal phrase lives once, as `REFUSAL` in `prompt.py`, so the prompt and this check cannot drift apart.
- `src/generation/answer.py`: `answer_question(question, chunks, client)`, the `LLMClient` protocol, and frozen `Completion(text, prompt_tokens, completion_tokens)`. No permitted chunk means the model is never called; a provider failure propagates instead of becoming "not found". The token counts are attached to the returned `Answer`, including a refused one, because the call was paid for either way. A count the provider did not report is `None`, never `0`.
- `src/generation/groq_client.py`: `GroqClient`, reading `GROQ_API_KEY` from the environment only. Refuses to build without a key, never stores the key on the object, and sends `temperature=0`.
- Tests cover all of the above, including guards that keep the mapping and the role table in agreement.
- `src/core/query_log.py`: asynchronous JSONL query logs, sanitized roles, opt-in content and daily rotation.
- `src/api/app.py` and `src/api/auth.py`: FastAPI login, ask and health endpoints with expiring signed role tokens. Configure `API_TOKEN_SECRET`, then either company sign-in (`OIDC_*`, design section 6.3) or local accounts (`API_LOCAL_ACCOUNTS=1` and `API_USERS_JSON` (username to `password_hash` and `role`; make the hash with `python -m src.cli hash-password`)) and optionally `CHUNK_DB_PATH` before running the service. `API_DOCS=1` switches on the API description pages (`/docs`, `/redoc`, `/openapi.json`); they are off by default.
- `.github/workflows/tests.yml`: CI runs the tests on Linux and Windows for every pull request, and on pushes to `main`.

### Chunk statistics, measured at iteration 1 (`fc83fc7`)

From ingesting the 190 manifest pages into an empty store. Words are whitespace-separated.

- 3,879 chunks, median 77 words.
- 571 chunks under 20 words, 308 heading-only chunks (every non-blank line is a heading).
- 111 chunks over 300 words, largest 1,643 words.
- 7 chunks have unmatched backtick fences.

### Decisions agreed for chunking (write tests first, one at a time)

1. Done: `strip_front_matter(text)` removes a leading `---` block only when it has a closing `---`; the `title:` becomes the chunk title.
2. Not built: merge any piece under 20 words into the next piece (the last one into the previous one). The value is tunable in evaluation.
3. Not built: split a paragraph longer than the limit at line boundaries (never inside a line, never inside a code fence). A single very long line stays whole.

## 6. What is left (in order)

`docs/03-roadmap.md` is the running order of work, numbered, with a status
column and the reason each item matters. Read it before starting anything and
update it as items land. The summary below is the headline only.

### Next

1. Iteration 3: FastAPI endpoint with signed-token auth, a generic "not found" reply, and query logging (truncate and sanitize logged role values).
2. Decide the gaps recorded as strict `xfail` in `tests/test_known_gaps*.py`: each is a runnable specification, so fixing one makes its test pass and the marker comes off. Some encode design decisions that have not been made (a checksum mismatch raising, a symlink out of its department raising) and need Abdul's call before anyone implements them.

### Later

- Chunking: minimum-size merge (20 words) and fence-safe line-boundary splitting.
- Chunk store: per-document incremental updates by checksum.
- Retrieval: ChromaDB, hybrid search, reranker, "not found" threshold.
- API: FastAPI, signed-token auth, generic "not found", query logging (truncate and sanitize logged role values).
- UI: Streamlit. Evaluation set in `eval/`. Docker.

### Small cleanup items

- Add a short note to the design document about the `document_id`/`chunk_id` format and the chunk-size decisions once the chunking items above are done.

## 7. Working method: TDD, one small piece at a time

For every new function:

1. State the goal, the signature and the test cases (inputs and expected outputs), including edge cases and failure cases.
2. Write the tests, run `pytest`, and show RED.
3. Write the minimum code, run `pytest`, and show GREEN.
4. Prove the tests catch bugs with a quick mutation check (break the code on purpose, see a test fail, restore).
5. Stop: show the diff stat, the pytest line and the mutation result, and wait for his review.
6. Work on a branch; commit only with his approval, push only when he says so, then PR, merge, sync `main`.

## 8. Engineering conventions

- Windows, PowerShell, `.venv` at the project root. Give PowerShell commands, never bash-only commands. The tests must also pass on Linux.
- Layout: `src/api`, `src/ingestion`, `src/retrieval`, `src/generation`, `src/core`, `tests/`, `eval/`, `docs/`.
- Every access-control rule needs a test.
- One Git branch per piece of work (`feat/...`, `fix/...`, `docs/...`, `test/...`). Conventional commits: `feat:`, `fix:`, `docs:`, `test:`, `chore:`. Merge through a pull request into `main`. Tag each finished phase.
- **No `Co-Authored-By` or session-link trailer lines in commit messages or PR descriptions.** The owner explicitly does not want them.
- Ask him before every commit; never push without his say-so. Show `git status` and `git diff --stat` when asking.
- Stage files by name; never `git add .`.
- Never commit `.env`, `data/`, `logs/`, `.venv/`, `chroma_db/`, `*.db`, API keys, or secrets.
- Keep Markdown tables with every row on one line, and a blank line before and after each heading.
- Do not rewrite merged Git history. Seven older commits carry session-link trailers; the owner chose to leave them.

## 9. Starting a session

When he opens a session, do this first and report briefly:

1. `git branch --show-current`, `git status`, `git log --oneline -5`.
2. Activate `.venv` and run `pytest -q`. `main` at `25629f2` measured 513 passed, 1 skipped and 16 xfailed with `data/` when symlink creation was refused, and 512 passed, 2 skipped and 16 xfailed without it. Re-measure in each environment. `test_page_symlink_cannot_read_outside_its_department` skips when symlink creation is refused and xfails when it is permitted. An unexpected pass (XPASS) means the gap was fixed and its marker should go.
3. Read `docs/03-roadmap.md` for what is next, then `docs/01-requirements.md`, `docs/02-design.md` and `docs/data-sources.md` if you have not read them this session.
4. Tell him which item in section 6 is next, and wait for his instructions.

If anything contradicts this file (for example the test count differs), tell him; do not guess which one is right.
