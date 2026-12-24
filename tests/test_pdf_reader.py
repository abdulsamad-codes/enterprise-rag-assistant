"""Reading a PDF in a separate process with limits (docs/07-pdf-design.md, section 3)."""

import io
import json
import subprocess
import sys
import time
import zlib
from dataclasses import replace

import pytest
from pypdf import PdfReader, PdfWriter
from pypdf.actions import JavaScript
from pypdf.generic import NameObject, StreamObject

from src.ingestion import pdf_reader
from src.ingestion.pdf_reader import LIMITS, PdfError, read_pdf
from tests.pdfs import busy_pdf, locked_pdf, text_pdf, written

POLICY = "Every employee may take twenty five days of leave"


@pytest.fixture(scope="module")
def busy():
    return busy_pdf()


@pytest.fixture
def started(monkeypatch):
    """Records how each reader process is started, and still starts it."""
    calls = []

    class Recorded(subprocess.Popen):
        def __init__(self, args, **options):
            calls.append((args, options))
            super().__init__(args, **options)

    monkeypatch.setattr(subprocess, "Popen", Recorded)
    return calls


def _reason(data, **limits):
    with pytest.raises(PdfError) as error:
        read_pdf(data, replace(LIMITS, **limits))
    return str(error.value)


# --- Text -------------------------------------------------------------------------


def test_the_text_of_each_page_is_returned_in_order():
    assert read_pdf(text_pdf(POLICY, "Sick leave needs a note")) == [POLICY, "Sick leave needs a note"]


def test_a_page_without_text_keeps_its_place():
    # The position is the page number in a citation, so an empty page must not vanish.
    assert read_pdf(text_pdf("", POLICY, "")) == ["", POLICY, ""]


def test_urdu_text_is_returned_in_reading_order():
    # A PDF draws from left to right, so the last letter of an Urdu word comes first.
    codes = text_pdf("dcba", letters={0x61: "چ", 0x62: "ھ", 0x63: "ٹ", 0x64: "ی"})

    assert read_pdf(codes) == ["چھٹی"]


def test_text_that_cannot_be_stored_is_made_storable():
    # Half of a two-part character is not valid text, and SQLite refuses it.
    codes = text_pdf(POLICY + " z", letters={**{ord(c): c for c in POLICY}, 0x7A: "\ud800"})

    page = read_pdf(codes)[0]

    assert page.encode("utf-8")
    assert page.startswith(POLICY)


def test_only_page_text_is_read():
    writer = PdfWriter(clone_from=PdfReader(io.BytesIO(text_pdf(POLICY))))
    writer.add_open_action(JavaScript("app.alert('script text')"))
    writer.add_attachment("salaries.txt", b"attached text")
    writer.add_metadata({"/Title": "left over title"})

    assert read_pdf(written(writer)) == [POLICY]


def test_a_file_that_opens_without_a_password_is_read():
    assert read_pdf(locked_pdf(POLICY, "")) == [POLICY]


# --- Files that are refused, each with its reason ---------------------------------


def test_a_file_that_needs_a_password_is_refused():
    assert _reason(locked_pdf(POLICY, "secret")) == "PDF needs a password"


@pytest.mark.parametrize("pages", [("",), ("", "")])
def test_a_file_without_any_text_is_refused(pages):
    assert _reason(text_pdf(*pages)) == "PDF without text, probably scanned"


@pytest.mark.parametrize(
    "data",
    [b"", b"<html>Not found</html>", b"%PDF-1.7\n", text_pdf(POLICY)[:60], b"%PDF-1.7\n" + bytes(range(256)) * 40],
    ids=["empty", "web page", "only a header", "cut off", "random bytes"],
)
def test_a_damaged_file_is_refused(data):
    assert _reason(data) == "PDF is damaged"


def test_a_file_that_unpacks_to_far_too_much_is_refused():
    # 100 MB of spaces in a file of about 100 KB, over the limit that pypdf sets itself.
    writer = PdfWriter(clone_from=PdfReader(io.BytesIO(text_pdf(POLICY))))
    content = StreamObject()
    content[NameObject("/Filter")] = NameObject("/FlateDecode")
    content._data = zlib.compress(b" " * 100_000_000)
    writer.pages[0][NameObject("/Contents")] = writer._add_object(content)

    assert _reason(written(writer)) == "PDF is too complex to read"


def test_many_single_letters_mean_damaged_text():
    # One word in four is still accepted; real Urdu laws reached 15%.
    assert read_pdf(text_pdf("one two three a")) == ["one two three a"]
    assert _reason(text_pdf("one two three a b")) == "PDF text is damaged"


def test_letters_with_signs_between_them_are_damage():
    # One real Arabic file came out like this. Split at spaces, it looks healthy.
    assert _reason(text_pdf("s.i.c.k l.e.a.v.e")) == "PDF text is damaged"


def test_single_arabic_letters_in_their_display_forms_are_damage():
    # Some files store the shape of a letter at the start, middle or end of a word.
    codes = text_pdf("a b", letters={0x61: "\ufea3", 0x62: "\ufee3", 0x20: " "})

    assert _reason(codes) == "PDF text is damaged"


def test_an_invisible_sign_does_not_split_a_word():
    # Persian joins two parts of one word with U+200C. Here each part has one letter.
    codes = text_pdf("cba", letters={0x61: "\u0645", 0x62: "\u200c", 0x63: "\u0646"})

    assert read_pdf(codes) == ["\u0645\u200c\u0646"]


def test_letters_that_are_missing_count_as_unreadable():
    # pypdf returns U+0000 for a shape without a letter. It is shown like any other gap.
    letters = {0x61: "a", 0x7A: "\0"}

    assert read_pdf(text_pdf("a" * 19 + "z", letters=letters)) == ["a" * 19 + "\ufffd"]
    assert _reason(text_pdf("a" * 18 + "zz", letters=letters)) == "PDF text is damaged"


def test_accents_do_not_hide_a_single_letter():
    # An Arabic letter with a vowel mark is still one letter.
    codes = text_pdf("ab ab ab", letters={0x61: "\u0645", 0x62: "\u064e", 0x20: " "})

    assert _reason(codes) == "PDF text is damaged"


def test_short_hindi_words_are_not_damage():
    # Here the second character is a vowel, so this is a whole word and very common.
    codes = text_pdf("ab ab ab", letters={0x61: "\u0915", 0x62: "\u0940", 0x20: " "})

    assert read_pdf(codes) == ["\u0915\u0940 \u0915\u0940 \u0915\u0940"]


def test_the_whole_file_is_judged_and_not_one_page():
    pages = ["a b c", POLICY, POLICY]

    assert read_pdf(text_pdf(*pages)) == pages


def test_single_digits_and_signs_are_not_damage():
    assert read_pdf(text_pdf("Grade 1 2 3 4 5 - - -")) == ["Grade 1 2 3 4 5 - - -"]


def test_single_chinese_letters_are_not_damage():
    # A Chinese letter is a whole word, and some files put a space after each one.
    codes = text_pdf("a b c d", letters={0x61: "年", 0x62: "假", 0x63: "规", 0x64: "定", 0x20: " "})

    assert read_pdf(codes) == ["年 假 规 定"]


def test_many_unreadable_signs_mean_damaged_text():
    letters = {0x61: "a", 0x7A: "\ufffd"}

    assert len(read_pdf(text_pdf("a" * 19 + "z", letters=letters))[0]) == 20
    assert _reason(text_pdf("a" * 18 + "zz", letters=letters)) == "PDF text is damaged"


# --- Limits -----------------------------------------------------------------------


def test_the_limits_are_those_of_the_design():
    assert (LIMITS.file_bytes, LIMITS.pages, LIMITS.seconds) == (50_000_000, 2_000, 300)
    assert (LIMITS.memory_bytes, LIMITS.characters) == (1_000_000_000, 5_000_000)


def test_a_file_over_the_size_limit_is_refused_before_a_process_starts(started):
    data = text_pdf(POLICY)

    assert _reason(data, file_bytes=len(data) - 1) == "PDF is too large"
    assert started == []
    assert read_pdf(data, replace(LIMITS, file_bytes=len(data))) == [POLICY]


def test_a_file_over_the_page_limit_is_refused():
    data = text_pdf(POLICY, POLICY, POLICY)

    assert _reason(data, pages=2) == "PDF has too many pages"
    assert len(read_pdf(data, replace(LIMITS, pages=3))) == 3


def test_a_file_over_the_text_limit_is_refused():
    data = text_pdf(POLICY, POLICY)

    assert _reason(data, characters=2 * len(POLICY) - 1) == "PDF has too much text"
    assert len(read_pdf(data, replace(LIMITS, characters=2 * len(POLICY)))) == 2


def test_a_file_that_takes_too_long_is_stopped(busy):
    began = time.monotonic()

    assert _reason(busy, seconds=1) == "PDF takes too long to read"
    assert time.monotonic() - began < 10


def test_a_file_that_needs_too_much_memory_is_stopped(busy):
    # The same file with 4 GB allowed is refused for another reason, so this is the limit.
    assert _reason(busy, memory_bytes=300_000_000, seconds=60) == "PDF needs too much memory"


# --- The separate process ---------------------------------------------------------


def test_the_reader_process_gets_no_secrets_and_no_path(started, monkeypatch, tmp_path):
    for name in ("GROQ_API_KEY", "API_TOKEN_SECRET", "OIDC_CLIENT_SECRET", "SOMETHING_NEW"):
        monkeypatch.setenv(name, "do-not-share")

    read_pdf(text_pdf(POLICY))

    [(arguments, options)] = started
    # Only what Windows needs to start any program at all.
    assert set(options["env"]) <= {"SYSTEMROOT"}
    assert "do-not-share" not in str(arguments)
    # "-I" makes Python ignore PYTHON* settings and modules lying next to the script.
    assert arguments[:2] == [sys.executable, "-I"]
    assert not options.get("shell")


def test_the_reader_process_ignores_code_in_the_current_folder(tmp_path, monkeypatch):
    for name in ("pypdf", "json"):
        (tmp_path / f"{name}.py").write_text("raise SystemExit('planted')", encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    assert read_pdf(text_pdf(POLICY)) == [POLICY]


def test_nothing_from_the_reader_reaches_the_terminal(tmp_path, monkeypatch, capfd):
    # A warning can quote the file, and the file can hold codes that control a terminal.
    worker = tmp_path / "worker.py"
    worker.write_text(
        "import sys\nsys.stdin.buffer.read()\nsys.stderr.write('\\x1b[2J')\nprint('{\"pages\": [\"leave\"]}')\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(pdf_reader, "WORKER", worker)

    assert read_pdf(text_pdf(POLICY)) == ["leave"]
    assert capfd.readouterr() == ("", "")


ANSWERS = {
    "nothing": "",
    "not JSON": "print('hello')",
    "another shape": "print('[1, 2]')",
    "pages that are not text": "print('{\"pages\": [1]}')",
    "an unknown reason": "print('{\"error\": \"\\\\u001b[2J secret\"}')",
    "a crash": "raise SystemExit(3)",
    "pages, then a crash": "print('{\"pages\": [\"leave\"]}'); raise SystemExit(3)",
}


@pytest.mark.parametrize("script", ANSWERS.values(), ids=ANSWERS)
def test_a_broken_answer_from_the_reader_is_refused(tmp_path, monkeypatch, script):
    # The reader has handled a hostile file, so its answer is not trusted either.
    worker = tmp_path / "worker.py"
    worker.write_text(f"import sys\nsys.stdin.buffer.read()\n{script}\n", encoding="utf-8")
    monkeypatch.setattr(pdf_reader, "WORKER", worker)

    assert _reason(text_pdf(POLICY)) == "PDF is damaged"


def test_a_reader_that_cannot_start_does_not_blame_the_file(tmp_path, monkeypatch):
    # Such as a missing package. Every PDF would otherwise be reported as damaged.
    worker = tmp_path / "worker.py"
    source = pdf_reader.WORKER.read_text(encoding="utf-8")
    worker.write_text(source.replace("from pypdf import", "from missing_package import"), encoding="utf-8")
    monkeypatch.setattr(pdf_reader, "WORKER", worker)

    assert _reason(text_pdf(POLICY)) == "the PDF reader cannot start on this computer"


def test_too_much_text_is_refused_even_if_the_reader_sends_it(tmp_path, monkeypatch):
    worker = tmp_path / "worker.py"
    answer = json.dumps({"pages": ["leave " * 10]})
    worker.write_text(f"import sys\nsys.stdin.buffer.read()\nprint({answer!r})\n", encoding="utf-8")
    monkeypatch.setattr(pdf_reader, "WORKER", worker)

    assert _reason(text_pdf(POLICY), characters=59) == "PDF has too much text"


def test_a_pdf_error_can_be_handled_like_other_refused_pages():
    # ingest() and the command line already report every ValueError in our own words.
    assert issubclass(PdfError, ValueError)
