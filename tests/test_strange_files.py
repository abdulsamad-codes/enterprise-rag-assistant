"""Files that are damaged, hostile or saved by another editor must not stop or spoil a run.

A failure here can be a hang, and pytest has no time limit of its own. So every test does its
work in a second Python process, which is stopped after LIMIT seconds.
"""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
# Far more than the work needs, also on a slow computer. The long lines below would need hours
# with a pattern that starts again at every character, so the exact number does not matter.
LIMIT = 30
# Characters in a long line. With 500,000, a slow way to read links could still finish in time.
LONG = 4_000_000

# What every second process starts with. The page's path decides its department.
SETUP = '''
import contextlib, io, json, os, socket, sys
from pathlib import Path
from src.core.chunk_store import ChunkStore
from src.ingestion.chunking import CHUNKING_VERSION
from src.ingestion.ingest import ingest
from src.ingestion.manifest import build_manifest, page_sha256, real_word_count

DEPARTMENT = "finance"
root = Path(sys.argv[1])
given = json.loads(sys.argv[2])
pages, manifest = root / "data" / DEPARTMENT, root / "manifest.csv"

def save(name, data):
    path = pages / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)

def list_pages(**checksums):
    rows = [f"finance/{name}.md,{DEPARTMENT},{checksum}" for name, checksum in checksums.items()]
    manifest.write_text("\\n".join(["source_path,department,sha256", *rows, ""]), encoding="utf-8")

def make_special(name, kind):
    # Folders in temporary paths can be too long for a socket's name, so it is made from inside.
    path = pages / name
    path.parent.mkdir(parents=True, exist_ok=True)
    if kind == "pipe":
        os.mkfifo(path)
    else:
        os.chdir(path.parent)
        socket.socket(socket.AF_UNIX).bind(path.name)

def build():
    said = io.StringIO()
    quotas = {"engineering": 0, "finance": given.get("quota", 1), "people": 0, "onboarding": 0, "general": 0}
    with contextlib.redirect_stderr(said):
        selected = build_manifest(pages, manifest, targets=quotas, minimum_words=1)
    return [[page.source_path, page.words] for page in selected], said.getvalue()

def stored(store):
    return [[c.document_id, c.title, c.section, c.text] for c in store.get_chunks({DEPARTMENT})]
'''

needs_special_files = pytest.mark.skipif(
    not hasattr(os, "mkfifo"), reason="Windows has no special files in folders"
)


def run(tmp_path, code, **given):
    """Run code after SETUP in a second process and return what it passes to print(json.dumps())."""
    try:
        done = subprocess.run(
            [sys.executable, "-c", SETUP + code, str(tmp_path), json.dumps(given)],
            cwd=ROOT,
            env={**os.environ, "PYTHONPATH": os.pathsep.join([str(ROOT), os.environ.get("PYTHONPATH", "")])},
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=LIMIT,
        )
    except subprocess.TimeoutExpired:
        pytest.fail(f"still not finished after {LIMIT} seconds")
    assert done.returncode == 0, done.stderr[-1500:]
    return json.loads(done.stdout)


# One very long line

LONG_LINES = {
    "opening brackets": "[",
    "links that never close": "[a](",
    "spaces": " ",
}


@pytest.mark.parametrize("piece", LONG_LINES.values(), ids=LONG_LINES.keys())
def test_a_page_with_one_very_long_line_does_not_stall_the_manifest(tmp_path, piece):
    built = run(
        tmp_path,
        """
save("finance/long.md", (given["piece"] * given["times"] + " word").encode())
print(json.dumps(build()[0]))
""",
        piece=piece,
        times=LONG // len(piece),
    )

    # The repeated "[a](" has no space, so it is one word. Signs and spaces are none.
    assert built == [["finance/long.md", 2 if "a" in piece else 1]]


def test_many_brackets_before_one_closing_bracket_do_not_stall_the_count(tmp_path):
    # Every "[" finds the same "]", so a search from each of them reads the line again.
    assert run(tmp_path, 'print(real_word_count("[" * given["times"] + "] word"))', times=LONG) == 1


def test_the_words_of_ordinary_and_odd_links_are_counted_as_before(tmp_path):
    # Passes today. A faster way to read links must not change which pages have enough words.
    expected = {
        "see [a](x) and [b](y)": 4,
        "[a](x) [b](y)": 2,
        "[a](x)": 0,
        " - [a](x) ": 0,
        "-[a](x)": 0,
        "- - [a](x)": 1,
        "one [two three](x y z) four": 4,
        "one [](x) two": 2,
        "[a](x": 1,
        "[a] (x) b": 3,
        "[a] [b](x y)": 2,
        "[a [b](x y) c": 3,
        "[a](x)(y z)": 2,
        "[[a]](x y) b": 3,
        "a ] b [ c": 3,
    }

    counted = run(tmp_path, "print(json.dumps([real_word_count(t) for t in given['texts']]))", texts=list(expected))

    assert dict(zip(expected, counted)) == expected


# Files that are not ordinary files. Opening a named pipe waits for a writer that never comes.


@needs_special_files
@pytest.mark.parametrize("name", ["finance/z.md", "finance/z.pdf"])
@pytest.mark.parametrize("kind", ["pipe", "socket"])
def test_the_manifest_skips_and_reports_a_special_file(tmp_path, name, kind):
    built, said = run(
        tmp_path,
        """
save("finance/a.md", b"Travel is refunded.")
make_special(given["name"], given["kind"])
print(json.dumps(build()))
""",
        name=name,
        kind=kind,
    )

    assert built == [["finance/a.md", 3]]
    assert "1 skipped: Not a regular file, not opened" in said
    assert name in said


@needs_special_files
@pytest.mark.parametrize("kind", ["pipe", "socket"])
def test_ingest_refuses_a_special_file_and_keeps_the_stored_text(tmp_path, kind):
    # The page was an ordinary file when the manifest was made.
    error, texts = run(
        tmp_path,
        """
store = ChunkStore(root / "chunks.db")
save("finance/a.md", b"Travel is refunded.")
list_pages(a=page_sha256("a.md", b"Travel is refunded."))
ingest(manifest, root / "data", store)
(pages / "finance/a.md").unlink()
make_special("finance/a.md", given["kind"])
try:
    ingest(manifest, root / "data", store)
    error = None
except ValueError as caught:
    error = str(caught)
print(json.dumps([error, [row[-1] for row in stored(store)]]))
""",
        kind=kind,
    )

    assert error is not None and "'finance/a.md'" in error and "not a regular file" in error
    assert texts == ["Travel is refunded."]


# The invisible mark that some Windows editors put at the start of a file (byte order mark)

MARK = "\ufeff"
PAGES = {
    "front matter": "---\ntitle: Travel Policy\nowner: internal metadata\n---\n\n# Refunds\n\nTravel is refunded.\n",
    "a heading": "# Refunds\n\nTravel is refunded.\n",
    "plain text": "Travel is refunded.\n",
}


@pytest.mark.parametrize("text", PAGES.values(), ids=PAGES.keys())
def test_a_hidden_mark_at_the_start_changes_nothing_a_reader_sees(tmp_path, text):
    plain, marked = run(
        tmp_path,
        """
results = []
for text in given["texts"]:
    save("finance/a.md", text.encode())
    words = build()[0]
    store = ChunkStore(":memory:")
    # Also shows that the manifest and ingest still agree on the checksum of such a page.
    ingest(manifest, root / "data", store)
    results.append([words, stored(store)])
print(json.dumps(results))
""",
        texts=[text, MARK + text],
    )

    assert marked == plain


def test_a_page_with_a_hidden_mark_keeps_its_title_and_hides_its_metadata(tmp_path):
    rows = run(
        tmp_path,
        """
save("finance/a.md", given["text"].encode())
build()
store = ChunkStore(":memory:")
ingest(manifest, root / "data", store)
print(json.dumps(stored(store)))
""",
        text=MARK + PAGES["front matter"],
    )

    assert rows == [["finance/a.md", "Travel Policy", "Refunds", "# Refunds\n\nTravel is refunded."]]


def test_a_marked_page_from_before_the_fix_is_read_again_and_other_pages_are_not(tmp_path):
    first, second = run(
        tmp_path,
        """
from dataclasses import asdict
from src.core.chunk_store import DocumentChange
from src.ingestion.chunking import chunk_document

store = ChunkStore(root / "chunks.db")
checksums = {}
for name, text in given["pages"].items():
    data = text.encode()
    save(f"finance/{name}.md", data)
    checksums[name] = page_sha256(f"{name}.md", data)
    # What a run before the fix saved: the mark is part of the text.
    path = f"finance/{name}.md"
    chunks = chunk_document(path, DEPARTMENT, text)
    store.apply_changes([DocumentChange(path, chunks, f"{CHUNKING_VERSION}:{checksums[name]}")])
list_pages(**checksums)
reports = [ingest(manifest, root / "data", store) for _ in range(2)]
print(json.dumps([[r.loaded, r.unchanged] for r in reports]))
""",
        pages={"marked": MARK + PAGES["front matter"], "plain": PAGES["front matter"]},
    )

    assert first == [1, 1]
    assert second == [0, 2]
