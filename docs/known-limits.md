# Known Limits

Gaps that remain in the current code. Design-level limitations of version 1 are in [section 11 of the design](02-design.md#11-known-limitations-and-version-2-roadmap).

## Ingestion

- A missing page, or a listed PDF that can no longer be read, stops `ingest`. The other pages then keep their old text. The next run reads all changed pages again, which can take long with many PDFs.
- All changed pages are held in memory and saved in one step. The service waits while they are written: 1.8 seconds on a development laptop when 18,000 chunks were replaced at once. More was not measured.
- With embeddings on, the vectors are made after the texts are saved. If that step fails, the new texts are already in service, pages without a vector are found by keywords only, and the service cannot start again until `ingest` succeeds.
- Only PDFs that contain text are loaded. Scanned, password-protected and damaged PDFs are left out, and the manifest report gives the reason. A PDF in which only some letters come out wrong can still be accepted, and search then misses the broken words.
- A run that stops on a missing page or a checksum mismatch has already removed the pages that left the manifest or changed department. A page with a new department stays hidden from everyone until it can be loaded. This is deliberate, so that withdrawn access never waits for an unrelated repair, but the command does not report those removals when it fails. Pinned by `tests/test_ingest_removal.py::test_a_page_is_removed_even_when_another_page_cannot_be_loaded`.
- `ingest` repairs a stored page that has a wrong department label or has lost all its text. It does not notice a page that lost only some of its chunks, which can only happen if something else edits or damages the database. No test records this. Delete the database file and run `ingest` again to repair it.
- Ingestion accepts duplicate manifest paths. It should reject them before storing chunks. Recorded by `tests/test_known_gaps.py::test_duplicate_manifest_paths_are_rejected_before_storage`.
- A file name that contains the zero-width non-joiner (U+200C), as some Urdu and Persian names do, is refused like every other invisible character. The page is left out, and the manifest report lists it. Rename the file to include it. Pinned by `tests/test_any_file_name.py::test_an_unsafe_name_is_refused_in_documents_and_in_rules`.
- Look-alike letters are recognised in the Latin, Greek and Cyrillic alphabets, chosen from Unicode's confusables list, version 18.0.0. A folder name that only looks like a stricter path rule or an excluded path is refused. Other alphabets, such as Armenian, Cherokee, Coptic and Hebrew, are not covered, apart from a few Arabic and Urdu letters. A folder name that uses their letters to imitate a strict rule still gets the wider one. Ordinary letters and digits stay different from each other, so `Pay1` and `Payl` are two names, as are names with `rn` and `m`. A name with a visible accent, such as `Páy`, is also a different name from `Pay`, so it gets the wider rule. Covered letters are pinned by `tests/test_any_file_name.py::test_every_common_look_alike_letter_makes_a_repeat`; the missing alphabets are not recorded by a test.
- If two `ingest` runs overlap, the one that started last wins, and the older one stops with an error. If the newer one then fails, nobody finishes the work, so run `ingest` again.
- Every `ingest` writes a run number into the database file, even when no page changed. The running service therefore reads the documents again each time, and with search by meaning on it builds its whole index again.

## Chunking

- **Run `ingest` once after updating to chunking version 6.** Pages stored before it keep their old chunks until then. That run chunks every page again, and later runs skip unchanged pages as usual. With embeddings on, it also makes every vector again: about 25 minutes were measured for 22,292 chunks. Until it finishes, answers can mix old and new chunks. The service does not start on a database from before page numbers or section names until `ingest` has run once.
- A Markdown page without a `title` in its front matter is named after its first main heading, or else its file, so a poor heading or file name gives a poor title. Text above the first heading is cited without a section. A chunk made of several short sections names only the one with most of its words.
- Chunks are numbered within their document, so chunking it again can move the numbers. A chunk ID in an older log may then point to different text.
- A chunk can exceed the 300-word limit, but never 1,000 words. A code block or a single line of up to 1,000 words stays whole, and a piece under 20 words joins its neighbour even when that passes 300 words.
- A code block over 1,000 words is cut between lines into pieces of up to 300 words, so a later piece may not show that it is code. A single line over 1,000 words is cut between words.
- In scripts without spaces between words, such as Chinese, Japanese and Thai, every two letters count as one word, and so do Korean ones. This is an estimate: a real word can be shorter or longer.
- A chunk over 12,000 bytes is cut at a paragraph, a line, a sentence or a space, and inside a word only if there is nothing else. A long string without spaces, such as encoded data, therefore becomes many chunks that nobody can search for. A sentence is recognised by its marks, so an abbreviation such as "No. 5" can be cut in two.
- **Pictures stored as text are dropped when a Markdown page is loaded.** Only the address goes (`data:...;base64,...`); the description of the picture and all text around it stay. This covers `![map](...)`, definitions such as `[map]: ...`, and `src=` in HTML, in code examples too. A link to a file stored this way loses its address as well. Other ways to write a picture as text, such as `data:image/svg+xml,...` without `base64`, stay. If the end of an HTML picture that goes over several lines is missing, only its first line is dropped.
- A page title over 200 characters is cut, because every chunk of the page repeats it.
- A long table is cut between rows, and only the first piece keeps the header row. A later piece may not say what its columns mean.

## Search

Search compares words by a shortened form, so "policies" finds "policy". The rules are in `word_form` in `src/retrieval/tokenizer.py`. They work on spelling, not meaning, which leaves these limits.

- Some unrelated words share a form, so a question about one also finds the other. Found in the handbook pages: new/news, past/paste, main/Maine, state/stats, unit/united, plan/plane, human/humane, moral/morale, rational/rationale, suit/suite, strip/stripe, them/theme, globe/glob and income/incoming. Some French words are joined too, such as intern/interne and fair/faire.
- Some related words do not match each other: "use", "using" and "used" are three different words to search, as are "control" and "controlled", and "box" and "boxes".
- A page title is searched together with every chunk of its page, but other front matter fields, such as `description:`, are not searchable.

Search finds pages in any language. This says nothing about how well the model answers in that language. It leaves these limits.

- Accents are ignored, so words that differ only by an accent find each other, such as French "côte" (coast) and "cote" (rating). A German "ü" matches "u", but not "ue".
- Word endings are matched for English and for six common Urdu endings: "چھٹی" (leave) finds its plural "چھٹیاں". In other languages, a different form of a word is usually a different word to search. Arabic and Persian words with the same last letters are shortened too.
- Urdu nouns such as "راستہ" (way), "راستے" and "راستوں" find each other only if they are in `src/retrieval/urdu_words.txt`. Without a line there, "کمرہ" (room) does not find "کمرے". A plural in "‑وں" that could belong to two words finds only one of them, chosen by a reader: "دوروں" finds "دورہ" (visit), not "دور" (era), and "عملوں" finds "عمل" (action), not "عملہ" (staff). To add a noun, write a line in that file and restart the service.
- The Urdu ending "‑ات" is not matched yet, so "اختیار" (authority) does not find "اختیارات".
- A word joined to "ہیں" (are) without a space is recognised only if it is in the same file, as "مقررہیں" is.
- The Urdu letters "ھ" and "ہ" count as one, because many people type one for both. A few different words therefore find each other, such as "کہا" (said) and "کھا" (eat).
- Urdu written in Latin letters (Roman Urdu) is not supported. "chutti" finds only pages with that same spelling, not "چھٹی" (leave) or "chhutti". Support is planned after the first production release.
- A word written with U+200C, as in Persian and Urdu, matches its joined spelling, but not the same word typed with a space.
- Chinese, Japanese, Korean, Thai, Lao, Burmese and Khmer text is searched by pairs of neighbouring letters, not by real words. A pair can cross two words, so an unrelated page can match weakly.
- Very long questions in these scripts are slow when many people ask at once. With 40,000 chunks of generated Chinese text on a development laptop, ten users each sending 2,000 characters at the same time had a p95 of 2.3 to 2.5 seconds, over the 1-second target of NFR-13. One such user took at most 0.24 seconds, and ten users asking ordinary questions took 0.47 to 0.57 seconds. No real Chinese pages were measured.
- A question of one letter in those scripts finds that letter only where it stands alone, not inside longer text.
- Simplified and traditional Chinese characters do not match each other.

Search by meaning (`docs/09-embeddings-design.md`) does not have this limit. It is off unless `EMBEDDINGS_ENABLED` is `1`.

- It always finds something. Even a question without words, such as "?!", gets the closest pages the person may read, and both go to the model provider. Today such a question finds nothing and never leaves the server.

### Search by meaning, measured

Measured without a language model on a development laptop, on mains power. Each question asks for one right page among ten results. The mixed collection holds the 14 pages of the Urdu set, the 190 handbook pages and four real Urdu PDFs. Only questions that have an answer are counted.

| Questions | Right page found, off | Right page found, on | Right page first, off | Right page first, on | Got worse |
| --- | --- | --- | --- | --- | --- |
| 24 English, handbook | 24 | 24 | 22 | 24 | 0 |
| 24 English, mixed collection | 24 | 24 | 21 | 24 | 0 |
| 28 Urdu, their own 14 pages | 25 | 28 | 23 | 22 | 1 |
| 28 Urdu, mixed collection | 24 | 25 | 22 | 20 | 3 |

| Handbook, 3,481 chunks | Off | On |
| --- | --- | --- |
| First `ingest` | 3.3 s | 236 s |
| `ingest` when no page changed | not measured | 2.6 s |
| Loading the model and the index at the start | 0.6 to 0.7 s | 3.2 to 3.5 s |
| Memory while searching | about 35 MB | about 780 MB, at most 920 MB |
| Search, p95 for one user | 1.5 to 1.9 ms | 15 to 21 ms |
| Search, p95 for ten users | 2 to 4 ms | 65 to 227 ms |

- **It stays off by default.** For Urdu it finds one page more in the mixed collection, but puts fewer right pages first, and one question loses its page: the one that says "اسکالرشپ" where the page says "وظیفہ".
- It lets an Urdu question find an English page: 3 of 3 in the small set, but only 1 of 3 in the mixed collection.
- The sets are small, so one or two questions prove little. In an earlier trial with 1,551 pages the gain was larger (`docs/09-embeddings-design.md`, section 1). Measure again with the customer's own files before switching it on.

## Generation

Text from a page or a question can no longer break out of its place in the prompt; `tests/test_prompt_structure.py` proves it. These limits remain.

- The model can still follow an instruction written inside a page. This cannot open a page the user may not read, because access is decided before the model is called, but it can make the answer wrong.
- The citation check proves that a cited chunk was given to the model, not that the chunk supports the answer.
- There is no minimum search score. A weak match is still sent to the model, which then has to say that the documents do not answer the question.
- The model itself says whether it could answer. If it says yes, cites a page and then writes that it does not know, that text is shown as an answer.
- The prompt asks for an answer in the language of the question. Whether the model obeys can only be seen with a real model. That has been tried with 12 English questions, and not with Urdu or Roman Urdu. The reply "not found" is always in English; a chat page can translate it by the field `found`.
- The quality of the answers has not been measured, in English or in any other language. The evaluation is built (`eval/run_evaluation.py`), but only one small run with a real model was made: 6 of 8 answers were judged correct, and 4 of 4 questions without an answer were refused. That is too few to prove anything.
- Search in Urdu is measured with only 33 questions and 14 invented pages (`eval/run_urdu.py`). A question that uses another word than its page may not find that page first: "اسکالرشپ" for "وظیفہ" (scholarship) finds it third. An Urdu question does not find an English page by keyword search. What search by meaning changes for these questions is measured under "Search by meaning, measured".
- A model call that takes longer than 8 seconds is stopped, and the user gets an error instead of a late answer. One attempt may use all of that time, so a connection that hangs is not tried again.
- A reply may have at most 3,000 tokens. A model that thinks before it answers uses up part of them, so a long answer can be cut off, and the user then gets an error. The number comes from the speed the provider publishes, not from a measurement. It must be checked with the real model.
- **No live call has been made to Anthropic or OpenAI.** Their real libraries were tested only against a server on the same computer. Whether their models answer well, within 8 seconds and 3,000 tokens, is unknown.
- **Models from Anthropic and OpenAI are always asked to think little ("low").** Some models may refuse this. The service still starts, because it does not call the model then, but every question ends with an error.
- **The first question to Anthropic or OpenAI may be slower,** because the provider prepares the form of the reply then. If that takes the call past 8 seconds, the user gets an error.
- **What a provider keeps is outside our control.** By default, Groq and OpenAI can keep questions and passages for up to 30 days to investigate abuse, and some Anthropic models require 30 days. Flagged content can be kept longer. The customer must check the provider's terms; [Settings](settings.md#the-model) links to them.
- **No self-hosted model server has been tried.** Ollama and vLLM document the Responses API that we use, but whether they follow the form of the reply and the setting for thinking is unconfirmed. Other servers are unconfirmed altogether. The limit of 8 seconds also holds for a model on slow hardware.
- The evaluation, the latency benchmark and the load test still know only Groq, so they cannot measure another provider yet.
- A passage of more than 12,000 bytes, its ID and title included, is never sent to the model. Pages are cut to that size when they are loaded, so this only happens to a page stored before version 6 of the chunking rules, until `ingest` has run.
- When the passages found for a question do not fit into 36,000 bytes together, the lowest-ranked ones are left out. Three passages of the largest size already fill that space. The command line says so and the query log names them, but the API reply does not.
- Hidden characters are removed before the model sees a text, so some emoji look plainer, and the flags of England, Scotland and Wales become a black flag. The invisible marks that Urdu, Persian and emoji need are kept, so a message could still be hidden with those.
- Links, pictures and HTML tags in an answer are made inactive by adding a space. Code can gain a space too: `List<String>` becomes `List< String>`. A plain web address stays as it is, and some programs make it clickable or load a preview of it.

## Markdown

- A quoted whitespace-only title is returned as a title. It should be treated as missing. Recorded by `tests/test_known_gaps_markdown.py::test_whitespace_only_quoted_title_is_missing`.
- A shorter backtick fence can close a longer fence. A shorter fence inside the example should leave it open. Recorded by `tests/test_known_gaps_markdown.py::test_shorter_backtick_fence_inside_example_does_not_end_it`.
- A fence with an info string can close an open fence. It should remain inside the example. Recorded by `tests/test_known_gaps_markdown.py::test_fence_with_info_string_does_not_close_an_open_example`.
- A link-only line with parentheses in its URL counts as words. It should contribute no real words. Recorded by `tests/test_known_gaps_markdown_links.py::test_link_only_line_with_parentheses_in_url_has_no_real_words`.
- Numbered link-only lines count toward the page minimum. They should contribute no real words. Recorded by `tests/test_known_gaps_numbered_links.py::test_numbered_link_only_line_does_not_count_toward_page_minimum`.

## Command line

- The CLI calls `reconfigure` on stdout even when it is a text buffer without that method. Search output should work with such buffers. Recorded by `tests/test_known_gaps.py::test_search_output_can_be_redirected_to_a_text_buffer`.
- Ask help does not list supported roles. It should list them. Recorded by `tests/test_known_gaps_cli_help.py::test_ask_help_lists_supported_roles`.
- An unknown role error does not list supported roles. It should suggest them. Recorded by `tests/test_known_gaps_cli_help.py::test_unknown_role_error_suggests_supported_roles`.

## Service

These are not recorded by any test. They were found by review, so there is no runnable specification for them yet.

- Someone who knows a colleague's name can keep them from signing in by failing ten times every 15 minutes. Company sign-in (FR-16) removes this when local accounts stay off.
- The rule against common passwords is short and built in. It does not check leaked passwords or the username, so it does not fully meet NIST SP 800-63B-4. Choose several unrelated words, and never a password that is used somewhere else.
- The rules for a new password work only in the `hash-password` command. A hash does not show how long its password was, so nobody can see that an older hash, or one made with another tool, belongs to a short password. Make a new hash for every local account whose password may be short.
- Only hashes with exactly our Argon2id settings are accepted. A stronger hash is refused too, and if we raise the settings later, every local password needs a new hash before the service starts.
- A hash in which one letter was replaced by another valid letter cannot be recognised as damaged. The service starts, and that user is told that the password is wrong.
- A ticket from company sign-in is not tied to the browser that receives it. Someone could send a colleague a link with their own fresh ticket, and the colleague would then be signed in as the sender. It gives no access to the colleague's documents, and works once within 60 seconds. The interface should show who is signed in.
- Live tokens are remembered in memory, so a restart signs everyone out, and a second API worker would refuse tokens issued by the first. Version 1 runs one worker.
- Ending a person's access (`/admin/end-access`) does not stop a question that is already being answered. It may still finish, a few seconds later.
- The administrator must know the person's exact ID, as the audit log shows it. A local name that does not exist gives an error. A mistyped company ID cannot be recognised, because the service has no list of company users: the reply then shows 0 tokens and 0 tickets. A person who is not signed in gives the same reply.
- The audit log shows only the first 64 characters of an ID. For a longer one, take the full ID from the provider.
- Ending access does not close the account. Close it at the company's provider first, or the person can sign in again. A local account must also be removed from `API_USERS_JSON`, or it works again after the next start.
- What an administrator ended is remembered in memory. A restart ends every token anyway, but it also forgets that sign-ins which had already begun must be refused. Someone who started a company sign-in less than 10 minutes before could then still finish it, if the provider accepts it.
- The service does not check from which network an administrator's key is used. The proxy must block `/admin` for everyone outside the administrators' network.
- Failed sign-ins are limited per name, not in total. A flood of false passwords with random names still writes a line for each attempt, so the proxy in front of the service must limit requests per address.
- Bad tickets, wrong administrator keys, failed company sign-ins without a known user, and attempts while the company's provider cannot be used write at most five lines a minute for each kind. The rest are counted in `not_logged` on a later line of the same kind, so the lines plus `not_logged` give the exact number. A line that only brings the number has no request ID, and is written when the minute is over or the service stops. The number is kept in memory, so it is lost if the service crashes, or stops while the log cannot be written.
- During such a flood, the failed ticket of a real user may have no line of its own. It is only counted, so their request ID may be missing from the log.
- There is no shared limit on bad tickets. It would also refuse real users with a good ticket, so anyone could stop company sign-in for everybody by sending bad ones. Guessing a ticket is not a realistic attack: each one is long and random, works once and ends after 60 seconds.
- A request body must arrive within 10 seconds (`LIMIT_REQUEST_BODY_SECONDS`). The service has no such limit for the headers, because it never sees a request whose headers are only half sent. The proxy in front must limit how long the headers may take, or someone can hold many connections open.
- The sign-in line does not stop a flood either. False sign-ins with many names can fill it, and real users of the same way to sign in are then refused until the flood ends. Password sign-in and company sign-in have a line each, so one does not block the other. By default 500 people can wait in each, up to 1,000 in total, for at most 10 seconds.
- A company user may wait in the line twice: once before going to the provider and once when coming back. If the line is full at the second step, they have to start again.
- The query log can store a sentence that is shaped like one of our pages. A removed citation is logged when it ends in `.md` or `.pdf` plus a chunk number and a path rule covers it, so `finance/The CEO earns 5 million.md#000` is stored although no such page exists. Other text is only counted.
- One audit log file belongs to one process. During an update, stop the old service before starting the new one, or the new one refuses to start.
- The lock on the audit log has not been tested on a network folder. Keep `QUERY_LOG_PATH` on a disk of the server itself.
- Without a saved note, `verify-log` cannot see a change to the newest record until another follows it, the removal of records at the beginning or the very end, or a chain that somebody rebuilt. It says so, and shows the times of the first and last record to compare.
- The note that `verify-log` prints finds such changes only up to its own record, so changes after the last saved note stay invisible. Save a new note regularly, on a computer that the people with access to the log cannot change. Old log files are deleted after some days, and a note from before the oldest record cannot be checked any more.
- Cutting the newest line of the audit log in half by hand looks the same as a crash. The next start removes the rest and writes a `log_repaired` record, and `verify-log` says how often that happened. If the disk is full at that start and the service stops again before there is room, the record of the repair is lost.
- On Windows, the audit log cannot start a new file while another program, such as a backup, has the current one open. The service goes on in the same file and tries again about once a minute, when there is something to record. That file then covers more than one day, so its records are kept longer. An old file that is open when it should be deleted stays until the next daily change.
- The audit log shows which access rules applied to a question only as a fingerprint of the access file, not the rules themselves. Without a saved copy of that version of the file, nobody can tell what it allowed. A change to a comment gives a new fingerprint too. The demo rules are recorded as `demo`, whatever version of the program is in use. Sign-in records do not hold the fingerprint.
- A token or an answer is sent only after its record is stored on the disk. This was tested with a service that is killed, not with a real power cut, and a disk that reports data as stored too early can still lose the newest records. Refused sign-ins that are only counted and refused tokens do not wait for the disk, because nobody was given anything.
- After a company sign-in, the one-time code and the ticket are for a moment part of an address. The service leaves that part out of its own output, but a proxy in front of it may log full addresses. Set the proxy to leave out everything after the `?`. A ticket works once and for at most 60 seconds.
- If the disk does not store a record within 1.5 seconds, the request is refused. The record may still be written afterwards, so the log can show a success that the person never received.
- The command `ask --role` leaves no record in the audit log. Whoever can run it can also read the database directly, so give access to the server only to administrators.
- The audit log does not store the network address of a caller, because it is personal data. To find it, let the proxy log the `X-Request-ID` header of our replies next to the address: the same ID is in the audit log. In a flood, only the requests with a line of their own can be found this way.
- On Windows, the audit log gets the access rights of its folder, so every account that can open the folder can read it. Restrict the folder of `QUERY_LOG_PATH` to the account that runs the service. On Linux the service restricts the files itself, but not a folder that already exists.
- `/health/ready` reports a log that cannot be written only after the first write has failed, so a full disk is not noticed before somebody signs in or asks.
- Usage limits are counted in memory, so a restart sets the daily token counts back to zero. A question already being answered can take a user slightly past the daily limit, because its size is only known afterwards. A model call that brings no reply is not counted.
- A concurrent writer can make `/health/ready` report `unavailable` for a healthy service. The probe opens its own read-only connection on every request; with SQLite's default rollback journal a writer holding an exclusive lock can delay or refuse that read, and the caught `sqlite3.Error` becomes a 503. Traffic may pause for a moment. A supervisor must use `/health/live` to decide on restarts, which this does not affect.

### Many documents

After an `ingest`, the service updates its search index with only the changed chunks. These times were measured with generated chunks on a development laptop that had little free memory. They are not a promise for a server.

| Chunks | Full build at the start | One page changed, before | One page changed, now | About 8% of the pages changed, now |
| --- | --- | --- | --- | --- |
| 3,500 | 0.6 s | 0.6 to 0.8 s | 0.14 to 0.16 s | 0.3 s |
| 35,000 | 3.6 to 6.1 s | 4.4 to 4.8 s | 0.8 to 0.9 s | 2.1 s |

- The index is still built again in full when more than 10% of the chunks changed, when an update fails, and always when search by meaning is on.
- A very large change can take over 8 seconds. The old copy answers for up to 50 seconds after it was last confirmed. After that a question waits at most 8 seconds and then gets "unavailable", while the load goes on. This can happen to the first question after a quiet time. Calling `/health/ready` regularly starts the load earlier.
- With 100,000 chunks, a full build after a change was not measured, because the laptop had too little free memory. The first build took 14.3 seconds.
- Every keyword search makes a list as long as the number of all chunks. With 100,000 chunks it costs about 5 ms of a typical search of 44 to 51 ms, so we left it. Ten users asking at the same time had a p95 of 0.92 to 1.04 seconds there. NFR-13 allows 1 second, but only promises it for 40,000 chunks. With 35,000 chunks it was at most 0.41 seconds.

## Chat page

- The page's own texts are in English only. Questions, answers and passages in Urdu are shown from right to left, but in the computer's own typeface.
- A passage shows the raw text of the document: a heading starts with `##`, and a table is written with `|` signs.
- Questions and answers are kept only in the page. A reload removes them.
- It is tested in Chrome only, in two window sizes. Edge, Firefox, Safari and real phones have not been tried.
- **Too little free memory can stop sign-in.** On a laptop with 8 GB and other programs open, a right password once got the reply that the service was unavailable, while two browsers were being tested at once. With one browser it did not happen again. The likely cause is that checking a password needs memory for a moment. Close other programs before a demonstration.
- Without `https`, signing in on the page works only at `http://localhost`, on the computer that runs the service.
- The service sends the page's files uncompressed. A proxy in front can compress them.

## Build and supply chain

Found by review; no test records it.

- CI never runs the real embedding model, because it does not download it. The Linux job installs the model's packages and tests the search with a small stand-in, including who may see what. The Windows job goes without the packages. The tests that need the real model are skipped in both. Run them by hand after a change to the model, its packages or `src/retrieval/embeddings.py`.
- The Gitleaks action downloads the Gitleaks program (8.24.3) when it runs and does not check its hash, read in the action's source at v3.0.0. Pinning the action to a commit does not cover the download, so a swapped file would run in the secret-scan job. That job's token can only read the code and pull requests. The fix is to download a fixed version ourselves and compare its SHA-256 hash first.

## Storage

- A document can contain chunks with conflicting department labels. Replacement should reject mixed labels and preserve the old chunks. Recorded by `tests/test_known_gaps_storage.py::test_document_cannot_mix_department_labels`.
- `ingest` does not repair a damaged vector. A stored vector with impossible numbers or the wrong size is refused with its chunk named, but the page still counts as current, so the next `ingest` leaves it as it is. To repair it, delete the database file and run `ingest` again. Until then the service does not start, or stops answering if it was running. This matters only with search by meaning switched on.
- A wrong `EMBEDDINGS_ENABLED` or `EMBEDDINGS_MODEL_DIR`, or a missing or damaged model file, stops `ingest` before it changes anything. Pages that left the manifest are then still served, and the error says so. Correct the setting and run `ingest` again. To remove a withdrawn page at once, stop the service.
- With search by meaning on, a page without current vectors is found only by its words until `ingest` has finished. Run `ingest` with the same settings as the service: without them it makes no vectors for changed pages, and the service then refuses its next start.
- The running service reports four things only in its own output, not in the audit log: how many pages have an outdated department label, how many have no current vectors, the type of error when a search fails, and the type of error when an update of the search index fails and it is built again in full. The two numbers are written only when they change. It never names pages. Run `ingest` to correct them. `/health` does not show the numbers, because anyone can read that address. If nobody reads or keeps the server's output, nobody is told.
