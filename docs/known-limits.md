# Known Limits

Gaps that remain in the current code. Design-level limitations of version 1 are in [section 11 of the design](02-design.md#11-known-limitations-and-version-2-roadmap).

## Ingestion

- A missing page stops `ingest` partway. Pages processed before it are already
  stored. Re-running after the page is added completes the load.
- A run that stops on a missing page or a checksum mismatch has already removed the pages that left the manifest. This is deliberate, so that withdrawn access never waits for an unrelated repair, but the command does not report those removals when it fails. Pinned by `tests/test_ingest_removal.py::test_a_page_is_removed_even_when_another_page_cannot_be_loaded`.
- Ingestion accepts duplicate manifest paths. It should reject them before storing chunks. Recorded by `tests/test_known_gaps.py::test_duplicate_manifest_paths_are_rejected_before_storage`.
- A malformed manifest header is accepted as an empty manifest. It should raise `ValueError` and preserve the existing store. Recorded by `tests/test_known_gaps_manifest_schema.py::test_malformed_manifest_is_rejected_without_changing_the_store`.
- A missing manifest can leave a new empty database behind. The command should leave no new database when the manifest is missing. Recorded by `tests/test_known_gaps_ingest_artifacts.py::test_missing_manifest_does_not_leave_a_new_database`.
- A missing data folder raises a Python error through the CLI. The command should return a nonzero code and write a useful error to stderr. Recorded by `tests/test_known_gaps.py::test_missing_data_folder_produces_a_cli_error`.
- An invalid database file raises an uncaught SQLite error. The command should return a nonzero code and write a useful error to stderr. Recorded by `tests/test_known_gaps_cli_failures.py::test_invalid_database_returns_a_clean_error`.
- A file name that contains the zero-width non-joiner (U+200C), as some Urdu and Persian names do, is refused like every other invisible character. The page is left out, and the manifest report lists it. Rename the file to include it. Pinned by `tests/test_any_file_name.py::test_an_unsafe_name_is_refused_in_documents_and_in_rules`.
- Look-alike letters are recognised in the Latin, Greek and Cyrillic alphabets, chosen from Unicode's confusables list, version 18.0.0. A folder name that only looks like a stricter path rule or an excluded path is refused. Other alphabets, such as Armenian, Cherokee, Coptic and Hebrew, are not covered, apart from a few Arabic and Urdu letters. A folder name that uses their letters to imitate a strict rule still gets the wider one. Ordinary letters and digits stay different from each other, so `Pay1` and `Payl` are two names, as are names with `rn` and `m`. A name with a visible accent, such as `Páy`, is also a different name from `Pay`, so it gets the wider rule. Covered letters are pinned by `tests/test_any_file_name.py::test_every_common_look_alike_letter_makes_a_repeat`; the missing alphabets are not recorded by a test.

## Chunking

- **Run `ingest` once after updating to chunking version 3.** Pages stored before it keep their old chunks until then. That run chunks every page again, and later runs skip unchanged pages as usual. Until it finishes, answers can mix old and new chunks. Since page numbers were added, the service does not start on an older database until `ingest` has run once.
- Chunks are numbered within their page, so chunking a page again can move the numbers. A chunk ID in an older log may then point to different text.
- A chunk can exceed the 300-word limit, but never 1,000 words. A code block or a single line of up to 1,000 words stays whole, and a piece under 20 words joins its neighbour even when that passes 300 words.
- A code block over 1,000 words is cut between lines into pieces of up to 300 words, so a later piece may not show that it is code. A single line over 1,000 words is cut between words.
- In scripts without spaces between words, such as Chinese, Japanese and Thai, every two letters count as one word, and so do Korean ones. This is an estimate: a real word can be shorter or longer.
- A long string without spaces in any other script, such as encoded data, counts as one word and can form a very large chunk.
- A long table is cut between rows, and only the first piece keeps the header row. A later piece may not say what its columns mean.

## Search

Search compares words by a shortened form, so "policies" finds "policy". The rules are in `word_form` in `src/retrieval/tokenizer.py`. They work on spelling, not meaning, which leaves these limits.

- Some unrelated words share a form, so a question about one also finds the other. Found in the handbook pages: new/news, past/paste, main/Maine, state/stats, unit/united, plan/plane, human/humane, moral/morale, rational/rationale, suit/suite, strip/stripe, them/theme, globe/glob and income/incoming. Some French words are joined too, such as intern/interne and fair/faire.
- Some related words do not match each other: "use", "using" and "used" are three different words to search, as are "control" and "controlled", and "box" and "boxes".
- A page title is searched together with every chunk of its page, but other front matter fields, such as `description:`, are not searchable.

Search finds pages in any language. This says nothing about how well the model answers in that language. It leaves these limits.

- Accents are ignored, so words that differ only by an accent find each other, such as French "côte" (coast) and "cote" (rating). A German "ü" matches "u", but not "ue".
- Word endings are matched for English only. In other languages, a different form of a word is usually a different word to search.
- A word written with U+200C, as in Persian and Urdu, matches its joined spelling, but not the same word typed with a space.
- Chinese, Japanese, Korean, Thai, Lao, Burmese and Khmer text is searched by pairs of neighbouring letters, not by real words. A pair can cross two words, so an unrelated page can match weakly.
- Very long questions in these scripts are slow when many people ask at once. With 40,000 chunks of generated Chinese text on a development laptop, ten users each sending 2,000 characters at the same time had a p95 of 2.3 to 2.5 seconds, over the 1-second target of NFR-13. One such user took at most 0.24 seconds, and ten users asking ordinary questions took 0.47 to 0.57 seconds. No real Chinese pages were measured.
- A question of one letter in those scripts finds that letter only where it stands alone, not inside longer text.
- Simplified and traditional Chinese characters do not match each other.

## Generation

Neither is recorded by a test. Both were measured against `build_prompt` while completing the traceability matrix, not reasoned about.

- The closing document marker is stripped from chunk text and title by a single-pass exact-case `str.replace`, so a nested tag survives it. A chunk containing `</doc</documents>uments>` yields a prompt with two real `</documents>` markers, letting a page end the documents block early. Access control is unaffected: it is enforced before retrieval, so an escaped block can only reach chunks the role was already permitted.
- A differently-cased closing tag, `</DOCUMENTS>`, is passed through untouched. It is not a literal duplicate of the marker, so it does not end the block for a case-sensitive reader, but a model may still read it as one.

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

- Questions asked while an ingestion is running can be answered from a mix of old and new documents. The service follows every committed change, and ingestion commits one document at a time. The mix disappears within a minute of the run finishing, but remains after a run that failed part way. FR-24 covers this.
- Someone who knows a colleague's name can keep them from signing in by failing ten times every 15 minutes. Company sign-in (FR-16) removes this when local accounts stay off.
- A ticket from company sign-in is not tied to the browser that receives it. Someone could send a colleague a link with their own fresh ticket, and the colleague would then be signed in as the sender. It gives no access to the colleague's documents, and works once within 60 seconds. The interface should show who is signed in.
- Live tokens are remembered in memory, so a restart signs everyone out, and a second API worker would refuse tokens issued by the first. Version 1 runs one worker.
- Failed sign-ins are limited per name, not in total. A flood of attempts with random names is logged line by line, so the proxy in front of the service must limit requests per address.
- The query log can store a sentence that is shaped like one of our pages. A removed citation is logged when it ends in `.md` plus a chunk number and a path rule covers it, so `finance/The CEO earns 5 million.md#000` is stored although no such page exists. Other text is only counted.
- `verify-log` cannot see a change to the newest record until another follows it, or the removal of records at the very end.
- Usage limits are counted in memory, so a restart sets the daily token counts back to zero. A question already being answered can take a user slightly past the daily limit, because its size is only known afterwards. Failed model calls are not counted.
- A concurrent writer can make `/health/ready` report `unavailable` for a healthy service. The probe opens its own read-only connection on every request; with SQLite's default rollback journal a writer holding an exclusive lock can delay or refuse that read, and the caught `sqlite3.Error` becomes a 503. Traffic may pause for a moment. A supervisor must use `/health/live` to decide on restarts, which this does not affect.

## Build and supply chain

Found by review; no test records it.

- The Gitleaks action downloads the Gitleaks program (8.24.3) when it runs and does not check its hash, read in the action's source at v3.0.0. Pinning the action to a commit does not cover the download, so a swapped file would run in the secret-scan job. That job's token can only read the code and pull requests. The fix is to download a fixed version ourselves and compare its SHA-256 hash first.

## Storage

- A document can contain chunks with conflicting department labels. Replacement should reject mixed labels and preserve the old chunks. Recorded by `tests/test_known_gaps_storage.py::test_document_cannot_mix_department_labels`.
