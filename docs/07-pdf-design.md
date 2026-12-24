# PDF support: design

**Status:** draft for review. Nothing here is built. | **Covers:** FR-01, FR-04, NFR-05; roadmap items 21 and the page part of 22

## 1. Goal

Companies and universities keep most policies as PDFs. Today those files are skipped and counted. After this work, a PDF that contains text is searched like a Markdown page, under the same access rules, and an answer names the PDF page it came from.

Not included: reading scanned pages (OCR), tables as tables, Word files.

## 2. Library: pypdf

Facts checked on 24 December 2026 on PyPI and in the OSV vulnerability database.

| Library | Licence | Written in | Decision |
| --- | --- | --- | --- |
| pypdf 7.4.2 | BSD-3-Clause | Python, no other package needed on Python 3.12 | **Use** |
| pypdfium2 5.16.0 | BSD-3-Clause / Apache-2.0 | C++ (PDFium, the PDF reader in Chrome) | Second choice |
| pdfminer.six 20260107 | MIT | Python | No: a crafted PDF could run code until a fix in November 2025 |
| Docling 2.159.2 | MIT | Python, many packages | No: far more than plain text needs; 17 advisories since 2025 |
| PyMuPDF 2.3 | AGPL-3.0, or a paid licence | C | No: the free licence can require publishing our source code |

**Why pypdf.** We should assume that a hostile PDF will one day reach the program. With pypdf, the damage in the advisories we read is a program that hangs or runs out of memory, and section 3 contains that. PDFium had several memory errors in 2026 that a crafted PDF could use to run code.

`pip-audit` would not warn us about those: OSV lists no advisory for pypdfium2, because they are filed against Chrome.

**What it costs.** OSV lists 68 pypdf advisories since January 2025, and pypdf made 14 releases between 17 October and 19 December 2026. Our daily check will fail whenever a new one affects our version, so expect to update pypdf often.

**Not known yet:** how well pypdf reads real policies, above all Urdu and Arabic, which run right to left. Step 1 in section 8 measures this before we depend on it.

## 3. Reading a hostile or damaged file

Each PDF is read in a separate process that does nothing else.

```
ingest reads the bytes -> checks the checksum -> starts a reader process
    reader: pypdf -> text of each page -> JSON
ingest checks the JSON -> chunks
```

| Limit | First value | Stops |
| --- | --- | --- |
| File size | 50 MB | Very large files |
| Pages | 2,000 | Endless page lists |
| Time | 60 seconds, then the process is ended | Endless loops |
| Memory | 1 GB | Small files that unpack to gigabytes |
| Text returned | 5 million characters | Floods of text |

- The values are guesses until step 1. They will be constants in one file.
- The reader receives the bytes that were checked, not a path, so the file cannot be swapped in between.
- The reader's environment holds no model key and no signing secret.
- It reads page text only. Scripts, attachments, forms and links in the PDF are never opened.
- Python can set the memory limit on Linux. On Windows it needs a system feature called a job object. If that proves unreliable, we record it as a known limit and recommend Linux for ingestion.

This contains crashes and hangs. It is **not** a full sandbox: the reader runs as the same user and could read the same files.

## 4. What happens to each kind of file

| File | Building the manifest | Ingesting a listed page |
| --- | --- | --- |
| Has text | Selected | Stored |
| Only pictures (scanned) | Skipped: "PDF without text, probably scanned" | Stops with an error |
| Some pages without text | Selected; the report says how many pages have none | Stored |
| Needs a password | Skipped: "PDF needs a password" | Stops with an error |
| Damaged, or over a limit | Skipped, with the reason | Stops with an error |

Nothing is left out without a word. Ingestion stops, as it does today for a missing page, because a listed page that cannot be read means that something changed after the manifest was built.

## 5. From pages to chunks

- **A chunk never crosses a page.** Each citation then names exactly one page. The cost: a sentence that runs over a page break is split between two chunks. We measure that before making it more complicated.
- **The page number is the position in the file**, starting at 1, as PDF viewers count. The number printed on the page can differ.
- **Markdown rules do not apply.** In PDF text, `#`, `---` and three backticks are ordinary characters. Otherwise a PDF that begins with `---` could lose its first lines or set its own title.
- **The title is the file name without `.pdf`.** Titles stored inside PDFs are often left over from another file.
- **Repeated headers and footers stay** in the first version.
- **Chunk IDs keep their form:** `hr/leave.pdf#012`, numbered through the whole file.

**Checksum.** Line endings are normalised for Markdown only. A PDF is not text, so its exact bytes are hashed.

**Rules version.** A `PDF_VERSION` is stored with the checksum, like `CHUNKING_VERSION`. We raise it when a pypdf update changes the text of our sample files, and `ingest` then reads the PDFs again.

## 6. Citations

- `Chunk` and the `chunks` table gain `page`: a number for a PDF, empty for Markdown.
- `ingest` adds the column to an existing database. The service refuses to start on a database without it and says to run `ingest` once.
- `POST /ask` keeps `citations` as it is and gains `sources`, so existing clients keep working:

```
"citations": ["hr/leave.pdf#012"],
"sources": [{"id": "hr/leave.pdf#012", "title": "leave", "page": 4}]
```

- `sources` is built from our own chunks after the citation check. The model never supplies a title or a page number.
- The query log accepts `.pdf` chunk IDs as well as `.md`.

## 7. Access and confidentiality

The path decides the department, exactly as for Markdown. Links, look-alike names and excluded folders are handled before a PDF is opened.

Customers must be told two things:

- **A black box is not a redaction.** Text covered by a drawn box is usually still in the file, so search will find it. Remove the text before adding the file.
- **A PDF can hold text that nobody sees**, such as white on white. It can carry instructions for the model. The defence is the one we already have: text is only data, the model only receives pages the person may read, and citations are checked.

## 8. Order of work

Each step starts with failing tests and stops for review.

1. **Trial, no project change.** In a temporary environment, read about ten public PDFs with pypdf and pypdfium2: policies, two columns, tables, Urdu, Arabic, a scan. Compare the text, time and memory, then set the limits. If pypdf reads them badly, come back to section 2.
2. Add pypdf with hashes and build the reader process with its limits.
3. Chunks with page numbers, and the database column.
4. Manifest and ingestion.
5. `sources` in the API and the command line, then the documents for customers.

## 9. Decisions for review

1. pypdf, accepting frequent updates.
2. A chunk stays within one page.
3. A scanned PDF is reported and skipped. OCR is separate, later work.
4. A listed PDF that cannot be read stops ingestion.
5. `sources` is added next to `citations`, which does not change.
