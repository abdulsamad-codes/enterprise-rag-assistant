import csv
import hashlib
import re
import stat
import sys
from collections import Counter, deque
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from itertools import islice
from types import MappingProxyType

from src.core.config import ACCESS_CONFIG, KNOWN_DEPARTMENTS
from src.ingestion.chunking import count_words
from src.ingestion.departments import department_for
from src.ingestion.pdf_reader import LIMITS, PdfError, PdfReaderError, is_pdf, read_pdf


# The second \s* only follows a list sign. Two of them side by side would try every way to
# share out a long run of spaces.
_LINK_ONLY_LINE = re.compile(r"^\s*(?:[-*+]\s*)?\[[^\]]*\]\([^)]*\)\s*$")

# The manifest's columns, in order. The writer below and ingest's reader both use
# this, because a reader that assumed different columns from the writer would read a
# well-formed manifest as an empty one and report a successful ingestion of nothing.
MANIFEST_COLUMNS = ("source_path", "department", "sha256")


@dataclass(frozen=True)
class PageCandidate:
    source_path: str
    department: str
    words: int
    sha256: str


# How many paths the report lists for each reason. The count is always complete.
_PATHS_PER_REASON = 5

# The demo's sample sizes. They never apply once a customer file is set.
DEFAULT_SELECTION_TARGETS: Mapping[str, int] = MappingProxyType(
    {
        "engineering": 60,
        "finance": 35,
        "people": 50,
        "onboarding": 5,
        "general": 40,
    }
)


def _without_link_targets(line: str) -> str:
    """Replace every "[text](target)" by its text.

    Not a regular expression: that starts again at every "[", so one line of 100,000 brackets
    would take over a minute. This reads each part of the line a fixed number of times.
    """
    kept: list[str] = []
    done = 0
    start = line.find("[")
    while start != -1:
        close = line.find("]", start)
        if close == -1:
            break
        if not line.startswith("(", close + 1):
            # Every "[" before this "]" would end at the same "]", so none of them is a link.
            start = line.find("[", close)
            continue
        end = line.find(")", close)
        if end == -1:
            break
        kept += (line[done:start], line[start + 1 : close])
        done = end + 1
        start = line.find("[", done)
    return "".join(kept) + line[done:]


def real_word_count(text: str) -> int:
    lines = text.splitlines()
    start = 0

    # Front matter is metadata, so skip it only when it starts on the first line.
    # rstrip, never strip: an indented delimiter is body text, and strip_front_matter
    # reads it that way too. The two readers must agree, or a page's word count would
    # cover different text than the chunker keeps.
    if lines and lines[0].rstrip() == "---":
        for index in range(1, len(lines)):
            if lines[index].rstrip() == "---":
                start = index + 1
                break

    body = []
    for line in lines[start:]:
        # Hugo shortcode lines are template code, not readable page content.
        if line.lstrip().startswith("{{") or _LINK_ONLY_LINE.fullmatch(line):
            continue
        # Keep link text while removing URLs so links do not inflate the count.
        body.append(_without_link_targets(line))

    return _count_real_words("\n".join(body))


def _count_real_words(text: str) -> int:
    # Signs such as "##" and "|" are not words. A piece between spaces is one word, except in
    # languages without spaces, where it can be a whole sentence.
    return sum(
        count_words(piece)
        for piece in text.split()
        if any(character.isalnum() for character in piece)
    )


def page_sha256(source_path: str, data: bytes) -> str:
    """The checksum of a page. The manifest and ingest both use it, so they always agree."""
    if not is_pdf(source_path):
        # Hash LF-normalized bytes so Windows and Linux copies share one fingerprint. A PDF is
        # not text: there the same bytes are data, and changing them makes another file.
        data = data.replace(b"\r\n", b"\n")
    return hashlib.sha256(data).hexdigest()


def file_sha256(path: Path) -> str:
    return page_sha256(path.name, path.read_bytes())


def _spread_pages(pages: list[PageCandidate], depth: int = 0) -> Iterator[PageCandidate]:
    """Rotate through sibling folders, including nested topics and direct files."""
    groups: dict[str, list[PageCandidate]] = {}
    for page in pages:
        parts = page.source_path.split("/")
        # Direct files share a bucket so a folder's index pages cannot crowd out its children.
        key = parts[depth] if len(parts) > depth + 1 else ""
        groups.setdefault(key, []).append(page)

    # Sorting both folders and input pages makes selection independent of discovery order.
    streams = deque(
        iter(groups[key]) if key == "" else _spread_pages(groups[key], depth + 1)
        for key in sorted(groups)
    )
    while streams:
        stream = streams.popleft()
        try:
            page = next(stream)
        except StopIteration:
            # Exhausted folders leave the rotation; larger folders can fill remaining slots.
            continue
        yield page
        streams.append(stream)


def select_pages(
    candidates: Iterable[PageCandidate],
    targets: Mapping[str, int] = DEFAULT_SELECTION_TARGETS,
    minimum_words: int = 150,
) -> tuple[PageCandidate, ...]:
    eligible = sorted(
        (candidate for candidate in candidates if candidate.words >= minimum_words),
        key=lambda candidate: candidate.source_path,
    )
    selected: list[PageCandidate] = []

    for department, target in targets.items():
        if target < 0:
            raise ValueError(f"Selection target cannot be negative: {department}")

        department_pages = [candidate for candidate in eligible if candidate.department == department]
        if len(department_pages) < target:
            raise ValueError(f"Not enough eligible pages for department: {department}")
        # Apply the quota after spreading; keep the final CSV sorted for readable diffs.
        selected.extend(islice(_spread_pages(department_pages), target))

    return tuple(sorted(selected, key=lambda candidate: candidate.source_path))


def write_manifest(rows: Iterable[PageCandidate], output_path: Path) -> None:
    ordered_rows = sorted(rows, key=lambda row: row.source_path)
    source_paths = [row.source_path for row in ordered_rows]
    if len(source_paths) != len(set(source_paths)):
        raise ValueError("Manifest rows must have unique source paths")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(
            handle,
            fieldnames=MANIFEST_COLUMNS,
            lineterminator="\n",
        )
        writer.writeheader()
        writer.writerows(
            {
                "source_path": row.source_path,
                "department": row.department,
                "sha256": row.sha256,
            }
            for row in ordered_rows
        )


def _check_targets(targets: Mapping[str, int]) -> None:
    """Refuse quotas that leave a department out, because its pages would vanish unnoticed."""
    missing = sorted(KNOWN_DEPARTMENTS - targets.keys())
    unknown = sorted(targets.keys() - KNOWN_DEPARTMENTS)
    if missing or unknown:
        raise ValueError(
            f"Quotas must name every department exactly. Missing: {missing}. Unknown: {unknown}."
        )


def is_link(path: Path) -> bool:
    """Tell whether a file or folder is only a link to another place."""
    # Windows has two kinds of link, and is_symlink() is false for a junction.
    return path.is_symlink() or path.is_junction()


def is_regular_file(path: Path) -> bool:
    """Tell whether a path is an ordinary file. A missing one raises FileNotFoundError.

    Opening a named pipe waits, perhaps for ever, for another program to write to it.
    """
    return stat.S_ISREG(path.lstat().st_mode)


def _walk(root: Path) -> Iterator[Path]:
    """Yield every file and every link under root, without opening the links.

    Not rglob(): on Windows it opens junctions, which can lead outside the customer's folder,
    and it leaves out a folder it may not read without a word. Here that stops the build.
    """
    # A missing root has no pages, and build_manifest then stops with its own message.
    folders = [root] if root.exists() else []
    while folders:
        for path in folders.pop().iterdir():
            if path.is_dir() and not is_link(path):
                folders.append(path)
            else:
                yield path


def _with_paths(heading: str, paths: Iterable[str], notes: Mapping[str, str] = {}) -> list[str]:
    """Return the heading and the first few paths under it."""
    paths = sorted(paths)
    # ascii() escapes control and text-reversing characters, so a file name cannot
    # disguise itself or change the terminal.
    lines = [f"  {heading}"]
    lines.extend(f"      {ascii(path)}{notes.get(path, '')}" for path in paths[:_PATHS_PER_REASON])
    if len(paths) > _PATHS_PER_REASON:
        lines.append(f"      and {len(paths) - _PATHS_PER_REASON} more")
    return lines


def _report(
    selected: int, skipped: Mapping[str, list[str]], blank_pages: Mapping[str, str] = {}
) -> None:
    """Print to stderr how many pages were left out, and why.

    blank_pages says for each selected PDF with pages without text how many there are.
    """
    left_out = sum(len(paths) for paths in skipped.values())
    lines = [f"{selected} of {selected + left_out} pages selected, {left_out} skipped"]
    for reason, paths in sorted(skipped.items()):
        lines.extend(_with_paths(f"{len(paths)} skipped: {reason}", paths))
    if blank_pages:
        whose = "PDF selected, but some of its" if len(blank_pages) == 1 else "PDFs selected, but some of their"
        lines.extend(_with_paths(f"{len(blank_pages)} {whose} pages have no text", blank_pages, blank_pages))
    print("\n".join(lines), file=sys.stderr)


def _read_pdf_file(path: Path) -> tuple[list[str], str]:
    """Return the text of each page and the checksum, both from the same bytes."""
    with path.open("rb") as handle:
        # One byte over the limit is enough for the reader to refuse a file of any size.
        data = handle.read(LIMITS.file_bytes + 1)
    return read_pdf(data), page_sha256(path.name, data)


def build_manifest(
    source_root: Path,
    output_path: Path,
    targets: Mapping[str, int] | None = None,
    minimum_words: int = 150,
) -> tuple[PageCandidate, ...]:
    """Choose the pages to ingest, write the manifest and report every page left out.

    Without targets, the demo takes its sample and a customer file takes every eligible page.
    Any error leaves an existing manifest as it was.
    """
    if targets is None and ACCESS_CONFIG is None:
        targets = DEFAULT_SELECTION_TARGETS
    if targets is not None:
        _check_targets(targets)

    candidates: list[PageCandidate] = []
    skipped: dict[str, list[str]] = {}
    blank_pages: dict[str, str] = {}
    # Look at every file, not only the kinds we read, so that no file is left out without a word.
    for path in _walk(source_root):
        source_path = path.relative_to(source_root).as_posix()
        if is_link(path):
            # A junction is always a folder, even when the place it leads to is gone.
            kind = "folder" if path.is_junction() or path.is_dir() else "file"
            skipped.setdefault(f"Linked {kind}, not opened", []).append(source_path)
            continue
        if not is_regular_file(path):
            skipped.setdefault("Not a regular file, not opened", []).append(source_path)
            continue
        # Compared in lower case, so "PAGE.MD" is a page on Linux as well as Windows.
        if not is_pdf(path.name) and not path.name.lower().endswith(".md"):
            # Escaped like the paths in the report, because the ending is printed too.
            ending = ascii(path.suffix.lower())[1:-1] or "no ending"
            skipped.setdefault(f"Not a Markdown or PDF file ({ending})", []).append(source_path)
            continue
        try:
            department = department_for(source_path)
        except ValueError as error:
            # The message ends with the path. Without it, equal reasons can be counted together.
            reason = str(error).removesuffix(f": {source_path!r}")
            skipped.setdefault(reason, []).append(source_path)
            continue

        if is_pdf(path.name):
            try:
                pages, checksum = _read_pdf_file(path)
            except PdfReaderError:
                # Not the file's fault. Skipping would drop every PDF from the manifest, and
                # ingest would then remove them from the store.
                raise
            except PdfError as error:
                skipped.setdefault(str(error), []).append(source_path)
                continue
            # Not real_word_count(): Markdown rules do not apply to the text of a PDF.
            words = _count_real_words("\n".join(pages))
            blank = sum(not page.strip() for page in pages)
            if blank:
                blank_pages[source_path] = f": {blank} of {len(pages)} pages"
        else:
            words = real_word_count(path.read_text(encoding="utf-8-sig"))
            checksum = file_sha256(path)
        if words < minimum_words:
            skipped.setdefault(f"Fewer than {minimum_words} words", []).append(source_path)
            continue
        candidates.append(PageCandidate(source_path, department, words, checksum))

    if targets is None:
        # Every eligible page: each department's quota is the number of pages it has.
        targets = Counter(candidate.department for candidate in candidates)

    try:
        selected = select_pages(candidates, targets=targets, minimum_words=minimum_words)
    except ValueError:
        # The skipped pages usually explain why a quota cannot be met.
        if candidates:
            skipped["Eligible, but a quota could not be met"] = [page.source_path for page in candidates]
        _report(0, skipped)
        raise

    chosen = {page.source_path for page in selected}
    not_needed = [page.source_path for page in candidates if page.source_path not in chosen]
    if not_needed:
        skipped["Not needed for the department's quota"] = not_needed
    # Pages without text matter only in a PDF that people can now ask about.
    _report(len(selected), skipped, {path: blank_pages[path] for path in chosen & blank_pages.keys()})

    if not selected:
        # Ingestion refuses an empty manifest, so do not replace a good one with it.
        raise ValueError("No eligible pages were selected; the manifest was not written")
    write_manifest(selected, output_path)
    return selected
