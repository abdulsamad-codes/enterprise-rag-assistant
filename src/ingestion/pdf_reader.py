"""Turns a PDF into the text of its pages, without trusting the PDF.

A PDF can be built to hang or to fill the memory of the program that reads it, so a separate
process reads it, with limits (docs/07-pdf-design.md, section 3).
"""

import json
import os
import re
import subprocess
import sys
import unicodedata
from dataclasses import dataclass
from pathlib import Path

# Raise this when the text returned for an unchanged PDF changes, for example after a pypdf
# update. It is stored with each PDF's checksum, so ingest then reads the PDFs again.
PDF_VERSION = "1"

WORKER = Path(__file__).with_name("pdf_worker.py")

_DAMAGED = "PDF is damaged"
_TOO_MUCH_TEXT = "PDF has too much text"
# What the worker may answer. Its answer is looked up here and never shown, because the worker
# has handled a hostile file.
_REASONS = {
    "password": "PDF needs a password",
    "pages": "PDF has too many pages",
    "characters": _TOO_MUCH_TEXT,
    "memory": "PDF needs too much memory",
    "complex": "PDF is too complex to read",
    "damaged": _DAMAGED,
}

# Above these shares the file does not say which letters its shapes stand for, so search would
# not find its words. Measured on real files, see section 4 of the design.
_MAX_SINGLE_LETTERS = 0.25
_MAX_UNREADABLE = 0.05
_UNREADABLE = "\ufffd"
# Chinese, Japanese and Korean, where a single letter is an ordinary word. The range ends
# before the display forms of Arabic letters.
_EAST_ASIAN = re.compile("[\u2e80-\ufaff\U00020000-\U0003ffff]")


class PdfError(ValueError):
    """The PDF cannot be used. The message is the reason, in our own words."""


class PdfReaderError(PdfError):
    """No PDF can be read on this computer, which says nothing about the file."""


@dataclass(frozen=True)
class Limits:
    file_bytes: int = 50_000_000
    pages: int = 2_000
    seconds: float = 300
    memory_bytes: int = 1_000_000_000
    characters: int = 5_000_000


LIMITS = Limits()


def is_pdf(path: str) -> bool:
    # Compared in lower case, because "PAGE.PDF" is a common name on Windows.
    return path.lower().endswith(".pdf")


def read_pdf(data: bytes, limits: Limits = LIMITS) -> list[str]:
    """Return the text of every page in order, "" for a page without text.

    Takes the bytes and not a path, so the file cannot be swapped after its checksum was
    checked. Raises PdfError when the PDF cannot be used, and its kind PdfReaderError when the
    reader itself does not work.
    """
    if len(data) > limits.file_bytes:
        raise PdfError("PDF is too large")

    # pypdf returns U+0000 for a shape when the file does not say which letter it is.
    pages = [page.replace("\0", _UNREADABLE) for page in _pages(_run_worker(data, limits))]

    characters = sum(map(len, pages))
    # Checked by the worker too, which stops early. This check holds even if the worker lies.
    if characters > limits.characters:
        raise PdfError(_TOO_MUCH_TEXT)
    if not any(page.strip() for page in pages):
        raise PdfError("PDF without text, probably scanned")
    if _is_damaged(pages, characters):
        raise PdfError("PDF text is damaged")
    return pages


def _run_worker(data: bytes, limits: Limits) -> bytes:
    numbers = (limits.memory_bytes, limits.pages, limits.characters)
    try:
        done = subprocess.run(
            # "-I" ignores PYTHON* settings and modules lying next to the script.
            [sys.executable, "-I", str(WORKER), *map(str, numbers)],
            input=data,
            stdout=subprocess.PIPE,
            # A warning can quote the file, and the file can hold codes that control a terminal.
            stderr=subprocess.DEVNULL,
            # No model key and no signing secret. Windows needs SYSTEMROOT to start a program.
            env={name: os.environ[name] for name in ("SYSTEMROOT",) if name in os.environ},
            timeout=limits.seconds,
        )
    except subprocess.TimeoutExpired:
        raise PdfError("PDF takes too long to read") from None
    # A process that crashed may have written only a part of its answer.
    return done.stdout if done.returncode == 0 else b""


def _pages(output: bytes) -> list[str]:
    try:
        answer = json.loads(output)
    except ValueError:
        raise PdfError(_DAMAGED) from None
    if not isinstance(answer, dict):
        raise PdfError(_DAMAGED)
    pages = answer.get("pages")
    if not isinstance(pages, list) or not all(isinstance(page, str) for page in pages):
        if answer.get("error") == "setup":
            raise PdfReaderError("the PDF reader cannot start on this computer")
        raise PdfError(_REASONS.get(str(answer.get("error")), _DAMAGED))
    return pages


def _in_word(character: str) -> str | None:
    """What a character is when words are counted: itself, nothing (None) or a space."""
    # Accents, and invisible signs such as the one inside Persian words.
    if unicodedata.combining(character) or unicodedata.category(character) == "Cf":
        return None
    # Vowel signs, as in Hindi and Thai, are marks (M) but count: one letter with one is a word.
    if character.isalpha() or unicodedata.category(character).startswith("M"):
        return character
    return " "


def _is_damaged(pages: list[str], characters: int) -> bool:
    text = " ".join(pages)
    # Words end at anything that is not a letter: some damaged files put a sign after each one.
    words = text.translate({ord(sign): _in_word(sign) for sign in set(text)}).split()
    single = sum(len(word) == 1 and not _EAST_ASIAN.match(word) for word in words)
    unreadable = text.count(_UNREADABLE)
    return single > _MAX_SINGLE_LETTERS * len(words) or unreadable > _MAX_UNREADABLE * characters
