# Design Document: Thalven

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
                    │  Chat page in React (thin) │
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
        │  search with access filter → LLM → citation check │
        └───────┬──────────────────┬──────────────┬─────────┘
                │                  │              │
        ┌───────▼──────┐   ┌───────▼─────┐  ┌─────▼──────┐
        │ Vector search│   │ Keyword     │  │ LLM client │
        │ (planned)    │   │ index (BM25)│  │ (Groq)     │
        └───────▲──────┘   └──────▲──────┘  └────────────┘
                │                 │
        ┌───────┴─────────────────┴──────┐        ┌──────────────┐
        │ Chunk store (single source of  │        │ Query log    │
        │ truth: all chunks + metadata)  │        │ (async)      │
        └───────▲────────────────────────┘        └──────────────┘
                │
        Ingestion CLI: documents → parse → chunk → tag
```

**Partly built:** the chat page. The service delivers it, and people can sign in, ask questions and read the sources. Urdu texts are not built. The vector search is built. It finds pages by meaning, runs beside BM25 and is off by default. Its design is in [Search by meaning](09-embeddings-design.md).

## 3. Data Flows

### 3.1 Ingestion (run from the command line)

```
Documents (.md / .pdf)
   ↓ parse text
   ↓ drop pictures stored as text (Markdown)
   ↓ split into chunks at headings (with size limits in words and bytes)
   ↓ attach metadata (department, title, section/page, checksum)
   ↓ save every chunk to the CHUNK STORE        ← single source of truth
   ↓ build keyword index (BM25) from the chunk store
```

The index is **derived** from the chunk store, never edited separately. Updates are **per document, not a full rebuild**:

1. Compare each file's checksum and the version of the chunking rules (`CHUNKING_VERSION` in `src/ingestion/chunking.py`) with the chunk store. Only new or changed files are parsed and chunked again. After an update that changes the version, `ingest` must run once: it chunks every page again.
2. First take away access: delete the pages that left the manifest or moved to another department. This stays, even if the run then fails.
3. Read, check and chunk every changed page, then replace all of them in one transaction. If a page fails, nothing is replaced and the previous texts stay in service (FR-24).
4. After each ingestion run, the service compares the chunk store with its copy in memory and reads only the changed chunks again. The result is a new keyword index (BM25) that answers exactly like one built from all the chunks.

If two runs overlap, the one that started last wins. Each run takes a number from the database before it reads the manifest, and changes no page once a newer run has started. An older manifest can therefore not bring back a page that was withdrawn.

With embeddings on, the vectors are stored in the same database, next to their chunks. `ingest` has a second step that makes vectors only for pages that need them, and the service **refuses to start** if a page has no current vector. See [section 4 of the embeddings design](09-embeddings-design.md#4-storage-and-updates).

Ingestion may run while the API is serving (FR-15). The API checks the database file on every question. When it changed, the API makes a new keyword index in the background and swaps it in whole, so no question sees half of a change. If it cannot confirm for 50 seconds that its copy is current, a question waits up to 8 seconds for the new copy. After that `/ask` returns 503, because an old copy may hold a page that has since been withdrawn. The loading goes on without that question.

The whole index is built again when more than 10% of the chunks changed, when embeddings are on, and when an update fails. After each update the service checks that the index holds exactly the stored chunks with their departments. If not, it counts as failed.

The service starts only when it is ready. Before it accepts traffic it checks the sign-in settings and the model key, and builds the index once. If a setting is wrong, or the database is missing, damaged or empty, it stops and names the setting, never its value.

Each stored chunk keeps the department it was ingested with, so a changed path rule makes old labels wrong. If any stored label disagrees with the current rules, the service does not start until the documents are ingested again. If a wrong label arrives while it is running, that document is hidden from every role and the others stay available. The service then writes the number of hidden documents, without names, to its own output, and again whenever it changes. The `ask` command hides it too. `ingest` first deletes every stored page whose label differs from the manifest, so its old readers lose it even if the run then fails. To change the path rules, follow the order in [Data Sources](data-sources.md#change-the-access-rules-later): stop the service, change the file, rebuild the manifest, ingest, start.

Each answer uses the ten best permitted chunks (`TOP_K` in `src/retrieval/settings.py`).

**Implementation note (iteration 1):** `chunk_document` stores the `title:` from a page's front matter as separate metadata and drops the rest of the block from the chunk text. BM25 searches the title together with the text of every chunk of the page. Other fields, such as `description:`, are not searchable. A page without a `title:` takes its first main heading (`# `), and without one its file name. For `index.md`, `_index.md` and `README.md` that is the name of the folder.

### 3.2 Question answering

```
1. Request arrives with a token → backend reads the ROLE from the token
2. Role → allowed departments (from one config table)
3. Keyword search: score every chunk, hide the other departments,
   keep the best 10 (see 4.7)
4. Does any permitted chunk share a word with the question?
      NO  → return "not found" (the LLM is never called)
      YES → continue
5. LLM gets: instructions + those chunks (each with an ID) + the question.
   It may also say that they do not answer it (second safety net, see 4.3)
6. LLM returns whether it could answer + the answer + the chunk IDs it used
7. Citation check (see 4.8): invalid IDs removed; if no valid citation
   remains → "not found"
8. Log asynchronously (after the response is sent)
```

**With embeddings on (off by default):** in step 3 a vector search over the permitted chunks runs as well. Each search gives its best 20, the two lists are merged by rank (reciprocal rank fusion), and the best 10 go on. The vector search always finds something, so step 4 then almost never stops a question. A reranker and a score threshold may follow later (see 4.3 and section 8).

## 4. Key Design Decisions

### 4.1 Access control happens before the LLM

The department filter is applied **inside the search**, and in both searches when the vector search is on. A chunk the role may not see is never retrieved, so it can never reach the LLM or the user. We do not rely on prompt instructions like "do not reveal Finance data", because prompts can be bypassed.

### 4.2 The role comes from the server, not the browser

The UI sends a login request; the backend checks credentials and returns a signed token containing the role. Every later request carries that token. The UI never sends "I am HR" as a plain value, because anyone could change it. The UI contains **no** permission logic. Tokens expire after 30 minutes, which limits how long a user whose access was removed could keep using the system.

### 4.3 "Not found" is decided in two layers

1. **No match.** If no permitted chunk shares a word with the question, we stop before calling the LLM.
2. **LLM safety net.** The LLM says in a field of its own, `answered`, whether the chunks contain the answer. Only a plain `true` counts; `false`, a missing field or any other value is "not found". No sentence is recognised, so a refusal works in every language. This catches the borderline cases without us tuning a harsh number.

**With embeddings on,** the first layer almost never applies, because a vector search always returns *something*, even for an unrelated question. The second layer and the citation check then decide.

**Later: a score threshold.** It would stop clearly unrelated questions before the LLM is called. It reads the reranker score, or the best vector similarity without a reranker, and never the fused rank score, which only orders the candidates. BM25 scores did not separate answerable from unanswerable questions in our trial, so there is no threshold today. When there is one, it is calibrated on the test set, and we report **both** error rates: false refusals (answerable question refused) and false answers (unanswerable question answered). We do not assume one number fits every question length; the evaluation will show whether it does. If long questions are refused too often, we adjust then, with data.

### 4.4 Blocked and missing look identical

If a user asks about a document their role cannot see, the reply is the same "not found" message as for a document that does not exist. A different message would reveal that the restricted document exists.

### 4.5 Swappable components

The search and the LLM sit behind small interfaces:

```
Search:       search(question, departments, k) → [(chunk_id, score)]
LLMClient:    generate(prompt) → Completion(text, prompt_tokens, completion_tokens, finished)
```

`BM25Index` is the search today. `HybridIndex` has the same `search` method and adds the vectors. The model comes from Groq, Anthropic or OpenAI, chosen by settings. Moving to another search or a further provider means writing one new class.

`Completion` carries what the call cost as well as what it said, because FR-08 logs the token count and NFR-04 reports a cost per query, and neither can be produced from the reply text alone. A count the provider does not report is `None`, never `0`: "nobody measured this" and "this call was free" are different facts, and only one of them may be added up. A provider that reports no usage at all is still a working provider, so a missing count is never an error.

The model replies with one JSON object, and `check_reply` reads it:

```
{"answered": true, "answer": "...", "citations": ["chunk id"]}
{"answered": false, "answer": "", "citations": []}
```

Some rules hold for every provider, so they are outside the provider's own class, in `src/generation/provider.py`, in `src/generation/provider_client.py` and in `Completion`:

- **An unfinished reply is a failure.** A reply that was cut off, filtered or empty raises `UnfinishedReply`. It is never "not found", because nobody learned anything about the documents. It was paid for, so its tokens are logged and counted. A provider's class must pass `finished=False` when the provider says so.
- **Only `MODEL_ADDRESS` changes the address.** Without it, the provider's own address from the code is used. It must use `https`, except on this machine. Settings that a provider's library reads by itself, such as `GROQ_BASE_URL`, are ignored, because nobody would expect them to send the key and the documents to another server. For the same reason, a redirect is never followed: it is reported as a failure. Headers from a library's own setting, such as `OPENAI_CUSTOM_HEADERS`, are ignored too. `only_as_checked()` does this for every provider.
- **No debug messages from the library.** They hold the whole prompt, so `GROQ_LOG=debug`, `ANTHROPIC_LOG=debug` and `OPENAI_LOG=debug` have no effect (4.10). Anthropic's library can also copy requests into a tracing system, and that is switched off.
- **A reply has a maximum length**, 3,000 tokens (`MAX_REPLY_TOKENS`). A reply that reaches it was cut off, so it is an unfinished reply: "service unavailable", counted, and not asked again.

One call ends after 8 seconds, retries included, and one attempt may use all of it. A provider sends nothing until the answer is complete, so a shorter limit would cut off answers that still fit. Only a call that fails quickly is tried a second time.

**The provider is a setting** (FR-23), read once at startup by `src/generation/model_client.py`:

```
MODEL_PROVIDER, MODEL_NAME, MODEL_ADDRESS -> model_client() -> GroqClient, AnthropicClient or OpenAIClient
                                                               (each a small ProviderClient)
```

- **A wrong choice stops the start.** An unknown provider is never replaced by Groq, because that would send documents to a company the customer did not choose. Only the key of the chosen provider is read, and only its package is loaded.
- **`ProviderClient` holds what must not differ:** the time limit, safe errors and closing. The class of one provider only writes the request and reads the reply.
- **`MODEL_NAME` has a default only for Groq,** `DEFAULT_MODEL` in `src/generation/groq_client.py`. Price, speed and data storage differ between models, so the customer chooses knowingly.
- **Anthropic and OpenAI enforce the form of the reply.** They get `REPLY_SCHEMA`, which stands beside `check_reply`. Groq gets the form only in the prompt, as before.
- **They are asked to think little** (`low`), because thinking uses up the 8 seconds and the 3,000 tokens. A model that does not know this setting refuses the request.
- **OpenAI is asked not to store the request** (`store: false`), and is called through its Responses API. A self-hosted model needs a server with the same API.
- **Their packages are optional,** in `requirements-providers.txt`.

The tests make no live call. They cannot notice a wrong model name, or a model that refuses a setting: only the provider can answer that. After a change of model, ask one real question.

What each provider keeps and what has not been tried is in [Settings](settings.md#the-model).

### 4.6 Retrieved text is data, not instructions

Chunks are placed in the prompt inside a clearly marked "documents" section, and the system instruction says to treat them as reference material only. After generation, the system checks that every citation points to a chunk that was actually retrieved (FR-10).

**Hidden characters are removed** from passages, titles and the question before they reach the model (`src/core/passage.py`): the Unicode tag block, controls that reverse text, variation selectors and characters without width. A person who checks a page cannot see them, but a model can read them. The marks that Urdu, Persian and emoji need stay: U+200C, U+200D, U+200E, U+200F and U+061C. A chunk ID is never changed, because citations are compared with it exactly; hidden characters in it are shown to the model as codes.

**The size of a prompt is limited**, so one huge page cannot break every question that finds it. One passage with its ID and title may take 12,000 bytes and the whole prompt 36,000. The first limit is in `src/core/passage.py`, together with the code that writes and measures a passage. `ingest` uses the same code to cut a page, so a passage that is loaded can also be sent. Bytes are counted, because a token is never smaller than a byte in any language. Passages over their own limit are left out first, then the lowest-ranked ones until the prompt fits. A passage is sent whole or not at all. One that was left out cannot be cited, and the query log names it in `left_out`. If nothing fits, the answer is "not found", the model is not called and nothing is charged.

**The answer is asked for in the language of the question.** The rule stands after the question and is the same for every question, because guessing the language would go wrong for Roman Urdu. "Not found" stays one fixed English text, so a blocked and a missing page cannot be told apart. A chat page can translate it by the field `found`, with one sentence for both.

**An answer is made safe to show** before anybody gets it, and so are the titles and section names in `sources`. Hidden and control characters are removed. After that only spaces are added, so that no link, picture or HTML tag is left: `![x](address)` becomes `![x] (address)`. A picture would load without a click, and its address could carry the question to a stranger. Refusing such an answer instead would let one hostile page block every question that finds it, and would lose honest answers that hold a link.

### 4.7 Keyword search ranks BEFORE filtering, then masks

A keyword index scores every chunk. If we took the best 20 of all chunks and then removed chunks the user may not see, an Engineer asking a broad question could lose all 20 places to Finance chunks and get nothing back. So the order is fixed:

```
score all chunks → hide chunks outside the allowed departments → take the best
```

The vector search reaches the same result in another order: it removes the rows of other departments first and compares only the rest. That is safe there, because a similarity depends on the question and one chunk, never on the other chunks. The BM25 order is covered by a dedicated test (an Engineer asking a Finance-flavoured question must still get Engineering results, and never Finance ones).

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

| Setting | Today | Planned |
| --- | --- | --- |
| Search | BM25, or BM25 + embeddings, chosen by `EMBEDDINGS_ENABLED` (off by default) | the same |
| Results given to the LLM | 10 (`TOP_K`) | the same |
| Reranker | none | later, once it is fast enough (section 8) |
| "Not found" threshold | none | later, one value **per configuration**, because the kind of score changes with it |

The evaluation can then compare the configurations by changing a setting and nothing else. The two lists are merged by rank (RRF), because keyword and vector scores are on different scales.

Per-client configuration files are possible later. Multi-tenant hosting is not part of v1.

### 4.10 Logging and privacy

By default the query log stores only: role, chunk IDs (found, left out for their size, and cited), scores, latency, and token count. The question and answer text are stored only when content logging is switched on. It is on while developing and off by default for any client deployment. Log files are excluded from Git, and a retention period is documented in the README. Automatic masking of personal data is a v2 item (section 11).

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

With embeddings on, each chunk also gets a `vector`, and each document a `vector_version` that shows which model made its vectors. With embeddings off, neither column exists.

**Access rule lives in one place:** a config table maps role → allowed departments (from Requirements section 3). Each customer supplies this table and the path rules in one file (FR-25). The demo tables apply only when somebody chooses them with `ACCESS_CONFIG_PATH=demo`. Without that setting nothing starts. Chunks store only their department. We deliberately do not store an "allowed roles" list on every chunk, because then there would be two places to keep consistent.

## 6. API Design

| Endpoint             | Purpose                                                    | Auth           |
| -------------------- | ---------------------------------------------------------- | -------------- |
| `GET /` and the page's own files | The chat page, only when `PAGE_DIR` names its folder (6.5) | None |
| `GET /auth/ways` | Which ways to sign in are switched on, for the chat page     | None           |
| `POST /auth/login` | Check credentials, return a token or set the page's cookie (6.4) | None     |
| `GET /auth/me` | Who is signed in, with which role and until when               | Token required |
| `POST /auth/logout` | End this token                                            | Token required |
| `GET /auth/oidc/start` | Begin company sign-in (6.3)                            | None           |
| `GET /auth/oidc/callback` | The provider sends the browser back here (6.3)      | Signed cookie  |
| `POST /auth/ticket` | Exchange a one-time ticket for a token or the page's cookie (6.3, 6.4) | Ticket         |
| `POST /admin/end-access` | End all sign-ins of one person (6.6)                | Administrator's key |
| `POST /ask`        | Body:`{question}`. Returns answer, citations, sources, found flag | Token required |
| `GET /health/live` | Whether the process is running. Reads nothing, so use it to decide on a restart | None |
| `GET /health/ready` | Whether questions can be answered: the index, the database and the audit log are all usable. Use it to decide whether to send traffic | None |
| `GET /health` | The same as `/health/ready` | None |

Ingestion and evaluation are command-line scripts, not API endpoints, so there is no remote way to change documents.

### 6.1 Request and response shapes

`POST /ask` takes one field and returns four:

```
request   {"question": "how do I request leave?"}
response  {"answer": "...", "citations": ["people/leave.pdf#012"],
           "sources": [{"id": "people/leave.pdf#012", "title": "leave", "section": null, "page": 4,
                       "text": "Send the form to your manager..."}],
           "found": true}
```

`sources` lists the same chunks as `citations`, in the same order. Its titles, sections, page numbers and texts come from our own chunks after the citation check, never from the model. A PDF has a `page`, and Markdown has a `section`: the heading the text stands under. A chunk made of several short sections names the one with most of its words. A value that does not exist is `null`.

`text` is the whole passage, so a person can check the answer against it. It is one the search found for this role and the answer cites, so it opens no new way to a document. Passages that were found but not cited are not sent. The text is made safe like the answer: no active link, picture or HTML tag.

The role is **not** in the request and **not** echoed in the response. It is read from the verified token (design rule 2), so a client cannot name its own role, and repeating it in the reply would invite a client to trust that value instead of the token.

Token counts are **not** in the response either. They exist for the query log (FR-08) and the cost figure (NFR-04), both of which are ours, not the caller's. A client that could read its own token count could measure the size of the retrieved context, which says something about what was retrieved even when the answer says nothing.

`POST /auth/login` returns `{"token": "..."}` to a program. The chat page gets a cookie instead (6.4). `POST /auth/logout` returns 204 with no body. The health checks return a status only.

A question waits seconds for the model, so each one runs in a thread of its own. `LIMIT_QUESTIONS_AT_ONCE` bounds how many run together. The readiness check uses the shared threads, which questions and sign-ins cannot fill (NFR-14).

**Signing in waits in a line.** Sixteen password sign-ins and sixteen steps of company sign-ins can be in progress at the same time. Anyone after that waits for a place, and nobody who waits holds a thread.

- **Two lines.** Password sign-in and company sign-in each have their own places, line and threads, so a flood of false passwords does not keep company users out, or the reverse.
- **Two settings, applied to each line separately.** `LIMIT_SIGN_INS_WAITING` (500) is how many people may wait, and `LIMIT_SIGN_IN_WAIT_SECONDS` (10) is for how long. So up to 1,000 people can wait in total. After that, a person is refused as in section 6.2.
- **A company user may wait twice:** once before going to the provider, and once when coming back.
- **Attempts are counted when a person gets a place,** so being turned away uses up none of the ten. A name with no attempts left is refused before it joins the line, and its waiting tries count too, so one guesser cannot fill the line with one name.
- **Someone who closes the connection leaves the line,** and their password is not checked.
- **The line does not stop a flood.** Someone who sends false sign-ins with many names can fill a line, and real users of that line are then refused. The proxy in front of the service must limit requests per address.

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
| Body not complete within `LIMIT_REQUEST_BODY_SECONDS` (10) | 408 | `"request took too long"`, and the connection is closed |
| Local accounts are switched off | 403 | the same for every name |
| Ticket unknown, used or older than 60 seconds | 401 | one generic message |
| Company sign-in is not configured | 404 | `"company sign-in is not configured"` |
| Ten failed sign-ins for one name in 15 minutes | 429 | the same for a real and an unknown name |
| Password sign-in: the line is full, or the wait was too long | 429 | the same body as the row above, with `Retry-After: 1` |
| Company sign-in: the line is full, or the wait was too long | 303 | back to the UI with `?error=sign_in_unavailable` |
| Usage limit reached (questions per minute, questions at once, or tokens per day) | 429 | one message for all of them, and a `Retry-After` header |
| Provider failed, timed out, exhausted its retries, or sent an unfinished reply | 503 | `"service unavailable"` |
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
UI      -> POST /auth/ticket        puts our own 30-minute token into a cookie (6.4)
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
- **Access removed at the provider ends within 30 minutes**, when our token expires, or at once if an administrator ends it (6.6). No refresh token is requested.

### 6.4 Signing in on the chat page

The chat page sends the header `X-Thalven-Page: 1`. The service then puts the token into the cookie `__Host-thalven` instead of the reply, so the page never sees it and a reload does not sign the person out. The reply says who is signed in: `{"user", "role", "company", "expires"}`. `GET /auth/me` returns the same, and `GET /auth/ways` returns `{"password": true, "company": false}`.

- **The cookie is protected:** no script can read it, it is sent only over HTTPS, never when another website starts the request, and only to our own address.
- **The cookie alone is not enough.** The request must also carry the header. A browser lets another website add it only if we allow that, and we never do.
- **An `Authorization` header always wins.** If it is wrong, the request is refused and the cookie is not tried. Programs work as before.
- **The cookie ends with the token.** Signing out ends the token and removes the cookie.

### 6.5 Delivering the chat page

`PAGE_DIR` names the folder of the finished page. Without it, the service has no page.

- **Read once, at the start.** Only the files found then have an address, so a request cannot reach any other file.
- **A wrong folder stops the start.** The folder may hold `index.html`, and scripts, styles, typefaces and SVG pictures beside it or in `assets`. Anything else, such as a `.env` file or a link, is refused, because everything in the folder becomes public.
- **Strict rules for the browser** on every file: scripts, styles, typefaces and requests only from and to this service, nothing written into the page, and no other website may show the page in a frame.
- **Updates arrive.** The browser always asks for the first page again. It keeps files in `assets`, whose names change with their content.
- **The API comes first.** The page can never take over one of its addresses.

### 6.6 Ending a person's access

Example: Ali is fired at 10:00. Sara, an administrator, does this:

1. She closes his account at the company's provider. Otherwise he could simply sign in again.
2. She sends `POST /admin/end-access` with `{"user": "oidc:ali-7"}` and her key in the `Authorization: Bearer` header. The name is the one in the audit log: a company user starts with `oidc:`, a local account does not.
3. She gets `{"user": "oidc:ali-7", "tokens": 2, "tickets": 1}`: what still worked until then.

- **Everything he has ends at once:** tokens, the cookie of the chat page, which holds a token, and tickets that nobody used yet. A sign-in that began before 10:00 and finishes later gives nothing.
- **A company user can sign in again** if the provider still allows it, and gets the role that the provider's groups give now.
- **A local account stays closed until the next start,** because accounts are read only then. Remove it from `API_USERS_JSON` too, or it works again after the restart.
- **Each administrator has their own key,** so the log says who it was. `API_ADMIN_KEYS_JSON` holds only the hashes. Without it the address gives the same 404 as any wrong address.
- **A key counts only in the header, never in a cookie,** so another website cannot use an administrator's browser. A key is no sign-in, and a sign-in is no key.
- **There is no limit on attempts.** A key is 32 random bytes, so it cannot be guessed, and a limit would let anyone keep the administrators out.
- **The log** gets an `access_ended` event with the administrator, the person and both numbers. Access ends first: if the log then fails, the administrator gets 503, but the person is out.
- **A missing or wrong key gives 401** and is logged as a failed `sign_in` with the method `admin` and the reason `invalid_admin_key`. A flood of them writes only a few lines, like other failures without a known user.
- **Block `/admin` at the proxy** for everyone outside the administrators' network. A stolen key is then of no use from elsewhere.

## 7. Evaluation and Logging Design

- **Query log** (FR-08): role, retrieved chunk IDs and scores, final chunk IDs, latency, token count. Question and answer text are included only when content logging is on (see 4.10). A thread of its own writes the records, and a request waits at most 1.5 seconds for it. Together with the 8 seconds of the model that stays within the 10 seconds of NFR-01.
- **Audit log** (FR-18): the same file also records every sign-in attempt, and each record carries the user ID, a request ID and the outcome. The request ID is returned in the `X-Request-ID` header. Each record holds a hash of the one before it, so `python -m src.cli verify-log` detects a changed or missing line. It also reports an empty log or a missing newest file, and shows the time of the first and last record. A write that fails halfway is removed and tried again. A line that a crash cut short is removed at the next start, and a `log_repaired` record says how many bytes that were; `verify-log` counts these repairs. `verify-log` also prints a note with the time and hash of the newest record. Kept on another computer and given back with `--note`, it shows whether somebody rebuilt the chain or cut off the end since then. This shows tampering but does not prevent it. On Linux, only the account that runs the service can read the files. The full protection is a copy in the customer's monitoring system.
- **Stored before the reply:** a token or an answer leaves only when its record is on the disk. Example: Ali signs in at 10:00 and the server crashes a second later. The record is there, because Ali got the token only after it was stored. If the disk is not ready in time, Ali gets "unavailable" and no token.
- **Refused tokens:** a request with a missing, wrong, expired or ended token is recorded with that reason, and in a flood most are only counted. The caller always gets the same reply. The line names the user only for an ended token, because only our own signature proves a name. Example: Ali is fired at 10:00, and the line of 10:05 shows that Ali's old token was used again.
- **Passwords** (NFR-08): When local accounts are switched on, `API_USERS_JSON` maps each username to a `password_hash` and a `role`. `python -m src.cli hash-password` asks for a password and prints its Argon2id hash. Each check uses 19 MiB on purpose, so at most four run at once. Only undamaged hashes with exactly our settings are accepted, and the service does not start with any other. A damaged hash would give that user a different reply from an unknown name, and other settings would take a different amount of work, so both could show which names exist. If we raise the settings later, every local password needs a new hash.
- **Choosing a password:** `hash-password` asks for at least 15 characters and refuses passwords made only of common words with digits and signs, counting rows and short repeats. It demands no special kinds of characters. This happens only in the command, because a finished hash does not show how long its password was.
- **What the audit log leaves out:** a name that is not configured, because it may be a password typed into the wrong field, and removed citations that are not shaped like a chunk ID, because the model could put document text there. Both are still counted.
- **Evaluation runner** (FR-09): reads `eval/questions.csv`, calls the system as each test role, and scores the results. Because LLM-based scoring makes many calls, the runner limits how many run at once and retries with increasing delays when the provider returns a rate-limit error. Results are cached so a crashed run can resume.
- **Baseline comparison:** we measure BM25 first, then BM25 with embeddings, then with a reranker if one is added. These before/after numbers are the main portfolio evidence.

## 8. Decision Log (technology choices and known risks)

| Component      | Choice                   | Reason                                         | Known risk                                                                                       | Mitigation                                                                                                                                                              |
| -------------- | ------------------------ | ---------------------------------------------- | ------------------------------------------------------------------------------------------------ | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Vectors (off by default) | SQLite chunk store, compared in memory | One database: a page, its department and its vectors change together. Fast enough at 40,000 chunks | Every comparison reads all permitted vectors, so time and memory grow with the number of chunks | Measured in [the embeddings design](09-embeddings-design.md). Look again for several servers or far more than 40,000 chunks |
| Keyword search | BM25 | Catches exact terms that meaning search misses | A stale index could leak restricted text | Single chunk store, index rebuilt from it, department filter in the search, a copy that cannot be confirmed for 50 seconds is not used |
| Reranker (postponed) | Small cross-encoder, CPU | Measurable quality gain | Too slow today: 1.3 to 1.9 seconds at p95 for 10 results on a development laptop, where NFR-13 allows 0.25 | Try again on server hardware or with a faster model |
| LLM            | Groq, free tier          | Free, fast, already used                       | Rate limits can crash evaluation runs                                                            | Concurrency cap, retry with backoff, result caching; LLM behind an interface                                                                                            |
| UI (planned) | Web page in React, replacing the earlier choice of Streamlit | Full control over right-to-left Urdu, accessibility and safe display of answers | More code and more packages to keep safe | The page holds only the token; all permission checks are in the backend. Few packages, with locked versions |
| Embeddings (off by default) | Local Granite Embedding 97M Multilingual R2 | Free; no data leaves the machine for this step; many languages | A question that matches no word also reaches the LLM provider | Off by default; measured in the embeddings design; replaceable |

## 9. Planned Project Structure

```
src/
  api/          FastAPI app, auth, routes
  ingestion/    parsing, chunking, tagging, index building
  retrieval/    tokenizer, BM25, embeddings, merging both searches, live index
  generation/   LLM interface, prompt building, citation check
  core/         config (role→department table), logging, models
ui/             the chat page in React, with its own tests
tests/
eval/           questions.csv, runner, results
docs/
```

## 10. Requirements Coverage

| Requirement   | Where it is addressed               |
| ------------- | ----------------------------------- |
| FR-01, FR-02  | 3.1 Ingestion, section 5            |
| FR-03, FR-04  | 3.2 steps 5-6                       |
| FR-05, NFR-03 | 4.1, 4.2                            |
| FR-06         | 3.2 step 4, 4.3, 4.4                |
| FR-07         | Section 6                           |
| FR-08, FR-09  | Section 7                           |
| FR-10         | 4.6                                 |
| FR-23         | 4.5                                 |
| FR-25         | 3.1 Ingestion, section 5            |
| NFR-01        | One 8-second limit for the whole LLM call (`src/generation/provider_client.py`) |
| NFR-04        | Token count in the log              |
| NFR-06        | Docker (Phase 4)                    |

## 11. Known Limitations and Version 2 Roadmap

These are real enterprise needs that this version deliberately does not build. Each is documented so a client conversation can address it honestly.

| Limitation in v1                                                                                | Why it is acceptable now                                                 | Version 2 direction                                                                  |
| ----------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------ | ------------------------------------------------------------------------------------ |
| Access is by department only (no per-project or per-person grants)                              | Matches the 4 simulated roles; keeps the access rule in one table        | Replace`department` with a list of access groups on each chunk                     |
| Disabling a user or changing a role or password needs a service restart, which signs everyone out | Users are read from configuration at startup, and live tokens are remembered in memory | Check entitlements against the company identity system (SSO/AD) on every request |
| Documents are updated by an offline ingestion script, and the service is restarted to load them | Document set is static for the demo                                      | Background ingestion worker with a job queue, and an incremental update path         |
| Single API worker | Sign-in state, usage counts and the audit log's chain are kept in the memory of one process | Shared storage for that state, then more workers. A separate vector database only for several servers or far more chunks |
| No re-check of answer grounding at request time                                                 | Faithfulness is measured offline                                         | Optional second-pass verification for high-risk clients                              |
| No automatic masking of personal data in logs                                                   | Demo data is public; content logging is off by default for clients       | Redaction step before logs are written, plus encryption and a retention schedule     |
| One configuration for the whole deployment                                                      | Enough to run the evaluation experiments                                 | Per-client configuration and a pipeline engine that composes stages from that config |
