# 03-roadmap.md: What is left, in order

Version 0.1. Written 19 Dec 2026.

This file is the running order of work. `docs/01-requirements.md` says what the
system must do and `docs/02-design.md` says how it is built; this one says what
is left and what comes next. Update the status column as items land, and strike
nothing out without replacing it with the commit that closed it.

Status values: `blocked`, `next`, `open`, `later`.

## Phase 0: unblock main (do first)

| # | Item | Status | Why it is first |
| --- | --- | --- | --- |
| 1 | Merge PR #34 | done (`d5e001b`) | `main` had carried `llama-3.3-70b-versatile`, which Groq does not serve to this key, because PR #33 merged one commit short. A fresh clone now works. |
| 2 | Sync local `main`, delete `feat/llm-citations` locally and on GitHub | done | Branch was spent once #34 landed. `feat/llm-citations` and `fix/citations-fail-open` are both deleted locally and on GitHub. `docs/roadmap` and `feat/bm25-index` are also fully merged and still exist; delete them too when convenient. |
| 3 | Turn on branch protection for `main`: require both pytest checks | done | PRs #30, #32 and #33 all merged within seconds of creation, before CI finished. That is how #33 merged a stale ref and shipped a broken model id. This is the control that prevents a repeat. |
| 4 | Tag `v0.3-requirements` and `v0.5-design` | next | **Decided: bump, then tag once.** 0.4 described a file that had since changed twice (item 12's `LLMClient` line, item 13's section 6), so tagging it would have published a version number that matched nothing. The line now reads 0.5 and items 6 and 13 are in. Tag `v0.5-design` on the commit that merges them. The same applies to the requirements document: items 5 and 7 changed FR-04 and the pinned-handbook line after `v0.2-requirements` was tagged, so it is bumped to 0.3 and needs `v0.3-requirements` on the same commit. |

## Phase 1: correct the documents (small, and they are wrong today)

These four are corrections of statements that are plainly inaccurate, not a
rewrite. Each is minutes, not hours.

| # | Item | Status | The problem |
| --- | --- | --- | --- |
| 5 | FR-04: require citations for **successful** answers | open | As written it demands a citation in *every* answer, which contradicts FR-06 and FR-12, both of which mandate a `not found` reply with no citations. The code already violates FR-04 as worded. |
| 6 | `docs/02-design.md` section 4.7: make the heading match the body | done | The heading says keyword search "filters BEFORE ranking"; the body says "score all chunks, hide disallowed, then take top 20". Those are opposites. A reader following the heading filters first, which shifts corpus statistics and breaks ranking. `tests/test_retrieval_score_contracts.py` exists to catch exactly that bug, so the document currently instructs the reader to introduce a bug the suite then fails on. |
| 7 | Resolve the pinned-handbook assumption in requirements section 7 | open | It still reads "to be pinned at download time". It was pinned at `2c77a1f5b8c8a80cb7b5151ff11cfad84f98bfbb`. |
| 8 | Complete the traceability matrix to all 20 IDs, with code and test paths | done (this PR) | Section 8 covers 12 of 20. FR-01, FR-02, FR-07, FR-08, FR-09, NFR-05, NFR-06 and NFR-07 have no verification row at all; FR-08 and FR-09 appear only as the means of verifying others. |

## Phase 2: iteration 3, the API

Two small code changes come before FastAPI because the API depends on the
signatures they change.

| # | Item | Status | Note |
| --- | --- | --- | --- |
| 9 | `check_reply`: an empty or refusal answer must return not found, whatever citations came with it | done (`240163b`) | **Fail-open bug in merged code.** `{"answer": "", "citations": ["a#001"]}` returns `found=True`, so the CLI prints a blank line and a citation under it. `{"answer": "insufficient context", ...}` with a citation is reported as a real answer, even though `insufficient context` is the exact refusal string our own prompt asks for. Everything else in this layer fails closed; this path does not. Breaks FR-06, and FR-12 once the API exists. |
| 10 | One total deadline under 8 seconds, retries included | done | `groq.Groq` defaults `max_retries` to 2 and we never set it, so a stalled request is 3 attempts of 20 seconds: a 60-second worst case against an 8-second p95 target (NFR-01). Set `max_retries` and a timeout whose product fits the budget. |
| 11 | Sanitize `chunk.title` in `build_prompt` | done (`14bbaed`) | Chunk *text* has `DOCUMENTS_END` stripped; the title is inserted raw. Titles come from our own manifest, so the risk is low, but the asymmetry is real and the fix is three lines. |
| 12 | `GroqClient.generate` returns text **and** token counts | done (`c476b5d`) | It currently returns `content or ""` and discards `completion.usage`. Without usage, FR-08's token count and NFR-04's cost figure cannot be produced at all. This changes the `LLMClient` protocol, `answer_question` and both fakes, so it belongs before the API, not after. |
| 13 | Write the API contracts into `docs/02-design.md` section 6 | done | Request and response shape, and the behaviour for expired tokens, invalid signatures, empty questions, provider outages and an unavailable index. Decide these before writing the endpoint, not during. |
| 14 | FastAPI `POST /ask`, `POST /auth/login`, `GET /health` | done (`6487411`) | The API verifies signed, expiring role tokens. Blocked and missing requests have identical replies, invalid and expired tokens share a 401, and provider or index failures return 503. Query logging remains item 15. |
| 15 | Query logging | done (`0c5ed6b`) | The API queues permitted retrieval metadata, citations, latency and token counts for asynchronous writing. Content is opt-in, roles are sanitized and truncated, and daily rotation keeps seven backups. |
| 16 | Measure real end-to-end p95 latency, then set the client timeout from it | open | Item 10 brought the worst case inside the budget: 2 attempts of 4 seconds against NFR-01's 8. Those numbers are still chosen, not measured, and they spend the entire query budget on the model call with nothing left for retrieval. Measure, then set `DEFAULT_TIMEOUT` and `DEFAULT_MAX_RETRIES` from the measurement. |

## Phase 3: close the recorded gaps

| # | Item | Status | Note |
| --- | --- | --- | --- |
| 17 | Write the `tests/test_known_gaps*.py` gaps into `docs/known-limits.md` | done (`9e3ed82`) | All 27 strict `xfail` records are now written up, with three undecided policies filed separately. Item 18 decided those. |
| 18 | Decide the four gaps that encode undecided design | built | **All four raise.** A checksum mismatch, a symlink out of its department, an invalid `--db` file, and a malformed manifest header. One principle settles all four: this project fails closed, and each of them currently fails open or fails with an uncaught traceback. The counter-argument for the manifest header, that a zero-row manifest may be legitimately empty, loses because `ingest` returning `0` already says that. Implementing each removes its `xfail` marker. The first three: the checksum mismatch in `ingest` (`f71ff92`), and in `088d46d` the malformed manifest header and the unreadable `--db` file. The manifest header now fails before any row is read, so a malformed manifest cannot change the store at all; the column names it checks against live once, as `MANIFEST_COLUMNS`, because the reader and writer each held their own copy and a disagreement between them would have read a well-formed manifest as an empty one. The unreadable database is caught both at open time and at query time, because SQLite validates lazily: a file with an intact header but damaged pages opens without complaint and fails only when a page is read. `088d46d` made `ingest()` raise on a malformed manifest but left `_ingest` printing that refusal as a traceback, so `9e2878a` gave the command the same treatment `ask` already had: a missing manifest is checked before the store opens, and our own messages are printed for the faults `ingest()` names while the SQLite driver's are not. The symlink escape is closed too: ingestion refuses a page reached through any link below the data folder. `tests/test_linked_pages.py` proves it with folder junctions, which Windows allows without extra rights, so it also runs on Abdul's machine. |
| 19 | Collapse the duplicated path/department tests | later | The same rule is asserted in four files. |
| 20 | `ChunkStore.delete_document` and per-document updates by checksum | done (`f71ff92`) | `delete_document` landed in PR #44. Ingestion verifies each page against its manifest checksum, skips pages whose checksum and department are unchanged, and atomically replaces changed pages. If changed content has no chunks, old chunks are deleted. |

## Phase 4: the rest of the build

| # | Item | Status | Requirement |
| --- | --- | --- | --- |
| 21 | PDF ingestion (text-based), with page numbers | later | FR-01, NFR-05. Start with `pypdf`; evaluate Docling only if tables and layout turn out to matter. |
| 22 | Section-heading and page citations | later | FR-04 asks for "document title and section or page"; we emit title and chunk id. Needs `section` on the chunk record and `page` on PDF chunks. |
| 23 | ChromaDB behind a `VectorStore` interface, plus Sentence Transformers embeddings | later | Department filter applies *within* the vector search (Chroma `where`), which is different mechanics from BM25's score-then-mask. Say so wherever both are described. |
| 24 | Hybrid retrieval: RRF over BM25 and vector results | later | design 3.2 |
| 25 | Cross-encoder reranker and the "not found" threshold | later | Design rule 6: the threshold reads the reranker score, or best vector similarity when the reranker is off, and **never** the fused RRF score. Define the behaviour when the score equals the threshold, when the reranker fails, and when no vector candidate exists. |
| 26 | Evaluation set in `eval/`, 30 questions, plus Ragas faithfulness and retrieval metrics | later | FR-09, NFR-02. Keep access-control checks deterministic in pytest; a model-based judge cannot establish that authorization is correct. Compare BM25 alone, vector alone, hybrid, and hybrid with reranking. |
| 27 | Streamlit chat interface | later | FR-07 |
| 28 | Docker, and time a clean setup against the 30-minute target | later | NFR-06 |
| 29 | Secret scanning in CI | done (`ea80a90`) | Gitleaks runs on every pull request and every branch push, and fails the build on a detection. NFR-07 had no verification method at all before this; it now has one, which gives item 8's traceability matrix a real row to cite. |
| 30 | Chunking: merge chunks under 20 words | done (`03e2627`) | Measured on the 190 manifest pages: 3,879 chunks fell to 3,359, median words rose from 77 to 93, and chunks under 20 words went from 571 to 0. Two consequences. Merging changes previously logged citation keys, so although `replace_document` keeps the store consistent, a `chunk_id` logged before this change may no longer resolve to its original content. And merging overshoots `max_words` by up to 19 words, measured at 306 against a 300 limit, taking chunks over 300 words from 111 to 119; re-splitting to fix that would recreate the short chunk the merge just removed, so the overshoot is accepted. |
| 31 | `check_reply`: a code fence must not cause a false refusal | done (`90f6af9`) | **False-refusal bug in merged code**, the inverse of row 9 and just as serious: a valid, correctly cited answer was reported as `not found`. `_strip_code_fence` required the opening fence to be the reply's first line and the closing fence to be its last, so a model that wrote `Here is the answer:` first, or `Hope that helps!` after the block, left a fence in the text and the JSON parse failed. Now the opening fence is found wherever it is, the block ends at the next fence rather than the last line, and only the first block is read. An unclosed fence around a complete object is still accepted, because if `json.loads` succeeds the object arrived whole and refusing it would be the same false refusal; a truncated object still fails to parse and still returns `not found`. This bug was recorded in no roadmap row and no known-limits entry before this one, which is why it survived five merged PRs. |
| 32 | Query log: a transient write failure must not be permanent | done (`a3e9551`) | **Availability bug in merged code.** `QueryLogger._failed` was set by the writer thread on any write error and cleared only in the constructor, so one disk blip ended the process's ability to answer anything: `record` raised for every later request and the API turned that into `503`. Worse than unreset, it was **unresettable by construction** — `_failed` guards the only path that enqueues an event, so no write could reach the handler, so none could succeed, so nothing could have cleared it even had a reset existed. Recovery therefore cannot depend on a later event arriving; the writer now retains the failed event, retries it on an interval, and clears the flag on a write that actually succeeded. The fail-closed policy is deliberate and unchanged: an answer that cannot be logged is still not served, because these logs are the record of who was shown which document. Two further faults fell out of it. The failed event used to be discarded, losing the one record of a query refused *because* it could not be logged; it is now retried and kept. And `close()` joined the writer without a bound, so a writer wedged on a dead disk hung shutdown on the main thread; it is now bounded and closes the handler only once the writer has stopped, since closing it under a live writer would race the next emit. |
| 33 | `/health` reports `ok` after the database is deleted | done (this PR) | `get_index()` is `@lru_cache(maxsize=1)`, so the first success is cached for the process's life and `/health` can never observe degradation afterwards. Reproduced: delete the `.db` file from disk and health still answers `200 {"status": "ok"}`. A health check that cannot fail is worse than none, because an orchestrator will never restart on it and the endpoint reads as a guarantee it does not give. Found in the same audit as row 32 and recorded here rather than left in a conversation, which is what row 31 cost. Fixed by giving health its own read-only read of the store on every request, bypassing the cache. Two things the work turned up: probing through `ChunkStore` would have **created** an empty database at the deleted path, because its constructor runs `CREATE TABLE IF NOT EXISTS`, hiding the loss for good; and an existence check alone calls a corrupt file healthy, since SQLite validates lazily. `/ask` keeps serving from the warm index, which is deliberate and now tested: those answers are still correct and still access-filtered, and what a lost store costs is the ability to restart or update, which is what health now reports. |

## Open questions for Abdul

1. ~~The GitHub repository reports **private**, while `AGENTS.md` section 1 says public.~~ Resolved 19 Dec 2026: the repository is **public**. This is also why branch protection (item 3) was free to turn on, and why item 29 mattered.
2. Is the public demo mandatory for this release? It appears in scope with no acceptance criterion of its own.
3. A side-by-side LangChain build, measured against this implementation, was raised as a portfolio artifact for after iteration 3. Worth doing, or not?

## Decisions already made (do not reopen without a reason)

- The pipeline stays plain Python. Focused libraries are welcome where each solves one problem; a pipeline framework is not. The three rules that define this project (score-then-mask-then-top-k, stripping citation IDs the model was never given, and blocked being indistinguishable from missing) are custom work inside any framework, so adopting one means writing subclasses for exactly the parts that matter. LangGraph is reconsidered only if retrieval becomes a stateful branching loop with checkpointing, and the `LLMClient` protocol makes that swap one class.
- The model is `openai/gpt-oss-120b`. The model id is configuration, not design. After changing it, run one live `ask --answer` query: no offline test can catch a wrong id, because the suite makes no network calls.
| 34 | `/health` can report `ok` over a permanently stale index | done (this PR) | The service now follows the chunk store (FR-15, `src/retrieval/live_index.py`). It checks the database file on every question and rebuilds in the background when it changed. If it cannot confirm its copy for 50 seconds it stops answering, because the copy may hold a page that has since been withdrawn. |
| 35 | `build_prompt`: the closing document marker can be reconstructed | open | Found while completing item 8. The marker is stripped from chunk text and title by a single-pass exact-case `str.replace`, so a nested tag leaves a second real marker in the prompt and a differently-cased tag passes through untouched. Both measured, both recorded in `docs/known-limits.md` under Generation. It cannot breach access control, which is enforced before retrieval, so an escaped block reaches only chunks the role already had. Fix is to strip repeatedly until the text stops changing and to match case-insensitively, with a test per input. |
