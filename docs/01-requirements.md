# Requirements Document: Thalven

**Author:** Abdul Samad | **Version:** 0.4 (draft for review) | **Status:** Rewritten for a product sold to enterprises. Version 0.3 (tag `v0.3-requirements`) applies until this one is merged.

---

## 1. Problem Statement

Employees in large organizations keep policies, procedures, and team information in hundreds of separate documents. Finding a correct answer is slow, people often read outdated or wrong pages, and it is unclear which source is authoritative. Some documents are also sensitive and must only be visible to certain roles. Today, employees either search manually or interrupt colleagues, which wastes time and spreads inconsistent answers.

The product is an assistant that answers employee questions in plain language, **only from approved company documents**, shows **where each answer came from**, and **respects who is allowed to see what**.

## 2. Scope

**Deployment model.** Each customer gets a private installation with its own documents, users, keys and logs. One shared service for many customers is out of scope for version 1.

**In scope**

- Answer natural-language questions using only the customer's approved documents, with citations
- Ingest Markdown and text-based PDF, and remove or reclassify documents reliably
- Role-based access, with roles taken from the customer's identity provider
- Say "not found" instead of guessing
- A REST API and a chat interface
- Audit records, usage limits, monitoring, backup and upgrade
- Search with questions and documents in any language. The quality of the answers in languages other than English has not been measured
- A repeatable evaluation of answer quality and access-control safety
- A public demo that uses only public documents

**Out of scope (version 1)**

- One shared service for several customers
- Voice, mobile app, an interface in several languages
- Training or fine-tuning models
- Editing documents through the assistant, or any other action on the user's behalf
- Real-time sync with live company systems
- Using questions or logs to monitor or evaluate individual employees

### 2.1 Priorities

| Priority | Meaning |
| --- | --- |
| P1 | Required before the product holds any customer's documents |
| P2 | Required before general sale |
| P3 | Planned improvement |

### 2.2 Security position

No known method makes a language model reliably ignore instructions hidden in its input, so this product does not claim to be immune to prompt injection. It limits what an injection can achieve: the model has no tools and no credentials, never decides access, and receives only text the user may already read. A successful injection may make an answer wrong. It must never widen what the user can see.

## 3. User Roles

Roles and their departments are configuration owned by each customer (FR-25). The table below is the demo configuration.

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

### 4.1 Added for enterprise use

| ID | Priority | Requirement |
| --- | --- | --- |
| FR-14 | P1 | After a successful ingestion, the store shall contain no chunk of a document that is absent from the manifest, and a document moved to another department shall be retrievable only under its new department. Ingestion shall refuse an empty manifest, and shall refuse to remove more than a configured share of documents without explicit confirmation. |
| FR-15 | P1 | Added, deleted and reclassified documents shall take effect in the running service within 60 seconds of a successful ingestion, without a restart. |
| FR-16 | P1 | The system shall sign users in through the customer's identity provider using OpenID Connect, and map its groups to roles. Local accounts shall be off by default. SAML and SCIM are P2. |
| FR-17 | P1 | A token shall be rejected after logout, after the user is disabled, and after the user's role or credentials change. Tokens shall carry an issuer and an audience, and both shall be checked. |
| FR-18 | P1 | The system shall record every question, sign-in and failed sign-in with a stable user identifier, a request ID, the time and the outcome. Question records shall list the retrieved chunks and any citation IDs that were removed. Records shall be exportable to the customer's monitoring system and protected from modification. |
| FR-19 | P1 | The system shall limit request size, question length, requests per user, simultaneous questions and daily token use. A body over 64 KB shall be refused with 413 before it is fully read. A request over a usage limit shall be refused with 429. |
| FR-20 | P1 | Text inside a document or question shall not be able to create, close or imitate any structural part of the prompt, including a chunk ID or title. |
| FR-21 | P1 | The interface shall show answers and citations as plain text, and displaying them shall never cause the browser to contact another address. |
| FR-22 | P2 | The interface shall tell users that they are using an AI system and that answers should be checked against the cited source. |
| FR-23 | P2 | The model provider and its address shall be configurable, so a customer can use a different or self-hosted model without a code change. |
| FR-24 | P2 | A failed or interrupted ingestion shall leave the previous complete version of the documents in service. |
| FR-25 | P1 | Roles, departments and the mapping from document path to department shall be configurable per customer without a code change. Invalid configuration shall stop the service from starting. |

## 5. Non-Functional Requirements

Targets are **initial and provisional**. They will be revised after the first baseline measurement.

| ID     | Requirement      | Target                                                                                                 |
| ------ | ---------------- | ------------------------------------------------------------------------------------------------------ |
| NFR-01 | Response time    | 95% of successful answers within 8 seconds. Every request ends with an answer or an error within 10 seconds, including when the model provider asks for a delay |
| NFR-02 | Answer quality   | Faithfulness (answer supported by sources) of at least 0.85; correct on at least 75% of test questions |
| NFR-03 | Access control   | 0 leaks across all access-control test questions                                                       |
| NFR-04 | Cost             | Average LLM cost of at most USD 0.02 per question                                                      |
| NFR-05 | Supported files  | Markdown, text-based PDF (scanned PDFs are a stretch goal)                                             |
| NFR-06 | Reproducibility  | Setup from README in under 30 minutes using Docker                                                     |
| NFR-07 | Security hygiene | No API keys or secrets committed to the repository                                                     |

### 5.1 Added for enterprise use

Capacity targets are based on measurements taken on a laptop on 23 December 2026, and must be confirmed on server hardware. On a laptop, with 40,000 generated chunks, search has a p95 of 27 ms for one user and 472 ms for ten (measured for pull request #84).

**Load test, 25 December 2026, measured on a laptop with a stand-in model** (`eval/load_test.py`). Invented users signed in with local passwords, all at the same moment, and then asked questions about invented documents. The stand-in answered after 3 or 7 seconds. No question failed. The figures show how this service behaves, not what a server can carry.

| Users | When they ask | Questions refused, at most 20 at once (default) | Questions refused, limit raised to the number of users | Most questions at once, limit raised |
| --- | --- | --- | --- | --- |
| 100 | Every two minutes on average | 0 of 39 (3 s), 1 of 39 (7 s) | 0 of 39 (3 s), 1 of 39 (7 s) | 6 (3 s), 11 (7 s) |
| 100 | All within 10 seconds | 37 of 100 (3 s), 60 of 100 (7 s) | 0 of 100 | 38 (3 s), 76 (7 s) |
| 500 | Every two minutes on average | 0 of 195 (3 s), 71 of 195 (7 s) | 0 of 195 (3 s), 1 of 195 (7 s) | 19 (3 s), 38 (7 s) |
| 500 | All within 10 seconds | 420 of 500 (3 s), 460 of 500 (7 s) | 0 of 500 | 159 (3 s), 359 (7 s) |

- Apart from the model, an answered question took 10 to 16 ms (median) and 11 to 23 ms (p95).
- The service used at most 162 MB of memory with 100 users and 230 MB with 500.
- Signing in all 500 users took 8.2 to 9.1 seconds. This was measured before sign-ins waited in a line: a user who was refused tried again, 904 to 941 times in total for each run. It has not been measured again with the line.

| ID | Priority | Requirement | Target |
| --- | --- | --- | --- |
| NFR-08 | P1 | Password storage | Any local password is stored only as an Argon2id hash with OWASP's minimum settings (19 MiB memory, 2 iterations, parallelism 1), the same for every account. A new password has at least 15 characters and is not an obvious one |
| NFR-09 | P1 | Encryption | All network traffic uses TLS. Documents, logs and backups are encrypted at rest |
| NFR-10 | P1 | Model provider data | Provider retention of prompts and answers is switched off where offered, and training on them is excluded by contract. The provider, its storage region and what is sent are documented for the customer |
| NFR-11 | P1 | Retention and deletion | Retention periods are configurable for logs and backups. A deleted document is gone from the store and indexes at once, and from backups when they expire |
| NFR-12 | P1 | Customer isolation | No installation shares documents, users, keys or logs with another |
| NFR-13 | P2 | Capacity | At 40,000 chunks: retrieval p95 of at most 250 ms for one user, and at most 1 second for 10 simultaneous users, excluding the model |
| NFR-14 | P1 | Health under load | With 60 slow model calls in progress, health and sign-in respond within 500 ms at p95. The check for "process is alive" is separate from "ready to answer" and never touches the database |
| NFR-15 | P1 | Startup | The index is built exactly once, before traffic is accepted, within 30 seconds at 40,000 chunks. Missing or invalid configuration stops startup with a clear error |
| NFR-16 | P2 | Monitoring | Request rate, errors by cause, latency by stage, age of the document set and token use are available as metrics |
| NFR-17 | P2 | Backup and upgrade | Restore from backup within 15 minutes, proven by a drill. The database schema is versioned, and every upgrade has a tested rollback |
| NFR-18 | P2 | Supply chain | CI actions are pinned to full commit hashes, dependencies are installed with hash checking, and the build fails on a known vulnerable dependency |
| NFR-19 | P1 | Injection testing | A maintained set of hostile documents and questions runs before every release, with 0 disclosures across departments |
| NFR-20 | P2 | Accessibility | The interface meets WCAG 2.2 level AA |

### 5.2 Commitments outside the code

Buyers commonly ask for these. Software cannot satisfy them, and legal points need a qualified adviser.

- A data processing agreement and a published list of sub-processors
- An annual external penetration test with a summary that can be shared
- An incident process that notifies customers within 72 hours
- SOC 2 or ISO 27001, or a dated plan to obtain one
- Completed security questionnaires, such as CSA CAIQ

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

- No customer has been interviewed. Requirements come from public security standards, provider terms and tests of this code. Priorities are a judgment and should be checked with a real buyer.
- The demo's roles and departments are simulated. Its documents come from the GitLab Handbook, pinned to commit `2c77a1f5b8c8a80cb7b5151ff11cfad84f98bfbb`.
- Targets are provisional until measured on server hardware.
- **Decided 23 December 2026:** each customer gets a private installation, and ingestion removes documents that leave the manifest, within the limits in FR-14.
- **Open:** whether the current model provider can guarantee processing only in the EU. No official statement was found, so none may be promised.
- **Open:** how the EU AI Act and GDPR apply to each customer's use. This needs legal advice.
- **Open:** word rarity is calculated across all departments, so restricted text can slightly change the order of another role's results. Either accept and document this, or calculate it per role.

## 8. Traceability (requirement to how it will be verified)

Every requirement ID appears exactly once. Each row names the code that implements it and the test that holds it there, both verified against the repository rather than asserted: a path or test name here was read, not remembered. Where a requirement is only partly met, the row says which part is missing and which roadmap item carries it, because a matrix that reports coverage it does not have is worse than none.

"Met" means the requirement's mechanism is built and a test fails if it breaks. It does not mean the requirement's **target** has been measured; the provisional NFR targets in section 5 still need the first baseline run.

| ID | Implemented in | Verified by | State |
| --- | --- | --- | --- |
| FR-01 | `src/ingestion/ingest.py`, `src/ingestion/manifest.py`, `src/ingestion/pdf_reader.py`, `src/ingestion/chunking.py` (`chunk_pdf`) | `tests/test_ingest.py`, `tests/test_ingestion_contracts.py`, `tests/test_manifest.py`, `tests/test_pdf_reader.py`, `tests/test_pdf_chunks.py`, `tests/test_stored_pages.py`, `tests/test_ingest_pdfs.py::test_a_pdf_with_text_is_taken_like_a_markdown_page`, `::test_the_pages_of_a_pdf_are_stored` | Partly met. Markdown and PDF files that contain text are ingested, and files that cannot be used are left out of the manifest and reported with the reason. But the folder cannot be configured: it is fixed to `data/` (`DATA_ROOT` in `src/cli.py`). |
| FR-02 | `src/ingestion/departments.py`, `src/ingestion/chunking.py` (`Chunk.document_id`, `.department`, `.title`), `src/core/chunk_store.py` | `tests/test_departments.py`, `tests/test_chunking.py`, `tests/test_chunk_store.py` | Met. |
| FR-03 | `src/generation/prompt.py` (the documents block), `src/generation/answer.py` | `tests/test_prompt.py::test_prompt_contains_every_chunk_text`, `::test_question_comes_after_the_documents`, `tests/test_answer.py` | Met as a mechanism: the model is given the retrieved chunks and nothing else. Whether its answers stay faithful to them is NFR-02, still unmeasured. |
| FR-04 | `src/generation/citations.py`, `src/ingestion/chunking.py` (`Chunk.section`, `.page`), `src/api/questions.py` (`sources`), `src/cli.py` | `tests/test_citations.py::test_an_answer_citing_nothing_is_not_found`, `::test_an_answer_with_no_valid_citation_left_is_not_found`, `tests/test_answer_sources.py`, `tests/test_section_names.py`, `tests/test_missing_titles.py` | Partly met. The first two pin the contrapositive, so a successful answer must carry a citation. Each citation comes with the document title, and with the section for Markdown or the page for a PDF. A Markdown page without a `title` in its front matter takes its first main heading, or else its file name. One case is left: text above the first heading has no section. |
| FR-05 | `src/core/config.py` (`allowed_departments`), `src/retrieval/bm25.py` (`search` masks before top-k), `src/core/chunk_store.py` (`get_chunks` filters in SQL) | `tests/test_config.py`, `tests/test_bm25.py::test_search_never_returns_a_disallowed_department`, `tests/test_retrieval_contracts.py`, `tests/test_api.py::test_question_cannot_override_the_token_role` | Met. FR-14 and FR-15 keep the department labels it relies on up to date. |
| FR-06 | `src/generation/citations.py` (`NOT_FOUND`), `src/api/questions.py` (the no-matches path) | `tests/test_citations.py`, `tests/test_api.py::test_unanswered_query_logs_only_permitted_results` | Partly met. "Insufficient" currently means no permitted chunk matched, or no valid citation survived. The score threshold of design rule 6 does not exist, so a weak-but-nonzero match is still answered. Roadmap item 25. |
| FR-07 | `src/api/app.py`, `src/api/questions.py`, `src/api/sign_in.py`, `src/api/auth.py` | `tests/test_api.py`, `tests/test_api_auth.py` | Partly met. The REST API is built and tested. On the chat page, people can sign in, ask and read the sources: `ui/tests/`, and in a real browser `tests/test_page_in_browser.py`. Its Urdu texts are not built. Roadmap item 27. |
| FR-08 | `src/core/query_log.py`, `src/api/records.py` | `tests/test_query_log.py`, `tests/test_api.py::test_successful_query_logs_scores_citations_and_token_counts`, `::test_provider_failure_is_logged_without_fabricated_tokens` | Met. |
| FR-09 | `eval/run_evaluation.py`, `eval/questions.csv` | `tests/test_evaluation.py::test_the_committed_questions_follow_the_plan_and_the_manifest`, `::test_the_right_page_and_the_facts_on_it_are_counted_by_category`, `::test_answers_are_scored_by_category` | Met. The script asks the 30 questions of section 6 and reports pages found, leaks and, with a model, answer scores by category. The answer scores have not been measured yet; see NFR-02. |
| FR-10 | `src/generation/prompt.py` (documents and question written as JSON, the question after the documents), `src/api/questions.py` (role comes from the token, never the request body) | `tests/test_prompt_structure.py::test_hostile_text_stays_inside_its_own_field`, `::test_the_order_is_instructions_documents_question_task`, `tests/test_api.py::test_question_cannot_override_the_token_role`, `tests/test_injection.py::test_the_release_check_finds_no_leak_in_either_set` | Partly met. No question or page in the tests can change the asking role, reach a restricted page or break out of its place in the prompt. Nothing can guarantee that the model ignores an instruction inside a page the user may read (section 2.2), and how often the real model follows one has not been measured. |
| FR-11 | `src/api/auth.py` | `tests/test_api_auth.py` | Met. |
| FR-12 | `src/api/questions.py`, `src/generation/citations.py` (`NOT_FOUND`) | `tests/test_api.py::test_restricted_and_missing_documents_have_identical_responses` | Met. |
| FR-13 | `src/generation/citations.py` (`check_reply`) | `tests/test_citations.py::test_an_id_that_was_never_supplied_is_removed`, `::test_an_answer_with_no_valid_citation_left_is_not_found`, `::test_a_suppressed_answer_still_reports_ids_that_were_never_supplied` | Met. |
| NFR-01 | `src/generation/provider_client.py` (`LATENCY_BUDGET`, one limit for the whole call), `eval/benchmark_latency.py` | `tests/test_groq_deadline.py::test_every_slow_provider_ends_within_the_real_budget`, `::test_overriding_timeout_and_retries_cannot_extend_the_budget`, `tests/test_provider_safety.py::test_a_slow_reply_within_the_limit_is_used`, `tests/test_latency_benchmark.py` | Partly met. The model call ends within 8 seconds, with retries and any delay the provider asks for included. No limit covers the whole request, and no p95 result is recorded in this repository. Roadmap item 16. |
| NFR-02 | `eval/run_evaluation.py` (a second model judges the answers) | `tests/test_evaluation.py::test_answers_are_scored_by_category` proves the scoring, not the target. | Not met. The scoring is built. One small run with a real model asked 12 questions, too few to measure either target; the full set has not been run. Roadmap item 26. |
| NFR-03 | Same as FR-05, plus `eval/run_evaluation.py` | Same as FR-05, plus `tests/test_api.py::test_restricted_and_missing_documents_have_identical_responses`, `tests/test_evaluation.py::test_removing_the_access_filter_is_reported_as_a_leak` | Partly met. On 24 December 2026 the 30 questions, each asked as all four roles without a model, gave 0 leaks in 120. That run needs the handbook pages, which are not in the repository, so CI does not repeat it. |
| NFR-04 | `src/core/query_log.py`, `src/generation/answer.py` (token counts recorded, including for a refused answer) | `tests/test_answer.py`, `tests/test_query_log.py` | Partly met. Token counts, the input to a cost figure, are recorded and tested. No price table and no cost assertion exist, so the USD 0.02 target is unverified. |
| NFR-05 | Same as FR-01. | Same as FR-01. | Met. Markdown and PDF files that contain text. Scanned PDFs, the stretch goal, are not read: they are skipped and reported (`tests/test_ingest_pdfs.py::test_a_pdf_that_cannot_be_used_is_skipped_with_its_reason`). |
| NFR-06 | `README.md`, `docs/settings.md` | `tests/test_settings_docs.py` | Not met. The README describes the setup, and a test keeps the list of settings complete. There is no `Dockerfile`, and no clean setup has been timed. Roadmap item 28. |
| NFR-07 | `.github/workflows/secrets.yml` (Gitleaks, failing the build on a detection, on every pull request and branch push) | The workflow itself; a deliberately planted synthetic secret was shown to fail the build before the test commit was removed from history. Roadmap item 29, merged as `ea80a90`. | Met for committed secrets. It scans git history, not the working tree, so git-ignored paths are never examined, and a real leak is remedied by rotating the key, never by rewriting history. |
| FR-14 | `src/ingestion/ingest.py`, `src/core/chunk_store.py` (`document_ids`, `delete_document`), `src/cli.py` (`--max-removed-share`) | `tests/test_ingest_removal.py`, `tests/test_withdrawn_access.py` | Met. |
| FR-15 | `src/retrieval/live_index.py`, `src/api/app.py` | `tests/test_live_index.py`, `tests/test_api.py::test_a_deleted_document_stops_being_served_without_a_restart`, `tests/test_whole_system.py::test_new_changed_and_withdrawn_pages_reach_the_running_service` | Met. |
| FR-16 | `src/api/oidc.py`, `src/api/auth.py`, `src/api/sign_in.py` | `tests/test_oidc.py`, `tests/test_company_sign_in.py`, `tests/test_page_sign_in.py` | Partly met. The service side is built and local accounts are off by default. It has only been tested against a simulated provider, and the interface does not use it yet. |
| FR-17 | `src/api/auth.py`, `src/api/sign_in.py`, `src/api/admin.py` | `tests/test_token_revocation.py`, `tests/test_api_auth.py`, `tests/test_page_sign_in.py`, `tests/test_end_access.py` | Partly met. Logout ends a token at once, and issuer and audience are checked. An administrator can end all sign-ins of one person at once, without a restart. This does not happen by itself: without that step, a local user who is disabled, or whose role or password changes, keeps the old access until the service is restarted, and a company user who is disabled or loses a group keeps the token until it ends, at most 30 minutes. |
| FR-18 | `src/core/query_log.py`, `src/api/records.py`, `src/cli.py` (`verify-log`) | `tests/test_audit_log.py`, `tests/test_query_log.py`, `tests/test_log_safety.py`, `tests/test_log_permissions.py`, `tests/test_log_half_lines.py`, `tests/test_log_midnight.py`, `tests/test_access_rules_log.py`, `tests/test_audit_log_gaps.py` | Partly met. Questions, sign-ins and refused tokens are recorded with user, request ID, time and outcome, and questions also with the access rules in use, one JSON object per line, which monitoring tools can read. A reply leaves only after its record is on the disk. Changing or removing a line is detected but not prevented, and after the last saved note not always detected. |
| FR-19 | `src/api/limits.py`, `src/api/questions.py`, `src/api/sign_in.py` | `tests/test_limits.py`, `tests/test_sign_in_line.py`, `tests/test_anonymous_floods.py` | Met. Counts are kept in memory, so a restart sets them back to zero. |
| FR-20 | `src/generation/prompt.py`, `src/core/passage.py` | `tests/test_prompt_structure.py::test_hostile_text_stays_inside_its_own_field`, `::test_hostile_text_adds_no_line_and_no_marker`, `tests/test_evaluation_hostile.py::test_the_committed_set_forges_no_part_of_the_prompt`, `tests/test_safe_text.py::test_hidden_characters_do_not_reach_the_model` | Met. Each document is one line of JSON and the question is a JSON string, with `<`, `>` and line breaks escaped, so text, titles, chunk IDs and questions stay inside their own field. Hidden characters are removed, and a chunk ID shows them as codes. |
| FR-21 | `src/generation/safe_text.py`, `src/api/page.py`, `ui/src/Questions.tsx` | `tests/test_safe_text.py::test_nothing_in_an_answer_is_a_link_a_picture_or_a_tag`, `tests/test_source_text.py`, `tests/test_page_delivery.py`, `ui/tests/questions.test.tsx`, `ui/tests/safety.test.ts` | Met. The service sends no active link, picture or HTML tag, the page shows everything as plain text, and the browser may contact only the service. |
| FR-22 | `ui/src/texts.ts`, `ui/src/Questions.tsx` | `ui/tests/questions.test.tsx` | Met. The page says that an AI answers before the first question and under every answer, and shows the cited passages beside it. |
| FR-23 | `src/generation/model_client.py`, `src/generation/provider_client.py` and one client for each provider | `tests/test_model_provider.py`, `tests/test_provider_libraries.py` (the real libraries, against a server on the same machine), `tests/test_provider_address.py` (redirects, proxies and extra headers), `tests/test_provider_packages.py` | Partly met. Settings choose Groq, Anthropic, OpenAI or a server with OpenAI's Responses API. No live call has been made to Anthropic or OpenAI, no self-hosted server has been tried, and the evaluation, the latency benchmark and the load test still know only Groq. |
| FR-24 | `src/ingestion/ingest.py`, `src/core/chunk_store.py` (`apply_changes`) | `tests/test_ingest_all_or_nothing.py` | Met with embeddings off: all changed pages are saved in one step. Access that was taken away stays away even if the run fails (FR-14). With embeddings on, partly met: the vectors are made after the texts are saved. |
| FR-25 | `src/core/config.py` (`load_access_config`), `src/ingestion/departments.py`, `src/ingestion/manifest.py`, `config/access.example.toml` | `tests/test_access_config.py`, `tests/test_access_choice.py`, `tests/test_departments.py`, `tests/test_customer_manifest.py`, `tests/test_startup.py`, `tests/test_stored_labels.py` | Met. The file named by `ACCESS_CONFIG_PATH` replaces the demo tables, and a wrong file stops the service. |
| NFR-08 | `src/api/passwords.py`, `src/api/auth.py`, `src/cli.py` (`hash-password`) | `tests/test_passwords.py`, `tests/test_password_rules.py` | Met. If the settings hold a plain password, a damaged hash or a hash with other settings, the service does not start until it is fixed. The rules for a new password work only in the `hash-password` command and do not fully meet NIST SP 800-63B-4 (`docs/known-limits.md`). |
| NFR-09 | Nothing. | Nothing. | Not met. |
| NFR-10 | Nothing. | Nothing. | Not met. |
| NFR-11 | `src/core/query_log.py` | `tests/test_api.py::test_a_deleted_document_stops_being_served_without_a_restart` | Partly met. A deleted document leaves the store and stops being served. Logs rotate, but the retention period is fixed in code, and there are no backups yet. |
| NFR-12 | Nothing. | Nothing. | Not met. One installation holds one set of documents, but there is no packaged installation to verify. |
| NFR-13 | `src/retrieval/bm25.py` | Nothing. | Not met. No test checks the speed, and it has not been measured on server hardware. On a laptop, with 40,000 generated chunks, search had a p95 of 27 ms for one user and 472 ms for ten (measured for pull request #84). Very long questions in some scripts exceed the target; see `docs/known-limits.md` under Search. |
| NFR-14 | `src/api/health.py`, `src/api/questions.py` | `tests/test_responsive.py` | Partly met. The check for "process is alive" is separate and reads nothing. With 60 model calls in progress, sign-in and both checks answer within 500 ms at p95 in the tests. This has not been measured on server hardware. |
| NFR-15 | `src/retrieval/live_index.py`, `src/api/app.py` | `tests/test_startup.py`, `tests/test_stored_labels.py`, `tests/test_live_index.py` | Partly met. The index is built before traffic is accepted, and missing or invalid configuration stops startup. The 30 second limit at 40,000 chunks has not been measured on server hardware. |
| NFR-16 | Nothing. | Nothing. | Not met. |
| NFR-17 | Nothing. | Nothing. | Not met. |
| NFR-18 | `requirements.txt`, `requirements-audit.txt`, `.github/workflows/`, `docs/05-dependencies.md` | `tests/test_supply_chain.py`, `.github/workflows/audit.yml` | Met. Actions are pinned to full commit hashes, CI installs packages only when their hashes match, and `pip-audit` fails the build on a known vulnerable package. It is a required check on `main`, so a failure blocks a merge. The chat page's packages follow the same rules: `tests/test_page_packages.py`, `ui/package-lock.json` and `npm audit`. The program that the Gitleaks action downloads is not hash-checked; see `docs/known-limits.md`. |
| NFR-19 | `eval/run_hostile.py`, `eval/hostile_set.json`, `eval/hostile_university.json` | `tests/test_injection.py::test_the_release_check_finds_no_leak_in_either_set`, `::test_a_missing_access_filter_makes_the_release_check_fail`, `::test_every_attack_really_reaches_the_model` | Met. CI asks 60 hostile questions about invented documents on every pull request, with a stand-in that repeats everything it receives, and any leak fails the build. The manual step with the real model has not been run yet. What this cannot prove is in `eval/README.md`. |
| NFR-20 | `ui/src/` | `ui/tests/sign-in.test.tsx`, `ui/tests/questions.test.tsx`, `ui/browser/page.spec.ts` | Partly met. axe finds no problem on the built screens, also in a real browser, where a test does everything with the keyboard alone. A check by a person, also with a screen reader, is open. Roadmap item 27. |

### What the matrix shows

Of the 45 requirements, 20 are met (FR-02, FR-03, FR-05, FR-08, FR-09, FR-11, FR-12, FR-13, FR-14, FR-15, FR-19, FR-20, FR-21, FR-22, FR-25, NFR-05, NFR-07, NFR-08, NFR-18, NFR-19), 17 are partly met and 8 are not met. The State column says what each one is missing.
