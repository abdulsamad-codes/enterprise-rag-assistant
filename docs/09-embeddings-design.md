# Search by meaning: design

**Status:** design approved; pull requests 1 to 5 of section 9 are built. It is off by default. | **Covers:** FR-03, FR-05, NFR-13, NFR-15; roadmap items 23 and 24

## 1. Goal and evidence

BM25 finds pages that share words with the question. An embedding model turns text into numbers that stand for its meaning, so it can also find a page that uses other words. We add one beside BM25.

We tried this on 24 December 2026 with 84 answerable questions of our own: 64 in English and 4 each in Urdu, Arabic, French, Spanish and Chinese. The numbers show how many had their full answer in the first ten results.

| Documents | BM25 (today) | BM25 + embeddings | Embeddings alone |
| --- | --- | --- | --- |
| Small, 10 pages (40 questions, mean of two draws) | 36.5 | 38 | 36.5 |
| Medium, 229 pages | 70 | 71 | 61 |
| Large, 1,551 pages | 58 | 68 | 59 |

**The gain is for large document sets.** On the medium set it is one question: 6 gained and 5 lost. On the large set 12 were gained and 2 lost. Lost on medium: the tool that pages people on call, the release managers' schedule, account escalation with the daily restore check, who attends the E-Group offsite, and the next step after a support interview. Lost on large: that same interview question, and how Fulfillment divides its time.

**The reranker waits because of speed.** With embeddings and 20 results to read it reached 78 and 74, but took 2.8 to 3.0 seconds at p95 for one user. NFR-13 allows 0.25.

## 2. How a search works

```
question -> BM25: score all, hide other departments, first 20 ---+
         -> vector: keep permitted rows only, compare, first 20 -+-> merge by rank (RRF) -> first k
```

`HybridIndex` in `src/retrieval/hybrid.py` has the same method as `BM25Index`: `search(question, departments, k) -> [(chunk_id, score)]`, best first, ties by chunk ID, with the same errors. `QuestionService` can take either, so the API and the commands stay the same. Each list gives `max(20, k)` results, and the RRF constant is 60, as in the trial.

Four effects of switching it on:

- **"Not found":** the vector search always returns something, so a question that shares no word with any page now reaches the model. The model's own refusal and the citation check still apply. A similarity limit needs more questions first, and it must never read the RRF score (design rule 6).
- **Privacy:** such a question is therefore also sent to the model provider, together with the closest pages the person may read. Today it never leaves the server. Customers must know this before switching embeddings on.
- **A question without words,** such as "?!", finds nothing today. It then gets the closest pages, like any other question.
- **Query log:** the logged score becomes the RRF score, at most 0.033, and cannot be compared with BM25 scores.

## 3. Access

Both searches apply the department filter before ranking. BM25 keeps today's order: score, hide, then cut. The vector search keeps each department's rows apart and reads only the permitted ones, so hidden rows are never compared. In the trial, 496 vector results were the same as with a store that never held the hidden pages.

Tests that prove it, in `tests/test_hybrid_access.py`:

- `test_search_never_returns_a_disallowed_department`
- `test_hidden_chunks_take_no_place`: with k = 1 and the best match hidden, the permitted chunk is returned.
- `test_hidden_vectors_are_never_compared`: spoiled values in hidden rows change nothing.
- `test_vector_results_match_a_store_without_the_hidden_pages`
- `test_a_blocked_and_a_missing_page_take_the_same_path`: through the API, questions about a hidden page and about a page that does not exist both reach the model, with permitted pages only. If it finds no answer, status and body are identical (design rule 4).
- `test_a_relabelled_page_leaves_both_searches_while_serving` and `test_unknown_department_is_an_error`

`tests/test_hybrid.py` compares the search with a slow and simple method, for random pages, departments and questions. The access check in `eval/run_evaluation.py` runs with embeddings on.

## 4. Storage and updates

**We do not need ChromaDB. The vectors go into the SQLite chunk store.**

- **Speed:** comparing a question with 40,000 vectors in memory took about 10 ms (median). The file grows by about 100 MB.
- **Safety:** ChromaDB would keep a second copy of the department labels. In one database, a page, its label and its vectors are deleted in one transaction.
- **Dependencies:** ChromaDB 1.5.9, the newest, needs 28 packages directly. OSV lists four advisories without a fixed version, two of them critical. We did not check which of them affect its embedded mode.

We would look again for several servers or far more than 40,000 chunks.

`chunks` gets a `vector` column and `documents` gets `vector_version`. Both are added only when embeddings are on. `vector_version` joins the model's SHA-256 with our own number, which we raise when the text given to the model or its length limit changes. That text is the page's title and the chunk's own words, the same as for BM25.

`ingest` works in two steps:

1. **Text, as today.** Changed pages are replaced and removed pages deleted. Replacing a page also removes its vectors, so a withdrawn text never waits for the model.
2. **Vectors.** Every page whose `vector_version` is missing or different gets new vectors, saved in groups of 20 pages so the service does not reload after each page. An interrupted run loses at most the work on one group, and the next run does the rest. The database is not locked while the model works. If another program changes a page in that time, the run stops with the page's name instead of saving wrong vectors.

One edited page renews only its own vectors. A new `CHUNKING_VERSION` renews all chunks and vectors. A new model or text rule renews all vectors and keeps the chunks.

Vectors of two versions are never compared. The service does not start if any page lacks a current vector, and asks for `ingest`. If that happens while it runs, those pages are found by BM25 only until step 2 finishes, and the service writes their number, without names, to its own output each time it changes. `LiveIndex` reads chunks and vectors in one transaction and swaps both in together.

## 5. Switching it on

`EMBEDDINGS_ENABLED` is `1` for on, and `0`, empty or unset for off. Any other value stops the program. `EMBEDDINGS_MODEL_DIR` names the folder with the model. The service, the commands and the evaluation read both in one place.

**Off is the default and works exactly as today:** the same index class, results and database columns. The new packages are not imported and need not be installed.

## 6. The model file

[Granite Embedding 97M Multilingual R2](https://huggingface.co/ibm-granite/granite-embedding-97m-multilingual-r2) by IBM, Apache-2.0, revision `d0638e6c9b1f30388df3fd3187951b547c422883`:

| File | Size | SHA-256 |
| --- | --- | --- |
| `onnx/model_quint8_avx2.onnx` | 98.2 MB | `a6022dd8220ea6f6595562a1328ee216f4a94faa55362f2f4747c80f1e78772e` |
| `tokenizer.json` | 25.3 MB | `4f2842d568e2724370aec203652a42ac783c7937f8347a1a2cc7506d71f1582f` |

Whoever installs the product downloads or copies both once. The program never downloads them. Both hashes are fixed in our code. Each file is read once, checked, and loaded from the same bytes, so it cannot be swapped in between.

- **Missing or wrong file:** the service and `ingest` stop and name the setting and the file. They never continue with BM25 alone: nobody would notice the weaker search. `ingest` checks first, before it opens the database. Withdrawn pages are then still served, and its message says so.
- **Failure during a question:** the person gets the existing "service unavailable" reply.

**The model runs on the customer's server, and this step sends no text anywhere.** The answer step still sends the question and the chosen passages to the model provider, now also when no word matches (section 2). ONNX Runtime needs care: its [privacy page](https://github.com/microsoft/onnxruntime/blob/v1.32.0/docs/Privacy.md) says official builds send usage events to Microsoft unless `ORT_DISABLE_TELEMETRY=1` is set before it starts. Our code sets this before the import, which a test checks. We also watch the network once on each system.

## 7. New packages

Checked on PyPI and OSV on 24 December 2026. All have files for Python 3.12 on Windows and Linux (x86-64), and OSV lists no advisory for these versions.

| Package | Licence | Windows / Linux download |
| --- | --- | --- |
| onnxruntime 1.32.0 | MIT | 16.7 / 27.8 MB |
| numpy 2.5.5 | BSD-3-Clause and others, all permissive | 12.6 / 15.7 MB |
| tokenizers 1.0.0 | Apache-2.0 | 1.8 / 2.0 MB |
| protobuf 7.37.1 and flatbuffers 26.12.11, for onnxruntime | BSD-3-Clause; Apache-2.0 | 0.5 / 0.4 MB; under 0.1 MB |

- **Linux:** needs glibc 2.28 or newer, so not Alpine.
- **tokenizers:** we use 1.0.0. The newer 1.0.1 split all test texts, including Urdu and Arabic, in the same way and was not clearly faster.
- **packaging:** ONNX Runtime also needs it. `requirements.txt` already has it.
- **Left out:** tokenizers also asks for `huggingface-hub`, a download client. The trial ran without it. The five go into `requirements-embeddings.txt`, installed with `--no-deps --require-hashes` and covered by the daily audit. `pip check` will report the missing package, which is accepted.

## 8. Cost

Measured on a development laptop on mains power (Ryzen 5 7430U, 6 cores) with 40,000 chunks. Other programs were open.

| | BM25 | With embeddings | Limit |
| --- | --- | --- | --- |
| Search p95, 1 user | 0.02–0.08 s | 0.06–0.11 s | 0.25 s |
| Search p95, 10 users | 0.12–0.14 s | 0.29–0.37 s | 1 s |
| Peak memory of the search process | 0.2 GB | 0.7 GB | none |
| Start | 3–8 s | about 2–3 s more (parts added up) | 30 s |

An update takes this much longer (medians of two runs): 0.4–1.2 s for 1 changed page (3.6 s at most), 2.4–3.8 s for 5 and 14–17 s for 20. The first run over 22,292 chunks took about 25 minutes, mostly on battery.

**Still to measure on a server:** all of the above; ten users sending the longest allowed question, also in Chinese; memory while the index is rebuilt; `ingest` running while people ask; processors other than x86-64 with AVX2.

## 9. Pull requests, in order

Tests use a small fake model, so CI never downloads the real one. The few that need the real files are skipped without them. The Linux job installs the packages of section 7, so the access tests run there. The Windows job does not, which shows that the program works without them.

| PR | Content | Its tests |
| --- | --- | --- |
| 1 | Vector columns in `ChunkStore` | A replaced or deleted page loses its vectors; older databases open; nothing is added when off |
| 2 | Package list, file check and the model class | Missing or damaged file stops; telemetry is off before the import; real model ranks IBM's examples correctly |
| 3 | Second step of `ingest` | One edited page updates only itself; a new model or chunking version updates all; an interrupted run continues |
| 4 | Vector search, RRF and `HybridIndex` | Section 3; same results as a slow reference; many threads get the same answers as one |
| 5 | Setting, `LiveIndex`, other docs | Off equals today; blocked and missing pages behave the same; a wrong value or outdated vectors stop the start; a failed question gives 503 |
| 6 | Evaluation off and on, server measurements | No leak in the access check; the results decide who should switch it on |
