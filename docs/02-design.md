# Design Document: Enterprise RAG Assistant

**Author:** Abdul Samad | **Version:** 0.5 (draft) | **Depends on:** `01-requirements.md` v0.3

---

## 1. Design Goals

Derived from the requirements. Every design decision below serves one of these:

| Goal                                                     | Comes from           |
| -------------------------------------------------------- | -------------------- |
| Answers come only from documents the user's role may see | FR-05, NFR-03        |
| Every answer is traceable to a source                    | FR-04                |
| The system says "not found" instead of guessing          | FR-06                |
| Quality and safety can be measured repeatedly            | FR-08, FR-09, NFR-02 |
| Components can be replaced later (database, LLM)         | Maintainability      |

## 2. Architecture Overview

```
                    ┌────────────────────────────┐
                    │  Streamlit UI (thin client)│
                    │  login form + chat box     │
                    └─────────────┬──────────────┘
                                  │  HTTPS + Bearer token
                    ┌─────────────▼──────────────┐
                    │        FastAPI backend     │
                    │  auth middleware (role     │
                    │  comes from the token only)│
                    └─────────────┬──────────────┘
                                  │
        ┌─────────────────────────▼─────────────────────────┐
        │                    RAG pipeline                   │
        │  access filter → hybrid search → rerank →         │
        │  threshold check → LLM → citations                │
        └───────┬──────────────────┬──────────────┬─────────┘
                │                  │              │
        ┌───────▼──────┐   ┌───────▼─────┐  ┌─────▼──────┐
        │ VectorStore  │   │ Keyword     │  │ LLM client │
        │ (ChromaDB)   │   │ index (BM25)│  │ (Groq)     │
        └───────▲──────┘   └──────▲──────┘  └────────────┘
                │                 │
        ┌───────┴─────────────────┴──────┐        ┌──────────────┐
        │ Chunk store (single source of  │        │ Query log    │
        │ truth: all chunks + metadata)  │        │ (async)      │
        └───────▲────────────────────────┘        └──────────────┘
                │
        Ingestion CLI: documents → parse → chunk → tag → embed
```

## 3. Data Flows

### 3.1 Ingestion (run from the command line)

```
Documents (.md / .pdf)
   ↓ parse text
   ↓ split into chunks at headings (with size limit)
   ↓ attach metadata (department, title, section/page, checksum)
   ↓ save every chunk to the CHUNK STORE        ← single source of truth
   ↓ build vector index (ChromaDB) from the chunk store
   ↓ build keyword index (BM25) from the same chunk store
```

Both indexes are **derived** from the chunk store, never edited separately. Updates are **per document, not a full rebuild**:

1. Compare each file's checksum and the version of the chunking rules (`CHUNKING_VERSION` in `src/ingestion/chunking.py`) with the chunk store. Only new or changed files are re-parsed and re-embedded. After an update that changes the version, `ingest` must run once: it chunks every page again.
2. For a changed or deleted document, delete its chunks by `document_id` from the chunk store and the vector index, then add the new chunks.
3. The keyword index (BM25) cannot be edited in place, so it is rebuilt from the chunk store after each ingestion run. This takes seconds because it needs no embeddings. The expensive step (embedding) is always incremental.

At startup the system compares chunk counts and checksums across the three places and **refuses to start** if they disagree.

Ingestion may run while the API is serving (FR-15). The API checks the database file on every question. When it changed, the API rebuilds the keyword index in the background and swaps it in whole. If it cannot confirm for 50 seconds that its copy is current, `/ask` returns 503, because an old copy may hold a page that has since been withdrawn.

The service starts only when it is ready. Before it accepts traffic it checks the sign-in settings and the model key, and builds the index once. If a setting is wrong, or the database is missing, damaged or empty, it stops and names the setting, never its value.

Each stored chunk keeps the department it was ingested with, so a changed path rule makes old labels wrong. If any stored label disagrees with the current rules, the service does not start until the documents are ingested again. If a wrong label arrives while it is running, that document is hidden from every role and the others stay available. To change the path rules, follow the order in [Data Sources](data-sources.md#change-the-access-rules-later): stop the service, change the file, rebuild the manifest, ingest, start.

Each answer uses the ten best permitted chunks (`TOP_K` in `src/retrieval/settings.py`).

**Implementation note (iteration 1):** `chunk_document` stores the `title:` from a page's front matter as separate metadata and drops the rest of the block from the chunk text. BM25 searches the title together with the text of every chunk of the page. Other fields, such as `description:`, are not searchable. A page without a `title:` takes its first main heading (`# `), and without one its file name. For `index.md`, `_index.md` and `README.md` that is the name of the folder.

### 3.2 Question answering

```
1. Request arrives with a token → backend reads the ROLE from the token
2. Role → allowed departments (from one config table)
3. Vector search  (top 20) ┐  both restricted to allowed departments
   Keyword search (top 20) ┘  BEFORE ranking, not after (see 4.7)
4. Merge the two lists (reciprocal rank fusion) → keep the best 10
5. Reranker re-scores those 10 → keep the top 5
6. Is the best score above the threshold? (reranker score; best vector
   similarity if the reranker is switched off, see 4.9)
      NO  → return "not found" (the LLM is never called)
      YES → continue
7. LLM gets: instructions + the 5 chunks (each with an ID) + the question.
   It may also reply "insufficient context" (second safety net, see 4.3)
8. LLM returns the answer + the chunk IDs it used
9. Citation check (see 4.8): invalid IDs removed; if no valid citation
   remains → "not found"
10. Log asynchronously (after the response is sent)
```

## 4. Key Design Decisions

### 4.1 Access control happens before the LLM

The department filter is applied **inside both searches**. A chunk the role may not see is never retrieved, so it can never reach the LLM or the user. We do not rely on prompt instructions like "do not reveal Finance data", because prompts can be bypassed.

### 4.2 The role comes from the server, not the browser

The UI sends a login request; the backend checks credentials and returns a signed token containing the role. Every later request carries that token. The UI never sends "I am HR" as a plain value, because anyone could change it. The UI contains **no** permission logic. Tokens expire after 30 minutes, which limits how long a user whose access was removed could keep using the system.

### 4.3 "Not found" is decided in two layers

Vector search always returns *something*, even for an unrelated question. So "zero results" almost never happens. We use two layers instead:

1. **Reranker threshold (permissive).** If the best reranker score is below the threshold, we stop before calling the LLM. The threshold is set low on purpose, so it only catches clearly unrelated questions.
2. **LLM safety net.** The prompt tells the LLM to reply "insufficient context" when the chunks do not contain the answer. This catches the borderline cases without us tuning a harsh number.

The threshold is calibrated on the test set, and we report **both** error rates: false refusals (answerable question refused) and false answers (unanswerable question answered). We do not assume one number fits every question length; the evaluation will show whether it does. If long questions are refused too often, we adjust then, with data.

### 4.4 Blocked and missing look identical

If a user asks about a document their role cannot see, the reply is the same "not found" message as for a document that does not exist. A different message would reveal that the restricted document exists.

### 4.5 Swappable components

The database and the LLM sit behind small interfaces:

```
VectorStore:  add_chunks(...)  search(query, departments, k)  delete_document(id)
LLMClient:    generate(prompt) → Completion(text, prompt_tokens, completion_tokens)
```

ChromaDB and Groq are the first implementations. Moving to `pgvector` or Qdrant, or from Groq to Claude, means writing one new class and changing one config line.

`Completion` carries what the call cost as well as what it said, because FR-08 logs the token count and NFR-04 reports a cost per query, and neither can be produced from the reply text alone. A count the provider does not report is `None`, never `0`: "nobody measured this" and "this call was free" are different facts, and only one of them may be added up. A provider that reports no usage at all is still a working provider, so a missing count is never an error.

The interface is what this design fixes; which model a provider is asked for is configuration. `src/generation/groq_client.py` holds it in `DEFAULT_MODEL`, so a model that is withdrawn or renamed is a one-line change. A wrong model id cannot be caught by the test suite, because the suite makes no network calls: the provider answers `NotFoundError` only on a live request, so a model change needs one real call to confirm.

### 4.6 Retrieved text is data, not instructions

Chunks are placed in the prompt inside a clearly marked "documents" section, and the system instruction says to treat them as reference material only. After generation, the system checks that every citation points to a chunk that was actually retrieved (FR-10).

### 4.7 Keyword search ranks BEFORE filtering, then masks

A keyword index scores every chunk. If we took the global top 20 and then removed chunks the user may not see, an Engineer asking a broad question could lose all 20 slots to Finance chunks and get nothing back. So the order is fixed:

```
score all chunks → hide chunks outside the allowed departments → take top 20
```

At our size (a few thousand chunks) this is fast. The vector search reaches the same result by a different mechanism: ChromaDB's metadata filter applies *within* the search rather than after scoring, so there is no separate masking step there. This ordering is covered by a dedicated test (an Engineer asking a Finance-flavoured question must still get Engineering results, and never Finance ones).

This section's heading read "filters BEFORE ranking" until version 0.5, which is the opposite of the three lines above it. Filtering first would change which chunks contribute to the corpus statistics BM25 ranks by, so the same query would score differently for two roles and ranking would depend on who asked. `tests/test_retrieval_score_contracts.py` exists to catch exactly that, so the old heading instructed a reader to write a bug the suite then fails on.

### 4.8 What happens when a citation is invalid

The LLM returns chunk IDs, not free text. The system checks each ID against the chunks that were actually given to the LLM:

```
All IDs valid            → return answer + citations
Some IDs invalid         → remove those IDs, keep the valid ones, log the event
No valid ID remains      → return "not found" (we do not show an answer with no source)
```

We do not re-prompt the LLM, to keep cost and latency predictable. Whether the remaining answer is really supported by the chunks is measured offline by the faithfulness score in the evaluation (NFR-02).

### 4.9 Pipeline stages are configurable

Every stage takes a list of scored chunks and returns a list of scored chunks. A config file chooses:

| Setting               | Options                                   |
| --------------------- | ----------------------------------------- |
| Retrieval mode        | vector only, or hybrid (vector + keyword) |
| Reranker              | on or off                                 |
| Candidate counts      | how many chunks each stage keeps          |
| "Not found" threshold | one value**per configuration**      |

The "not found" check must use a score that means something on its own: the reranker score when the reranker is on, otherwise the best vector similarity. (Fused rank scores from RRF only order the candidates, so they are never used for this check.) Because the score type changes with the configuration, each configuration has its own calibrated threshold, stored next to it in the config.

This also gives us the evaluation experiments for free: vector-only, then hybrid, then hybrid plus reranker, by changing config and nothing else. The fusion method is a swappable function. The default is RRF, because keyword and vector scores are on different scales, and the reranker re-scores the candidates afterwards. We try other fusion methods only if the evaluation shows missed answers at that step.

Per-client configuration files are possible later. Multi-tenant hosting is not part of v1.

### 4.10 Logging and privacy

By default the query log stores only: role, chunk IDs, scores, latency, and token count. The question and answer text are stored only when content logging is switched on. It is on while developing and off by default for any client deployment. Log files are excluded from Git, and a retention period is documented in the README. Automatic masking of personal data is a v2 item (section 11).

## 5. Data Model

Every chunk carries:

| Field          | Example                     | Purpose                               |
| -------------- | --------------------------- | ------------------------------------- |
| chunk_id       | `time-off-004`            | Unique ID, used in logs and citations |
| document_id    | `time-off`                | Which document it came from           |
| title          | `Time Off Policy`         | Shown in citations                    |
| department     | `People`                  | Used by the access filter             |
| section / page | `Requesting leave` / 4    | Shown in citations                    |
| source_path    | `data/people/time-off.md` | Traceability                          |
| checksum       | `a8f5f1...`               | Detects changed documents             |
| text           | `...`                     | The content itself                    |

**Access rule lives in one place:** a config table maps role → allowed departments (from Requirements section 3). Each customer supplies this table and the path rules in one file (FR-25); without a file, the demo tables apply. Chunks store only their department. We deliberately do not store an "allowed roles" list on every chunk, because then there would be two places to keep consistent.

## 6. API Design

| Endpoint             | Purpose                                                    | Auth           |
| -------------------- | ---------------------------------------------------------- | -------------- |
| `POST /auth/login` | Check credentials, return a token                          | None           |
| `POST /auth/logout` | End this token                                            | Token required |
| `GET /auth/oidc/start` | Begin company sign-in (6.3)                            | None           |
| `GET /auth/oidc/callback` | The provider sends the browser back here (6.3)      | Signed cookie  |
| `POST /auth/ticket` | Exchange a one-time ticket for a token (6.3)              | Ticket         |
| `POST /ask`        | Body:`{question}`. Returns answer, citations, sources, found flag | Token required |
| `GET /health/live` | Whether the process is running. Reads nothing, so use it to decide on a restart | None |
| `GET /health/ready` | Whether questions can be answered: the index and the database are both usable. Use it to decide whether to send traffic | None |
| `GET /health` | The same as `/health/ready` | None |

Ingestion and evaluation are command-line scripts, not API endpoints, so there is no remote way to change documents.

### 6.1 Request and response shapes

`POST /ask` takes one field and returns four:

```
request   {"question": "how do I request leave?"}
response  {"answer": "...", "citations": ["people/leave.pdf#012"],
           "sources": [{"id": "people/leave.pdf#012", "title": "leave", "section": null, "page": 4}],
           "found": true}
```

`sources` lists the same chunks as `citations`, in the same order. Its titles, sections and page numbers come from our own chunks after the citation check, never from the model. A PDF has a `page`, and Markdown has a `section`: the heading the text stands under. A chunk made of several short sections names the one with most of its words. A value that does not exist is `null`.

The role is **not** in the request and **not** echoed in the response. It is read from the verified token (design rule 2), so a client cannot name its own role, and repeating it in the reply would invite a client to trust that value instead of the token.

Token counts are **not** in the response either. They exist for the query log (FR-08) and the cost figure (NFR-04), both of which are ours, not the caller's. A client that could read its own token count could measure the size of the retrieved context, which says something about what was retrieved even when the answer says nothing.

`POST /auth/login` returns `{"token": "..."}`. `POST /auth/logout` returns 204 with no body. The health checks return a status only.

A question waits seconds for the model, so each one runs in a thread of its own. `LIMIT_QUESTIONS_AT_ONCE` bounds how many run together. Sign-in and the readiness check use the shared threads, which questions cannot fill (NFR-14).

### 6.2 Status codes, and what each one may not reveal

| Situation | Status | Body |
| --- | --- | --- |
| Answer found | 200 | `found: true`, answer, citations, sources |
| Documents do not answer the question | 200 | `found: false`, generic text, `citations: []`, `sources: []` |
| The role may not see the only relevant document | 200 | **byte-identical to the row above** |
| Token expired | 401 | one generic message |
| Token logged out, or issued before the last restart | 401 | **byte-identical to the row above** |
| Token signature invalid, or malformed | 401 | **byte-identical to the row above** |
| Question empty, whitespace or over 2,000 characters | 422 | which field was wrong |
| Body over 64 KB | 413 | `"request too large"` |
| Local accounts are switched off | 403 | the same for every name |
| Ticket unknown, used or older than 60 seconds | 401 | one generic message |
| Company sign-in is not configured | 404 | `"company sign-in is not configured"` |
| Ten failed sign-ins for one name in 15 minutes | 429 | the same for a real and an unknown name |
| Sixteen sign-ins already in progress | 429 | identical to the row above, with `Retry-After: 1` |
| Usage limit reached (questions per minute, questions at once, or tokens per day) | 429 | one message for all of them, and a `Retry-After` header |
| Provider failed, timed out, or exhausted its retries | 503 | `"service unavailable"` |
| Chunk store lost while running | 503 | identical to the row above |

Three of these rows are the design, not formatting, and each exists because the obvious alternative leaks something.

**Blocked is indistinguishable from missing** (FR-12, design rule 4). Returning 403 for a document the role may not see would confirm that the document exists and that it is restricted — which is the fact the access control is there to withhold. An attacker who can tell "no such document" from "not for you" can map the corpus by asking questions. The two replies must match to the byte, which means the same text, the same `found` value, and the same absent `citations`, not merely the same status code.

**An invalid signature is indistinguishable from an expired token.** Distinguishing them tells a forger whether their signature was structurally accepted and only the clock rejected it, which is a free oracle for anyone probing the token format. One message covers both: the caller's remedy is the same either way — log in again.

**A provider outage is 503, never `found: false`.** An outage and "the documents do not answer this" are different facts about the world, and collapsing them would report a system failure as a confident negative answer. The CLI already gets this right: `src/cli.py` exits 1 on a provider failure and never prints "not found" for it. The API regressing that would be worse than the CLI never having had it, because a 200 is cached, retried, and believed.

An empty question is a 422 rather than a 400 because it is a validation failure on a named field, and nothing about it is sensitive: the caller may be told exactly what was wrong.

### 6.3 What the endpoint does not do

No re-prompting after an invalid citation (design rule 7), no partial responses, and no endpoint that returns a chunk by id. The last one matters: an endpoint that fetches one chunk, even an authorized one, turns the access filter from a property of retrieval into a property of one handler, and every future handler then has to re-implement it correctly.

### 6.3 Company sign-in (FR-16)

Employees sign in at their own company's identity provider, using the OpenID Connect authorization code flow with PKCE. The service never sees their password.

```
browser -> GET /auth/oidc/start     sets a signed cookie, redirects to the provider
        -> provider                 the user signs in there
        -> GET /auth/oidc/callback  checks cookie and state, swaps the code for an ID token,
                                    checks the ID token, turns groups into one role
        -> UI with a one-time ticket (60 seconds, usable once)
UI      -> POST /auth/ticket        returns our own 30-minute token
```

- **The cookie holds the state, nonce and PKCE verifier**, signed by us and valid for 10 minutes. Nothing is stored on the server before sign-in, so a flood of started sign-ins cannot fill memory. A callback without the matching cookie is refused, so nobody can finish a sign-in that another browser started.
- **The ID token is checked in full:** signature by a key the provider publishes (RS256 or ES256 only), exact issuer, our client ID as the only audience, expiry, and nonce.
- **Groups become one role through an ordered list** in the configuration. The first group in the list that the user belongs to decides. A user in no listed group is refused; there is no default role.
- **A missing group list is a refusal, not an empty list.** Microsoft Entra leaves the groups out when a user has more than 200. The claim that holds the groups is configurable, so a customer can use Entra app roles instead, which Microsoft recommends.
- **The user is told only that sign-in failed.** The audit log records the reason.
- **Local accounts are off by default** and exist for development and emergencies. `API_LOCAL_ACCOUNTS=1` switches them on.
- **A company user's ID starts with `oidc:`** in tokens and logs, so nobody becomes the local account with the same name.
- **A failed sign-in returns to the UI** with `?error=sign_in_failed` or `?error=sign_in_unavailable`.
- **A mistake in any sign-in setting lets nobody in,** instead of quietly leaving only the other way to sign in.
- **Settings:** `OIDC_ISSUER`, `OIDC_CLIENT_ID`, `OIDC_CLIENT_SECRET`, `OIDC_REDIRECT_URI`, `OIDC_GROUP_ROLES` (a JSON list such as `[{"group": "...", "role": "hr"}]`) and `OIDC_UI_URL`. Optional: `OIDC_GROUPS_CLAIM` and `OIDC_USER_CLAIM`.
- **Access removed at the provider ends within 30 minutes**, when our token expires. No refresh token is requested.

## 7. Evaluation and Logging Design

- **Query log** (FR-08): role, retrieved chunk IDs and scores, final chunk IDs, latency, token count. Question and answer text are included only when content logging is on (see 4.10). Written asynchronously so it does not slow the answer.
- **Audit log** (FR-18): the same file also records every sign-in attempt, and each record carries the user ID, a request ID and the outcome. The request ID is returned in the `X-Request-ID` header. Each record holds a hash of the one before it, so `python -m src.cli verify-log` detects a changed or missing line. This shows tampering but does not prevent it. The full protection is a copy in the customer's monitoring system.
- **Passwords** (NFR-08): When local accounts are switched on, `API_USERS_JSON` maps each username to a `password_hash` and a `role`. `python -m src.cli hash-password` asks for a password and prints its Argon2id hash. Each check uses 19 MiB on purpose, so at most four run at once.
- **What the audit log leaves out:** a name that is not configured, because it may be a password typed into the wrong field, and removed citations that are not shaped like a chunk ID, because the model could put document text there. Both are still counted.
- **Evaluation runner** (FR-09): reads `eval/questions.csv`, calls the system as each test role, and scores the results. Because LLM-based scoring makes many calls, the runner limits how many run at once and retries with increasing delays when the provider returns a rate-limit error. Results are cached so a crashed run can resume.
- **Baseline comparison:** we measure vector-only search first, then hybrid, then hybrid plus reranker. These before/after numbers are the main portfolio evidence.

## 8. Decision Log (technology choices and known risks)

| Component      | Choice                   | Reason                                         | Known risk                                                                                       | Mitigation                                                                                                                                                              |
| -------------- | ------------------------ | ---------------------------------------------- | ------------------------------------------------------------------------------------------------ | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Vector DB      | ChromaDB                 | Already known; supports metadata filters       | Embedded mode is weak under many concurrent users and can lock if several worker processes write | v1 runs a single API worker; ingestion runs offline, never while serving; engine sits behind the`VectorStore` interface; migration path to pgvector/Qdrant documented |
| Keyword search | BM25                     | Catches exact terms that meaning search misses | Two indexes can fall out of sync, and a stale keyword index could leak restricted text           | Single chunk store, both indexes rebuilt from it, department filter applied in both, startup consistency check                                                          |
| Reranker       | Small cross-encoder, CPU | Measurable quality gain                        | Adds roughly 150-400 ms per query (estimate, to be measured)                                     | Candidate cap of 10 (configurable); measured against the 8-second target; skip step if it exceeds a timeout                                                             |
| LLM            | Groq, free tier          | Free, fast, already used                       | Rate limits can crash evaluation runs                                                            | Concurrency cap, retry with backoff, result caching; LLM behind an interface                                                                                            |
| UI             | Streamlit                | Fast to build                                  | Re-runs the script on every action; session state is fragile                                     | UI holds only the token; all permission checks are in the backend                                                                                                       |
| Embeddings     | Local bge-small          | Free; no data leaves the machine               | Lower quality than large hosted models                                                           | Measured in evaluation; replaceable                                                                                                                                     |

## 9. Planned Project Structure

```
src/
  api/          FastAPI app, auth, routes
  ingestion/    parsing, chunking, tagging, index building
  retrieval/    vector store interface, BM25, fusion, reranker
  generation/   LLM interface, prompt building, citation check
  core/         config (role→department table), logging, models
tests/
eval/           questions.csv, runner, results
docs/
```

## 10. Requirements Coverage

| Requirement   | Where it is addressed               |
| ------------- | ----------------------------------- |
| FR-01, FR-02  | 3.1 Ingestion, section 5            |
| FR-03, FR-04  | 3.2 steps 7-8                       |
| FR-05, NFR-03 | 4.1, 4.2                            |
| FR-06         | 3.2 step 6, 4.3, 4.4                |
| FR-07         | Section 6                           |
| FR-08, FR-09  | Section 7                           |
| FR-10         | 4.6                                 |
| FR-25         | 3.1 Ingestion, section 5            |
| NFR-01        | Reranker cap and timeout, section 8 |
| NFR-04        | Token count in the log              |
| NFR-06        | Docker (Phase 4)                    |

## 11. Known Limitations and Version 2 Roadmap

These are real enterprise needs that this version deliberately does not build. Each is documented so a client conversation can address it honestly.

| Limitation in v1                                                                                | Why it is acceptable now                                                 | Version 2 direction                                                                  |
| ----------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------ | ------------------------------------------------------------------------------------ |
| Access is by department only (no per-project or per-person grants)                              | Matches the 4 simulated roles; keeps the access rule in one table        | Replace`department` with a list of access groups on each chunk                     |
| Disabling a user or changing a role or password needs a service restart, which signs everyone out | Users are read from configuration at startup, and live tokens are remembered in memory | Check entitlements against the company identity system (SSO/AD) on every request |
| Documents are updated by an offline ingestion script, and the service is restarted to load them | Document set is static for the demo                                      | Background ingestion worker with a job queue, and an incremental update path         |
| Single API worker                                                                               | Avoids embedded-database write locks                                     | Move to pgvector or Qdrant, then scale workers                                       |
| No re-check of answer grounding at request time                                                 | Faithfulness is measured offline                                         | Optional second-pass verification for high-risk clients                              |
| No automatic masking of personal data in logs                                                   | Demo data is public; content logging is off by default for clients       | Redaction step before logs are written, plus encryption and a retention schedule     |
| One configuration for the whole deployment                                                      | Enough to run the evaluation experiments                                 | Per-client configuration and a pipeline engine that composes stages from that config |
