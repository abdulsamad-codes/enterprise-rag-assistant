# Known Limits

Gaps in the current code (as of iteration 1). Design-level limitations of version 1 are in [section 11 of the design](02-design.md#11-known-limitations-and-version-2-roadmap).

## Ingestion

- `ingest` does not verify the `sha256` column of the manifest, so a changed page is loaded without warning.
- A missing page stops `ingest` partway. Pages processed before it are already stored. Re-running after the page is added completes the load.
- `ingest` without a `data/` folder stops with a raw Python error, not a friendly message.
- There is no `documents` table, `get_checksum` or `delete_document`, so every run re-reads every page.
- A page removed from the manifest keeps its old chunks in the database.

## Chunking

- Chunks under 20 words are not merged.
- A paragraph longer than the 300-word soft limit is not split, because sections are split only at empty lines. Code fences are ignored there, so an empty line inside a long code block can split the block.
- Chunk titles are not searchable: BM25 indexes only the chunk text, not the `title` field.
