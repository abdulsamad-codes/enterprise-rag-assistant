# AGENTS.md: Thalven

Read this whole file before doing anything. It is the briefing for any AI coding agent working in this repository.

## 1. Who you work with and your role

- Owner: Abdul Samad, BS Software Engineering student, based in Peshawar, Pakistan. GitHub: `abdulsamad-codes`.
- The project is a commercial product for companies, universities and other organisations, where security comes first and limits are stated honestly. Quality and clear reasoning matter more than speed.
- **Claude Code writes the code from his instructions; he directs and reviews.** He needs to understand every change (when agents wrote whole changes unexplained, he stopped understanding the code), so work in small steps and explain each one before making it.
- Repo: `https://github.com/abdulsamad-codes/enterprise-rag-assistant`. It is **public**, confirmed 19 Dec 2026. Two consequences: branch protection is free on a public repository (it would need Pro on a private one), and a committed secret is readable by anyone the moment it lands, which is why CI scans for them.

### How to respond

- Be short and direct. No long essays, no unrequested code dumps.
- Explain in plain language, from the ground up, and explain WHY, not only what.
- For a coding task, take ONE small step at a time: state the goal, the function signature and the test cases, then write the tests and the code, and stop for his review. A task prompt from him may allow more.
- Change source or test files only for what he asked. Comment every non-obvious line with why it exists.
- When asked to edit documents, follow the source text exactly. Never invent content. If something is missing, ask.
- Say "I am not sure" when you are not sure. Never guess file contents; open the file and read it.
- If you must deviate from these instructions or from `docs/02-design.md`, say so clearly BEFORE doing it.
- Do not trust any earlier AI summary of repo state. Verify with `git log`, `git status`, and by running the tests.

## 2. Source of truth

- `docs/01-requirements.md` (v0.4): what the system does. Functional requirements FR-01..FR-25, non-functional NFR-01..NFR-20, roles, test-question plan, traceability table.
- `docs/02-design.md` (v0.5): how it is built. Its section 11 lists design-level limitations; gaps that are still to be built are in `docs/known-limits.md`.
- `docs/data-sources.md`: the pinned data source, the department mapping table, the excluded paths.
- Code must follow these documents. If code needs a design change, STOP and tell him. Never change the design silently.
- Each requirement (FR-xx / NFR-xx) should end up covered by a test.

## 3. What the project is

The product is called **Thalven**. Its first name was Enterprise RAG Assistant. The repository, the folders and the names inside the sign-in tokens still use the old one: leave them until Abdul decides otherwise.

A production-style RAG assistant that answers employee questions from company documents, with citations and role-based access control (RBAC).

- Demo data: the public GitLab Handbook (CC BY-SA 4.0, attribution is in the README).
- Pinned handbook commit: `2c77a1f5b8c8a80cb7b5151ff11cfad84f98bfbb`.
- Roles: `new_hire`, `hr`, `finance`, `engineer`. Departments: `onboarding`, `general`, `people`, `finance`, `engineering`.
- Role to departments (one table in `src/core/config.py`, replaced completely by a customer's own file when `ACCESS_CONFIG_PATH` names one; set it to `demo` for this table, because nothing starts without a choice): new_hire = onboarding + general; hr = people + onboarding + general; finance = finance + onboarding + general; engineer = engineering + onboarding + general.

### Planned stack

Python 3.12, FastAPI, SQLite chunk store, BM25 keyword search, local embeddings (Granite 97M) with vectors in the chunk store, Groq, Anthropic or OpenAI behind an `LLMClient` interface, a chat page in React, Docker later. A reranker may follow.

Built so far: FastAPI, BM25, the three model providers, the SQLite chunk store, and search by meaning with the local embeddings, merged with BM25 (design: `docs/09-embeddings-design.md`). Search by meaning is off by default. The chat page is built in English. The reranker, the page's Urdu texts and Docker are not built.

The model provider is a setting (`MODEL_PROVIDER`: `groq`, `anthropic` or `openai`; see `docs/settings.md`). Without it, Groq is used with the model `openai/gpt-oss-120b`, set by `DEFAULT_MODEL` in `src/generation/groq_client.py`. No live call has been made to Anthropic or OpenAI yet. This plan originally said Llama 3.3 70B, but Groq serves no Llama model to this project's API key, checked against the provider's own model list on 19 Dec 2026. The model id is configuration, not design: `MODEL_NAME` changes it without a code change.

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
10. Single API worker in v1. Signed-in tokens, sign-in tickets, failed sign-ins, usage counts and the audit log's chain are kept in the memory of one process, so a second worker would refuse the first one's tokens, count limits separately and break the chain.

## 5. Current state (update this section after every merged PR)

Phases 1 and 2 (requirements, design) are finished. Phase 3 (implementation) is in progress: ingestion, keyword search, search by meaning (off by default), generation, the API with sign-in, the evaluation and the chat page in English are merged. This section describes `main` at `ec53898` (PR #161). For the history, use `git log --first-parent`; for what each requirement still lacks, `docs/01-requirements.md` section 8.

**The first release is frozen since 26 Dec 2026:** no new functions, only tests of the whole system and fixes for the faults they find. English comes first. What waits for the next iteration is at the top of `docs/03-roadmap.md`.

**`docs/04-handover.md` governed the pause when Claude Code was unavailable; that pause ended on 23 Dec 2026.** Claude Code writes the code again and Codex verifies it. The handover's clone assignments and its two-agent rotation no longer apply: each session works only in its own clone, and `F:\Project\enterprise-rag-assistant` is the main session's folder. The handover's one rule that still binds is the reason it was written: no agent reports a figure it has not measured, and stopping on a baseline mismatch is always correct.

Test counts depend on the system, the presence of `data/`, symlink privileges, whether the chat page is built, and the optional packages in `requirements-embeddings.txt` and `requirements-providers.txt`. Without them, most tests of search by meaning and the tests with the real Anthropic and OpenAI libraries are skipped. Measured on the content of `main`:

| Environment | Commit | passed | skipped | xfailed |
| --- | --- | --- | --- | --- |
| Windows, `data/` present, symlinks refused, no optional packages, chat page built | `ec53898` | 4,397 | 143 | 8 |
| CI on Windows: no `data/`, symlinks permitted, no optional packages | `ec53898` | 4,393 | 147 | 8 |
| CI on Linux: no `data/`, symlinks permitted, optional packages installed | `ec53898` | 4,562 | 10 | 8 |

Measure the figure; never infer it from the last one plus the tests you added.

Done:

- `src/core/config.py`: the only access table. `allowed_departments(role)` raises for an unknown role. `load_access_config(path)` reads a customer's own departments, roles and path rules (FR-25); a wrong file stops the program and never falls back to the demo. `ACCESS_RULES` is the SHA-256 of that file, or `demo`. `config/access.example.toml` is the demo written as such a file.
- `src/ingestion/departments.py`: `department_for(source_path)`, longest prefix wins. Refuses unsafe names, excluded and unmapped paths, and paths that only look like a stricter rule (`src/core/look_alikes.py`). To change a customer's rules safely, follow `docs/data-sources.md`.
- `src/ingestion/manifest.py`: `build_manifest` writes `docs/data-manifest.csv` (190 demo pages with SHA-256) and reports every skipped page by reason. `data/` (git-ignored) holds the copied pages locally.
- `src/ingestion/chunking.py`: `chunk_document` for Markdown and `chunk_pdf` for PDF pages. `document_id` is the page's `source_path`; `chunk_id` is `source_path#000`, `#001`, and so on. Every chunk is cut to the size that can be sent, and pictures stored as text are dropped.
- `src/core/passage.py`: writes and measures one passage as the model gets it, and holds its size limit. Chunking and the prompt both use it.
- `src/ingestion/ingest.py`: checks each page against its manifest checksum, skips unchanged pages, and removes pages that left the manifest. Withdrawn access goes first and stays away. All changed pages are then saved in one step, so a failed run keeps the old texts (FR-24). It loads Markdown and PDF files that contain text, and opens only ordinary files.
- `src/ingestion/pdf_reader.py` and `pdf_worker.py`: read a PDF in a separate process with limits. The manifest and ingestion both use them; scanned, locked and damaged PDFs are skipped and reported.
- `src/core/chunk_store.py`: SQLite chunk store, the single source of truth. `apply_changes` saves changes to many documents together, all or none. It filters by department and holds the vectors when search by meaning is on.
- `src/retrieval/`: `tokenizer.py` (words of any language, with Urdu word forms from `urdu_words.txt`), `bm25.py` (statistics cover all chunks; disallowed departments are masked before top-k), `embeddings.py` (the local model, switched on with `EMBEDDINGS_ENABLED`), `hybrid.py` (merges both searches by rank; other departments are removed before the ranking), `live_index.py` (the service follows the chunk store, and updates only the pages that changed where it can) and `settings.py` (`TOP_K`, shared by the service and the CLI).
- `src/generation/`: `prompt.py` (every field is written as JSON, so text cannot imitate the prompt's structure; `fit_passages` limits the size), `safe_text.py` (makes an answer and its source names safe to show), `provider.py` (rules for every provider: errors, safe address, no debug logs, longest reply), `model_client.py` (chooses the provider from the settings), `provider_client.py` (what every provider's client shares: key from the environment only, 8 seconds for the whole call, requests only to the checked address), `groq_client.py`, `anthropic_client.py` and `openai_client.py` (how each provider writes a request and a reply; a new provider is one more such file and its name in `model_client.py`), `shared_client.py` (one model client for the whole service), `citations.py` (`check_reply` fails closed), `answer.py` (`answer_question`; a provider failure never becomes "not found") and `question_service.py` (`QuestionService`: search for a role, ask the model, list the sources; the API and the command line both use it, so change those steps only there).
- `src/cli.py`: `ingest`, `ask` (with `--answer` to call the model), `verify-log`, `hash-password` and `admin-key`.
- `src/api/`: `app.py` reads the settings, connects the parts and checks startup. The addresses are in `sign_in.py`, `questions.py`, `health.py`, `admin.py` (an administrator ends a person's access, design section 6.6) and `page.py` (delivers the chat page); a new address goes in one of these or in a file of its own. `records.py` writes to the audit log and `errors.py` holds shared replies. Also `auth.py` (tokens), `token_store.py` (where tokens and sign-in tickets are kept, in memory for now), `oidc.py` (company sign-in), `passwords.py` (Argon2id with exactly our settings, and the rules for a new password) and `limits.py` (request size, sign-in attempts, usage).
- `ui/`: the chat page in React and TypeScript, with exactly locked packages (design: `docs/11-chat-page-design.md`). `ui/src` is the page, with every text in `texts.ts`; `ui/tests` runs without a browser, `ui/browser` in Chrome. The page holds no permission logic and never sees the token. The service delivers the built page when `PAGE_DIR` names its folder.
- `eval/`: the question set and its runner, the Urdu questions (`run_urdu.py`, no key needed), the hostile documents and questions, the latency benchmark and the load test. See `eval/README.md`.
- Tests cover all of the above, including guards that keep the mapping and the role table in agreement. `tests/test_whole_system.py` and `tests/test_company_sign_in_whole.py` run the real service as its own process, against a stand-in model provider and a stand-in company sign-in. `tests/test_page_in_browser.py` tries the page in Chrome, and is skipped where the page is not built. Do not run two Chromes at once on a small computer.
- `src/core/query_log.py`: the audit log. Asynchronous JSONL, each line chained to the one before, the access rules in use with every question, sanitized roles, opt-in content and daily rotation. A token or an answer is sent only after its record is on the disk. `verify-log` prints a note that shows later whether somebody rebuilt the log. `file_lock.py` keeps a second process from writing to the same log.
- Running the service: FastAPI login, ask and health endpoints with expiring signed role tokens. Configure `API_TOKEN_SECRET`, then either company sign-in (`OIDC_*`, design section 6.3) or local accounts (`API_LOCAL_ACCOUNTS=1` and `API_USERS_JSON` (username to `password_hash` and `role`; make the hash with `python -m src.cli hash-password`)) and optionally `CHUNK_DB_PATH` before running the service. `API_DOCS=1` switches on the API description pages (`/docs`, `/redoc`, `/openapi.json`); they are off by default.
- `.github/workflows/tests.yml`: CI runs the tests on Linux and Windows for every pull request, and on pushes to `main`.
- `.github/workflows/secrets.yml`, `audit.yml` and `page.yml`: the secret scan, the check for vulnerable packages, and the chat page (its tests, its build and Chrome). A ruleset on `main` requires these three and both pytest jobs to pass. It does not require a branch to contain the newest `main`, so two green pull requests can still break it together, as #155 and #156 did. Merge `main` into a branch before its last run.

### Chunk statistics, measured at `130a0a9`

From chunking the 190 manifest pages. Words are whitespace-separated.

- 3,481 chunks, median 95 words.
- No chunk under 20 words, 3 heading-only chunks (every non-blank line is a heading).
- 25 chunks over 300 words, largest 586 words. `docs/known-limits.md` explains why under "Chunking".

## 6. What is left (in order)

`docs/03-roadmap.md` is the running order of work, numbered, with a status
column and the reason each item matters. Read it before starting anything and
update it as items land. The summary below is the headline only.

- The evaluation of search by meaning, off and on, and its measurements on a server (item 24). Then the reranker and the "not found" threshold (item 25).
- The full evaluation with a real model (item 26). It needs Abdul's approval. One small run with 12 questions was made.
- A check of the chat page by a person (item 27), and Docker (item 28).
- Conversation memory (item 37), last before the first release.
- Gemini as a further provider (item 36). Several roles for one person (item 38) and the university PDFs (item 39) come later. So do a model on the customer's own server (item 40) and the guides and security pack for customers (item 41). Questions that judge a text (item 42) and questions that have nothing to do with the documents (item 43) are for the next iteration.

Gaps in the current code are in `docs/known-limits.md`. Eight of them are recorded as strict `xfail` in `tests/test_known_gaps*.py`: each is a runnable specification, so fixing one makes its test pass and the marker comes off. One that encodes a design decision that has not been made needs Abdul's call before anyone implements it.

### Small cleanup items

- Add a short note to the design document about the `document_id`/`chunk_id` format and the chunk-size decisions. Section 5 there still shows an older format.

## 7. Working method: TDD, one small piece at a time

For every new function:

1. State the goal, the signature and the test cases (inputs and expected outputs), including edge cases and failure cases.
2. Write the tests, run `pytest`, and show RED.
3. Write the minimum code, run `pytest`, and show GREEN.
4. Prove the tests catch bugs with a quick mutation check (break the code on purpose, see a test fail, restore).
5. Stop: show the diff stat, the pytest line and the mutation result, and wait for his review.
6. Work on a branch; commit only with his approval, push only when he says so, then PR, merge, sync `main`.

**Which tests to run** (Abdul's rule of 26 Dec 2026, because repeated full runs cost too much time and quota):

- **On the laptop:** only the tests of the files that changed and of the code that uses them. No tests for a change to documents only, except the one test file that reads them (`tests/test_settings_docs.py`).
- **The full suite runs on GitHub,** once for each pull request. That run decides. Do not repeat it on the laptop.
- **Deliberate breaks:** only for access control, sign-in, the audit log and deleting data, and only the few that matter.
- One session at a time, unless he asks for more.

## 8. Engineering conventions

- Windows, PowerShell, `.venv` at the project root. Commands meant for Abdul are PowerShell, never bash-only. Agents may use Bash for their own work. The tests must also pass on Linux.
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
2. Do not run the full suite. Read the result of the last "tests" run on `main` on GitHub (`gh run list --branch main`) and compare it with the table in section 5. `test_page_symlink_cannot_read_outside_its_department` skips when symlink creation is refused. An unexpected pass (XPASS) means the gap was fixed and its marker should go.
3. Read `docs/03-roadmap.md` for what is next, then `docs/01-requirements.md`, `docs/02-design.md` and `docs/data-sources.md` if you have not read them this session.
4. Tell him which item in section 6 is next, and wait for his instructions.

If anything contradicts this file (for example the test count differs), tell him; do not guess which one is right.
