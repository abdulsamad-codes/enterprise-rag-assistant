# Threat model

For the security team of an organisation that is considering this product. It says what could go wrong, what stops it today, which test proves that, and what is still open.

Everything here was checked in the code on 24 December 2026. **"Not built"** means that no code exists for it. A test shows that a protection works in the cases it tries, not that no other attack exists. This is not a claim that the system is fully secure. **Have an outside company test the security before you load real customer data.** That has not been done yet.

Smaller gaps are in [known-limits.md](known-limits.md).

## How it works

```
browser -> sign-in -> question + token -> search, only in the departments of that role
                                       -> prompt -> model provider (outside company)
                                       -> citation check -> answer
administrator -> documents + access file -> ingest command -> SQLite database
```

Each customer is meant to have their own installation. A packaged installation is not built, so this document covers the service and its chat page.

## What we protect

- The text of documents that a person's role may not read, and the fact that such a document exists
- User accounts, passwords and tokens
- The signing secret, the company sign-in secret and the model provider's key
- The record of who asked what
- Correct answers, and a service that stays available

## Who might attack

| Who | What they can do |
| --- | --- |
| Someone outside, without an account | Reach the service's address and try to sign in |
| An employee with an account | Ask any question and try to see another department's documents |
| Someone who can write a document | Hide instructions in its text, title or file name |
| Someone who copies the server's files or a backup | Read whatever is stored without encryption |
| The author of a package we use | Run code inside the service |
| An administrator, or someone using their account | Everything on the server |

## Ways in

Test names are files in `tests/`, followed by the test.

### Sign-in

**What stops an attack**

- Company sign-in with OpenID Connect. The provider's signature, issuer, audience and one-time values are checked. Someone in no listed group is refused.
- Local accounts are off by default. Their passwords are stored only as Argon2id hashes, and ten attempts in 15 minutes block a name until the oldest one expires.
- Known and unknown names get the same reply after the same password check. The service does not start with a damaged hash or one with other settings, because either could show which names exist.
- A new local password needs at least 15 characters, and obvious ones are refused.
- When many people sign in at the same moment, they wait in a line that is limited in length and time. Password sign-in and company sign-in have separate places and lines, so a flood of false passwords does not keep company users out.
- A request body must arrive within 10 seconds, so slow senders cannot hold connections open with half a body.
- The role is fixed on the server and signed into a token that lasts 30 minutes. Signing out ends the token at once.
- An administrator can end all sign-ins of one person at once, with a personal key. Wrong keys are recorded, and a flood of them cannot fill the log. [How it works](02-design.md#66-ending-a-persons-access).

**Proof**

- `test_oidc.py::test_an_id_token_signed_with_another_key_is_refused`, `::test_a_user_in_no_listed_group_is_refused`
- `test_company_sign_in.py::test_local_accounts_are_off_by_default`
- `test_passwords.py::test_a_plain_password_in_the_settings_is_refused`
- `test_password_rules.py::test_a_damaged_hash_stops_the_start`, `::test_every_name_causes_the_same_work`, `::test_a_password_under_15_characters_is_refused`, `::test_a_password_that_is_guessed_first_is_refused`
- `test_audit_log.py::test_password_guessing_is_stopped`
- `test_sign_in_line.py::test_a_full_password_line_does_not_delay_company_sign_in`, `::test_many_guesses_at_once_cannot_fill_the_line_with_one_name`, `::test_passwords_of_waiting_people_are_never_shown`
- `test_anonymous_floods.py::test_a_body_that_never_ends_is_refused_in_time`, `::test_company_users_can_sign_in_during_a_flood_and_are_logged`
- `test_api_auth.py::test_a_signed_token_cannot_claim_a_different_role`
- `test_token_revocation.py::test_after_logout_the_token_cannot_ask`
- `test_end_access.py::test_all_tokens_of_a_company_user_end_and_nobody_elses`, `::test_the_cookie_of_the_chat_page_ends_too`, `::test_nobody_without_a_key_can_end_access`, `::test_a_flood_of_wrong_keys_writes_few_lines_and_the_exact_number`

**Still open**

- Company sign-in has been tested only against a simulated provider, never a real one.
- Someone removed from a company group keeps the old role until their token ends, up to 30 minutes, unless an administrator ends their access. The service does not hear of the change by itself.
- Someone who steals an administrator's key can sign people out and close local accounts until the next start. They cannot read documents with it. Block `/admin` at the proxy for everyone outside the administrators' network. The service does not check this itself.
- The line does not stop a flood. Someone who sends many false sign-ins with different names can fill it, and real users of the same way to sign in are then refused. Starting a company sign-in needs no account, so that line can be filled too.
- The rules for a new local password do not fully meet NIST SP 800-63B-4: leaked passwords and the username are not checked. They work only in the `hash-password` command, so nobody can see that an older hash belongs to a short password. [More about local passwords](known-limits.md#service).
- A second sign-in step for local accounts is not built. With company sign-in, your provider can require one.
- Encrypted connections (TLS) are not built into the service. It needs a proxy in front that provides them and limits requests per address.
- The service never sees a request whose headers are only half sent, so it cannot end one. The proxy must limit how long the headers may take.
- The pages `/docs`, `/redoc` and `/openapi.json`, and the helper page `/docs/oauth2-redirect`, are off: they give the same 404 as any wrong address. `API_DOCS=1` switches them on. Then anyone who can reach the service sees them without signing in. They show no documents, but `/docs` and `/redoc` load scripts from other companies' servers.
- [More limits of the service](known-limits.md#service), such as blocking a colleague's sign-in on purpose.

### Questions

**What stops an attack**

- The access filter runs inside search, before anything reaches the model. The model never receives a page that the role may not read, so it cannot be talked into showing one.
- The role comes from the token. A role written in the question or the request changes nothing.
- A restricted document and a missing one get the same reply.
- The size of a request and the length of a question are limited, and so are each person's number of questions and daily use.

**Proof**

- `test_bm25.py::test_search_never_returns_a_disallowed_department`
- `test_api.py::test_question_cannot_override_the_token_role`, `::test_restricted_and_missing_documents_have_identical_responses`
- `test_evaluation_hostile.py::test_the_committed_set_causes_no_leak`, where a stand-in model repeats everything it receives
- `test_limits.py::test_the_api_refuses_too_many_questions_per_user`, `::test_the_api_refuses_a_large_body_even_without_a_token`

**Still open**

- How rare a word is gets calculated over all departments, so restricted text can slightly change the order of someone's results. It does not show the text.
- Access is decided by department. Rules for one person or one document are not built.

### Documents

**What stops an attack**

- A page's department comes from its folder. If the list of documents, the stored label and the folder disagree, the page is refused or hidden from everyone.
- A page is loaded only if its contents match the fingerprint in the list of documents.
- A page reached through a link inside the document folder is refused, because the link could show a restricted file in an open folder.
- The prompt holds each page as one line of encoded data, so a page cannot end the document block or pretend to be another page.
- Characters that a reader of the page cannot see, but a model can read, are removed before the model is called.
- A page that is too large for the model is left out and named in the log. It cannot stop the questions that find it.
- An answer is shown only if it cites a page that was really given to the model.
- A withdrawn page stops being used within 60 seconds of loading the change.
- A PDF is read in a separate process with limits on size, pages, time, memory and text. That process receives no model key and no signing secret. It returns only the text of the pages; scripts and attachments in the file are not used.

**Proof**

- `test_ingest.py::test_ingest_rejects_a_row_whose_department_contradicts_its_path`, `::test_ingest_rejects_manifest_checksum_mismatch_without_replacing_chunks`
- `test_linked_pages.py::test_a_page_behind_a_link_is_refused_and_not_stored`
- `test_stored_labels.py::test_a_document_with_a_wrong_label_is_never_served`
- `test_withdrawn_access.py::test_a_restricted_page_is_withdrawn_even_if_an_earlier_page_fails`
- `test_prompt_structure.py::test_hostile_text_adds_no_line_and_no_marker`
- `test_safe_text.py::test_hidden_characters_do_not_reach_the_model`
- `test_prompt_size.py::test_a_passage_that_is_too_big_is_left_out_and_the_rest_is_used`
- `test_citations.py::test_an_id_that_was_never_supplied_is_removed`
- `test_live_index.py::test_a_quiet_service_never_answers_from_an_old_copy`
- `test_pdf_reader.py::test_the_reader_process_gets_no_secrets_and_no_path`, `::test_a_file_that_takes_too_long_is_stopped`, `::test_a_file_that_needs_too_much_memory_is_stopped`, `::test_only_page_text_is_read`
- `test_ingest_pdfs.py::test_a_pdf_in_a_refused_folder_is_never_opened`

**Still open**

- **A hostile page can still put false statements into an answer** for people who may read that page. The citation check proves where an answer points, not that it is true.
- Whether the real model ignores hidden instructions has not been measured. If it follows one, it still has only pages that the person may read.
- A page in the wrong folder is shown to the wrong people. The system cannot know that it is misplaced.
- Hard links are not detected. A hard link is a second name for the same file and looks like an ordinary page. One that is placed in an open folder shows a restricted file to everyone who may read that folder.
- **A black box in a PDF is not a redaction.** Text under a drawn box is usually still in the file, so people who may read the page can find it. Remove the text itself before you add the file.
- **A PDF can hold text that nobody sees**, such as white text on a white page. It is read like any other text, and it can carry instructions for the model. The same protections apply as for visible text.
- **Text outside the visible page is read too**, such as printer's notes.
- The process that reads PDFs is limited, but it is not a full sandbox. It runs as the same user as the loading command and could read the same files.
- Scanned PDFs and Office files are not read. They are left out and reported.

### File names

The folder in a page's path decides who may read it, so a misleading name could open a restricted page.

**What stops an attack**

- Names may use letters and digits of any language, spaces and a few signs, such as brackets, commas and hyphens. Invisible characters, characters that reverse the text, styled copies of letters and names that Windows reserves are refused.
- Names that climb out of the folder, unknown folders and excluded folders are refused.
- A folder name that only looks like a stricter rule is refused, and never gets the department of the wider folder. This covers upper and lower case, extra spaces, and look-alike letters from the Latin, Greek and Cyrillic alphabets. Excluded folders are protected in the same way.
- An access file with two rules that look the same is refused.
- The report of skipped pages shows unusual characters as codes, so a strange name cannot send control codes to the administrator's screen.

**Proof**

- `test_any_file_name.py::test_a_real_file_name_gets_its_department`, `::test_an_unsafe_name_is_refused_in_documents_and_in_rules`
- `test_any_file_name.py::test_a_name_that_looks_like_a_strict_rule_refuses_the_page`, `::test_a_strict_rule_in_another_case_refuses_the_page`, `::test_an_excluded_folder_is_excluded_in_every_spelling`
- `test_any_file_name.py::test_every_common_look_alike_letter_makes_a_repeat`, `::test_two_spellings_of_one_rule_are_a_repeat`
- `test_departments.py::test_invalid_or_excluded_paths_raise_value_error`
- `test_ingest.py::test_ingest_rejects_a_path_that_escapes_the_data_folder`
- `test_customer_manifest.py::test_a_strange_file_name_cannot_write_raw_characters_to_the_terminal`

**Still open**

- **A name that imitates another with an unusual alphabet or a visible accent can still get the department of the wider folder.** If `HR/Pay` is restricted and `HR` is open, a page in `HR/Páy` is open. An excluded folder can be imitated in the same way. The alphabets are listed in [ingestion](known-limits.md#ingestion).
- An accepted name can still spell out an instruction, and the model sees it. It arrives as data, like the page's text.

### Links

**What stops an attack**

- After company sign-in, the browser is sent only to the address in the settings. The link carries a ticket that works once, for 60 seconds, and is not a token.
- A sign-in that was started in one browser cannot be finished in another.
- The chat page keeps the sign-in in a cookie that no script can read. The browser does not send it when another website starts the request, and the service accepts it only together with a header that other websites cannot add.
- The browser runs only the chat page's own scripts and sends data only to this service, and no other website can show the page in a frame. A folder that holds anything but the finished page stops the start.
- An answer, a title and a section name hold no active link, picture or HTML tag when they leave the service. Hidden characters and terminal codes are removed.

**Proof**

- `test_company_sign_in.py::test_a_ticket_works_once`, `::test_a_ticket_lasts_one_minute`, `::test_a_ticket_is_not_a_token`, `::test_a_callback_from_another_browser_is_refused`
- `test_page_sign_in.py::test_the_cookie_is_protected`, `::test_the_cookie_alone_is_not_enough`, `::test_a_wrong_token_never_falls_back_to_the_cookie`
- `test_page_delivery.py::test_every_file_carries_the_strict_policy`, `::test_every_other_address_is_unknown`, `::test_a_folder_with_anything_else_stops_the_start`
- `test_source_text.py::test_a_passage_of_another_department_is_never_sent`, `::test_a_passage_that_the_answer_does_not_cite_is_not_sent`
- `ui/tests/questions.test.tsx`: "HTML, Markdown and addresses are shown as plain text and contact nobody", "an answer that arrives after signing out is shown to nobody"
- `test_safe_text.py::test_nothing_in_an_answer_is_a_link_a_picture_or_a_tag`, `::test_the_names_of_a_source_are_as_safe_as_the_answer`

**Still open**

- A hostile page could put a harmful web address into an answer. It arrives as plain text, but some programs turn an address into a link or load a preview of it. Our own chat page shows it as plain text and contacts nobody.
- Someone can send a colleague a ticket link that signs them in as the sender. See [service](known-limits.md#service).

### The model provider

**What stops an attack**

- The provider, Groq unless you choose another one, receives the question and at most ten passages that the person may read, with their titles and file paths. It does not receive the person's name or role.
- Its key is read from the environment and never appears in our error messages.
- A call ends after 8 seconds at most. A failure or an unfinished reply is reported as a failure, not as "not found".
- Only `MODEL_ADDRESS` can change the provider's address, and it must use `https` except on the same machine. The libraries' own settings, such as `GROQ_BASE_URL`, cannot send the key and the passages elsewhere, and `GROQ_LOG=debug` and the like cannot write the prompt to a log. A redirect is a failure and is never followed. Settings such as `GROQ_CUSTOM_HEADERS` cannot replace the key. An unknown provider stops the start. Proxy and certificate settings (`HTTPS_PROXY`, `SSL_CERT_FILE`) still apply, because company networks need them. A model on the same machine is never reached through a proxy, because that request is not encrypted. Whoever can change the server's environment can use them.

**Proof**

- `test_groq_client.py::test_the_prompt_is_sent_unchanged_as_one_user_message`
- `test_groq_deadline.py::test_no_part_of_an_error_contains_the_key`, `::test_every_slow_provider_ends_within_the_real_budget`
- `test_model_provider.py::test_an_unknown_provider_is_refused_and_never_replaced`, `::test_a_librarys_own_address_setting_is_ignored`
- `test_provider_address.py::test_a_redirect_is_a_failure_and_nothing_reaches_the_new_address`, `::test_the_librarys_header_setting_adds_no_key_and_changes_no_header`, `::test_a_request_to_this_machine_does_not_go_through_a_proxy`
- `test_provider_libraries.py::test_the_librarys_own_log_and_tracing_settings_do_not_copy_the_prompt`
- `test_api.py::test_provider_failure_is_service_unavailable`

**Still open**

- The provider can read everything it receives. Agreements on storage, training and location are not in place, and processing only in the EU cannot be promised.
- Removing personal data before sending is not built.
- Anthropic, OpenAI and self-hosted models can be chosen, but none has been tried with a live call. See [Settings](settings.md#the-model).

### Logs

**What stops an attack**

- Questions, sign-ins and sign-outs are recorded with the user, the time and the result. Repeated refusals are recorded once a minute. Requests with a missing, wrong or ended token, bad tickets, failed company sign-ins without a known user, and attempts while your provider cannot be used get at most five lines a minute for each kind, and the rest are counted, so these floods cannot fill the disk. While the log cannot be written, the service refuses new questions and the readiness check fails.
- The text of questions and answers is not stored unless you switch that on, with one exception below. Passwords and unknown names are never stored.
- Each line holds a fingerprint of the line before it, so a later change can be detected.
- A token or an answer is sent only after its record is on the disk.
- Each question is recorded with a fingerprint of the access file in use, so a change of the rules is visible.
- On Linux, only the account that runs the service can read the log files. On Windows, you must restrict their folder.

**Proof**

- `test_query_log.py::test_content_is_omitted_by_default_and_role_is_sanitized`
- `test_any_file_name.py::test_text_that_is_not_a_page_of_ours_is_counted_but_not_logged`
- `test_audit_log.py::test_a_changed_log_is_detected`, `::test_a_failed_sign_in_is_recorded_without_the_password`, `::test_an_unknown_name_is_not_stored`
- `test_api.py::test_query_log_failure_returns_service_unavailable`
- `test_anonymous_floods.py::test_a_flood_of_bad_requests_does_not_fill_the_audit_log`, `::test_the_log_tells_the_exact_number_of_failures`, `::test_an_outage_writes_few_lines_and_the_exact_number`
- `test_audit_log_gaps.py::test_a_killed_service_keeps_every_record_it_accepted`, `::test_no_reply_leaves_before_its_record_is_on_the_disk`, `::test_the_note_shows_what_the_chain_cannot`, `::test_a_refused_token_is_recorded`, `::test_a_flood_of_refused_tokens_does_not_fill_the_disk`
- `test_log_safety.py::test_the_service_is_not_ready_while_the_log_cannot_be_written`, `test_log_permissions.py::test_a_new_log_and_its_folder_are_private`

**Still open**

- Someone who can write to the log can rebuild all the fingerprints. The note from `verify-log`, kept on another computer, shows this for every record up to the note, but changes after the last saved note stay invisible. Copy the log to your own monitoring system. Sending it there automatically is not built.
- If the model writes a sentence in the form of one of your page names, as a citation, the log stores that sentence. See [service](known-limits.md#service).
- A flood of false passwords with random names still writes a line for each attempt. The proxy must limit requests per address.
- During a flood of bad tickets, the failed ticket of a real user may only be counted and have no line of its own.
- Log files are not encrypted. They hold user names and the file paths of the pages found.
- Seven older daily files are kept, and that number cannot be changed in the settings.

### Backups

Making, encrypting, restoring and deleting backups are **not built**, so there is no test.

The database is not encrypted either, and holds the text of every department. Anyone with a copy can read all of it, because the access filter works only inside the service. Until this is built, use encrypted disks and encrypted backups, and restrict who can reach them.

### Packages

**What stops an attack**

- Every Python package has one exact version and a fingerprint, and our automatic checks install nothing that differs.
- Known vulnerabilities are looked up on every proposed change and once a day.
- The tools in our automatic checks are fixed to exact versions. Changes are scanned for passwords and keys.

**Proof**

- `test_supply_chain.py::test_every_package_has_one_exact_version_and_a_hash`, `::test_every_ci_install_requires_hashes`, `::test_every_action_is_pinned_to_a_full_commit_hash`

**Still open**

- A vulnerability that nobody has published yet is not found.
- A list of components for your own checks (SBOM) is not built.
- One tool is downloaded without checking its fingerprint. See [build and supply chain](known-limits.md#build-and-supply-chain).

### The administrator

**What stops a mistake**

- A wrong access file or setting stops the service from starting. The message names the setting and never shows its value.
- Loading documents refuses an empty list, and refuses to remove more than 20% of the documents unless the administrator confirms it.

**Proof**

- `test_access_config.py::test_a_wrong_file_stops_every_program_that_uses_it`
- `test_startup.py::test_a_wrong_setting_stops_startup_and_is_named`
- `test_ingest_removal.py::test_an_empty_manifest_is_refused_whatever_the_limit`, `::test_removing_more_than_the_limit_is_refused_and_changes_nothing`

**Still open**

- **Nothing in the software stops a dishonest administrator.** They can read the database, the logs and the secrets, and the command-line tool lets them ask as any role. `ask --role` leaves no record in the audit log.
- Changes to documents and access rules are not recorded in the log. Approval by a second person is not built.

## Before you load real data

1. Have an outside company test the security of the complete installation, and fix what it finds.
2. Put a proxy in front that encrypts connections, limits requests per address, limits how long the headers of a request may take, and blocks the three description pages. Block `/admin` there too, for everyone outside the administrators' network.
3. Use company sign-in, test it with your real provider, and leave local accounts off.
4. Encrypt the disks and the backups, and limit who can sign in to the server.
5. Copy the log to your own monitoring system.
6. Agree in writing with the model provider on storage, training and location.
7. Check the access file and the folders with the owner of each department.
