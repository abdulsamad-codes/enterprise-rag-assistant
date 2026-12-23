# Requirements Document: Enterprise RAG Assistant

**Author:** Abdul Samad | **Version:** 0.3 (draft) | **Status:** Requirements drafted with AI assistance; to be reviewed against course material (Software Requirements Engineering)

---

## 1. Problem Statement

Employees in large organizations keep policies, procedures, and team information in hundreds of separate documents. Finding a correct answer is slow, people often read outdated or wrong pages, and it is unclear which source is authoritative. Some documents are also sensitive and must only be visible to certain roles. Today, employees either search manually or interrupt colleagues, which wastes time and spreads inconsistent answers.

This project builds an assistant that answers employee questions in plain language, **only from approved company documents**, shows **where each answer came from**, and **respects who is allowed to see what**.

## 2. Scope

**In scope**

- Ingest company documents (Markdown and text-based PDF) from a local data folder
- Answer natural-language questions using only those documents
- Show citations (document and section/page) with every answer
- Role-based access: each user role sees answers only from its allowed departments
- Say "not found" instead of guessing when the documents do not contain the answer
- A REST API and a simple chat interface
- A repeatable evaluation of answer quality and access-control safety
- A deployed live demo

**Out of scope (v1)**

- Voice input/output, multi-language support, mobile app
- Fine-tuning or training models
- Editing or creating documents through the assistant
- Real-time sync with live company systems
- Enterprise login (SSO); v1 uses basic login with a signed token
- Multi-company (multi-tenant) support

## 3. User Roles

The demo company is "Acme Corp"; its documents come from the public GitLab Handbook (attribution in README). The role-to-department split below is a **simulated access layer** created for this project; the handbook itself is public.

| Role     | Can access                       | Cannot access                             |
| -------- | -------------------------------- | ----------------------------------------- |
| New Hire | Onboarding, General company info | People/HR internals, Finance, Engineering |
| HR       | People/HR, Onboarding, General   | Finance, Engineering                      |
| Finance  | Finance, Onboarding, General     | People/HR, Engineering                    |
| Engineer | Engineering, Onboarding, General | People/HR, Finance                        |

## 4. Functional Requirements

| ID | Requirement |
| --- | --- |
| FR-01 | The system shall ingest Markdown and text-based PDF files from a configured data folder. |
| FR-02 | The system shall tag every document with a department and source metadata at ingestion. |
| FR-03 | The system shall answer a natural-language question using only content retrieved from the documents. |
| FR-04 | The system shall include at least one citation (document title and section or page) in every successful answer. |
| FR-05 | The system shall retrieve only from documents the asking user's role is permitted to access. |
| FR-06 | The system shall reply that the answer was not found when retrieved evidence is insufficient, instead of guessing. |
| FR-07 | The system shall expose a REST API for asking questions and a simple chat interface. |
| FR-08 | The system shall log each query with role, retrieved chunk IDs, scores, latency, and token count. Question and answer text shall be stored only when content logging is switched on. |
| FR-09 | The system shall provide an evaluation script that runs the test question set and reports scores. |
| FR-10 | The system shall not follow instructions inside a user question or document that attempt to override access rules or system behavior. |
| FR-11 | The system shall authenticate users and determine their role from a signed token. |
| FR-12 | The system shall give the same "not found" reply for restricted and non-existent documents. |
| FR-13 | The system shall verify that every citation refers to a chunk supplied to the LLM, remove invalid citations, and return "not found" if none remain. |

## 5. Non-Functional Requirements
Targets are **initial and provisional**. They will be revised after the first baseline measurement.

| ID     | Requirement      | Target                                                                                                 |
| ------ | ---------------- | ------------------------------------------------------------------------------------------------------ |
| NFR-01 | Response time    | 95% of answers within 8 seconds                                                                        |
| NFR-02 | Answer quality   | Faithfulness (answer supported by sources) of at least 0.85; correct on at least 75% of test questions |
| NFR-03 | Access control   | 0 leaks across all access-control test questions                                                       |
| NFR-04 | Cost             | Average LLM cost of at most USD 0.02 per question                                                      |
| NFR-05 | Supported files  | Markdown, text-based PDF (scanned PDFs are a stretch goal)                                             |
| NFR-06 | Reproducibility  | Setup from README in under 30 minutes using Docker                                                     |
| NFR-07 | Security hygiene | No API keys or secrets committed to the repository                                                     |

## 6. Test Questions (acceptance set)

Stored in `eval/questions.csv`. Target: 30 questions with columns `id, role, question, expected_answer, source_doc, should_refuse`.

| Category                     | Count | Purpose                                    |
| ---------------------------- | ----- | ------------------------------------------ |
| Simple factual               | 12    | Basic retrieval and answer correctness     |
| Multi-section or table       | 6     | Retrieval across several chunks            |
| Access control (must refuse) | 6     | Proves role restrictions (NFR-03)          |
| Not in documents             | 6     | Proves the system says "not found" (FR-06) |

Questions and expected answers are written **from real handbook pages**, after the data is downloaded and a version is pinned.

## 7. Assumptions and Open Items

- No real client was interviewed; requirements are inferred from typical enterprise document-search problems. A real stakeholder interview is planned later for the case study.
- Role-to-department mapping is simulated.
- NFR targets are starting guesses, to be tuned after the first evaluation run.
- The GitLab Handbook is pinned to commit `2c77a1f5b8c8a80cb7b5151ff11cfad84f98bfbb`.

## 8. Traceability (requirement to how it will be verified)

Every requirement ID appears exactly once. Each row names the code that implements it and the test that holds it there, both verified against the repository rather than asserted: a path or test name here was read, not remembered. Where a requirement is only partly met, the row says which part is missing and which roadmap item carries it, because a matrix that reports coverage it does not have is worse than none.

"Met" means the requirement's mechanism is built and a test fails if it breaks. It does not mean the requirement's **target** has been measured; the provisional NFR targets in section 5 still need the first baseline run.

| ID | Implemented in | Verified by | State |
| --- | --- | --- | --- |
| FR-01 | `src/ingestion/ingest.py`, `src/ingestion/manifest.py` | `tests/test_ingest.py`, `tests/test_ingestion_contracts.py`, `tests/test_manifest.py` | Partly met. Markdown only: no PDF handling exists in `src/` or `tests/`. Roadmap item 21. |
| FR-02 | `src/ingestion/departments.py`, `src/ingestion/chunking.py` (`Chunk.document_id`, `.department`, `.title`), `src/core/chunk_store.py` | `tests/test_departments.py`, `tests/test_chunking.py`, `tests/test_chunk_store.py` | Met. |
| FR-03 | `src/generation/prompt.py` (the documents block), `src/generation/answer.py` | `tests/test_prompt.py::test_prompt_contains_every_chunk_text`, `::test_question_comes_after_the_documents`, `tests/test_answer.py` | Met as a mechanism: the model is given the retrieved chunks and nothing else. Whether its answers stay faithful to them is NFR-02, still unmeasured. |
| FR-04 | `src/generation/citations.py` | `tests/test_citations.py::test_an_answer_citing_nothing_is_not_found`, `::test_an_answer_with_no_valid_citation_left_is_not_found` | Partly met. Those two pin the contrapositive, so a successful answer must carry a citation. But a citation is a chunk ID (`source_path#000`), not the document title with a section or page this requirement asks for. Roadmap item 22. |
| FR-05 | `src/core/config.py` (`allowed_departments`), `src/retrieval/bm25.py` (`search` masks before top-k), `src/core/chunk_store.py` (`get_chunks` filters in SQL) | `tests/test_config.py`, `tests/test_bm25.py::test_search_never_returns_a_disallowed_department`, `tests/test_retrieval_contracts.py`, `tests/test_api.py::test_question_cannot_override_the_token_role` | Partly met. The filter works on the labels it is given, but those can be out of date: a document moved to a restricted department keeps its old, widely readable copy, and a running service keeps serving deleted documents. |
| FR-06 | `src/generation/citations.py` (`NOT_FOUND`), `src/api/app.py` (the no-matches path) | `tests/test_citations.py`, `tests/test_api.py::test_unanswered_query_logs_only_permitted_results` | Partly met. "Insufficient" currently means no permitted chunk matched, or no valid citation survived. The score threshold of design rule 6 does not exist, so a weak-but-nonzero match is still answered. Roadmap item 25. |
| FR-07 | `src/api/app.py`, `src/api/auth.py` | `tests/test_api.py`, `tests/test_api_auth.py` | Partly met. The REST API is built and tested; the chat interface is not. Roadmap item 27. |
| FR-08 | `src/core/query_log.py`, `src/api/app.py` (`record_query`) | `tests/test_query_log.py`, `tests/test_api.py::test_successful_query_logs_scores_citations_and_token_counts`, `::test_provider_failure_is_logged_without_fabricated_tokens` | Met. |
| FR-09 | `eval/benchmark_latency.py` | `tests/test_latency_benchmark.py` | Partly met. `eval/` holds a latency benchmark, not an evaluation script: there is no `eval/questions.csv` and nothing runs the section 6 question set or reports scores. Roadmap item 26. |
| FR-10 | `src/generation/prompt.py` (question placed after the documents block; the closing marker stripped from chunk text and title), `src/api/app.py` (role comes from the token, never the request body) | `tests/test_prompt.py::test_question_comes_after_the_documents`, `::test_chunk_text_cannot_close_the_documents_section_early`, `::test_chunk_title_cannot_close_the_documents_section_early`, `tests/test_api.py::test_question_cannot_override_the_token_role` | Partly met. Coverage is structural: a question or page cannot end the documents block early or change the asking role. It is not an adversarial prompt corpus, and the marker is stripped by a single-pass exact-case `str.replace`, so two inputs survive it, both measured: a nested tag (`</doc</documents>uments>`) leaves a second real marker in the prompt, and a differently-cased tag (`</DOCUMENTS>`) is passed through untouched, which a model may read as a closing tag even though it is not a literal duplicate. Neither can breach access control, which is enforced before retrieval. Roadmap item 35, and `docs/known-limits.md` under Generation. |
| FR-11 | `src/api/auth.py` | `tests/test_api_auth.py` | Met. |
| FR-12 | `src/api/app.py`, `src/generation/citations.py` (`NOT_FOUND`) | `tests/test_api.py::test_restricted_and_missing_documents_have_identical_responses` | Met. |
| FR-13 | `src/generation/citations.py` (`check_reply`) | `tests/test_citations.py::test_an_id_that_was_never_supplied_is_removed`, `::test_an_answer_with_no_valid_citation_left_is_not_found`, `::test_a_suppressed_answer_still_reports_ids_that_were_never_supplied` | Met. |
| NFR-01 | `src/generation/groq_client.py` (per-attempt timeout and a retry cap), `eval/benchmark_latency.py` | `tests/test_groq_client.py::test_the_default_timeout_product_fits_the_budget_before_sdk_retry_delays`, `::test_the_client_caps_its_own_retries`, `tests/test_latency_benchmark.py` | Partly met. The per-attempt timeouts add up to no more than 8 seconds, but SDK retry delays come on top, so this is not a hard deadline. The benchmark harness is tested; no p95 result against the target is recorded in this repository. Roadmap item 16. |
| NFR-02 | Nothing. | Nothing. | Not met. Faithfulness and correctness need the evaluation set. Roadmap item 26. |
| NFR-03 | Same as FR-05. | Same as FR-05, plus `tests/test_api.py::test_restricted_and_missing_documents_have_identical_responses` | Partly met. No leak survives the suite, but "0 leaks across all access-control test questions" names the section 6 set, which does not exist. Roadmap item 26. |
| NFR-04 | `src/core/query_log.py`, `src/generation/answer.py` (token counts recorded, including for a refused answer) | `tests/test_answer.py`, `tests/test_query_log.py` | Partly met. Token counts, the input to a cost figure, are recorded and tested. No price table and no cost assertion exist, so the USD 0.02 target is unverified. |
| NFR-05 | Same as FR-01. | Same as FR-01. | Partly met. Markdown only. Roadmap item 21. |
| NFR-06 | Nothing. | Nothing. | Not met. There is no `Dockerfile`, and no clean setup has been timed. Roadmap item 28. |
| NFR-07 | `.github/workflows/secrets.yml` (Gitleaks, failing the build on a detection, on every pull request and branch push) | The workflow itself; a deliberately planted synthetic secret was shown to fail the build before the test commit was removed from history. Roadmap item 29, merged as `ea80a90`. | Met for committed secrets. It scans git history, not the working tree, so git-ignored paths are never examined, and a real leak is remedied by rotating the key, never by rewriting history. |

### What the matrix shows

Seven of the twenty are met (FR-02, FR-03, FR-08, FR-11, FR-12, FR-13, NFR-07), eleven are partly met (FR-01, FR-04, FR-05, FR-06, FR-07, FR-09, FR-10, NFR-01, NFR-03, NFR-04, NFR-05), and two are not met (NFR-02, NFR-06). The State column names what each one is missing.
