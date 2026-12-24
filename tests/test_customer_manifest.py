"""Which pages a manifest takes, and what it says about the pages it leaves out (FR-25).

The demo wants a small sample. A customer wants every page, and has to be told about any
page that is left out, because nobody can ask questions about a page they think is there.
"""

import csv
import os
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path

import pytest

from src.core.config import KNOWN_DEPARTMENTS
from src.ingestion.manifest import DEFAULT_SELECTION_TARGETS, build_manifest
from tests.links import link_file, link_folder

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "config" / "access.example.toml"
LONG = "word " * 150

CUSTOMER = """
departments = ["staff", "payroll"]
excluded_paths = ["money/private"]

[roles]
worker = ["staff"]
accountant = ["staff", "payroll"]

[[paths]]
path = "guide"
department = "staff"

[[paths]]
path = "money"
department = "payroll"
"""


def _pages(root, *paths, text=LONG):
    for path in paths:
        page = root / path
        page.parent.mkdir(parents=True, exist_ok=True)
        page.write_text(text, encoding="utf-8")


def _quotas(**wanted):
    """Quotas that name every demo department, as the rule requires."""
    return {department: wanted.get(department, 0) for department in KNOWN_DEPARTMENTS}


def _rows(manifest):
    with manifest.open(encoding="utf-8", newline="") as handle:
        return {row["source_path"]: row["department"] for row in csv.DictReader(handle)}


def _customer_build(tmp_path, access=None, targets="None"):
    """Build in a new process, because the customer's file is read once, on import."""
    if access is None:
        access = tmp_path / "access.toml"
        access.write_text(CUSTOMER, encoding="utf-8")
    code = (
        "import sys; from pathlib import Path; from src.ingestion.manifest import build_manifest; "
        f"build_manifest(Path(sys.argv[1]), Path(sys.argv[2]), targets={targets})"
        if targets != "None"
        # Leave the argument out completely, which is what the documented command does.
        else "import sys; from pathlib import Path; from src.ingestion.manifest import build_manifest; "
        "build_manifest(Path(sys.argv[1]), Path(sys.argv[2]))"
    )
    manifest = tmp_path / "manifest.csv"
    result = subprocess.run(
        [sys.executable, "-c", code, str(tmp_path / "pages"), str(manifest)],
        cwd=ROOT,
        env={**os.environ, "ACCESS_CONFIG_PATH": str(access)},
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    return result, manifest


# --- 1. No customer file: the demo sample does not change -------------------------


def test_without_a_customer_file_the_demo_quotas_still_apply(tmp_path):
    folders = {"engineering": "engineering", "finance": "finance", "people": "hiring",
               "onboarding": "people-group/general-onboarding", "general": "company"}
    for department, folder in folders.items():
        # One page more than the quota, so taking every page would be noticed.
        for number in range(DEFAULT_SELECTION_TARGETS[department] + 1):
            _pages(tmp_path / "pages", f"{folder}/{number:03}.md")

    selected = build_manifest(tmp_path / "pages", tmp_path / "manifest.csv")

    assert Counter(page.department for page in selected) == dict(DEFAULT_SELECTION_TARGETS)


# --- 2. A customer file and no quotas: every eligible page ------------------------


def test_a_customer_gets_every_eligible_page(tmp_path):
    _pages(tmp_path / "pages", "guide/a.md", "guide/deep/b.md", "guide/c.md", "money/d.md")

    result, manifest = _customer_build(tmp_path)

    assert result.returncode == 0, result.stderr
    assert _rows(manifest) == {
        "guide/a.md": "staff", "guide/c.md": "staff", "guide/deep/b.md": "staff", "money/d.md": "payroll",
    }


def test_demo_quotas_never_apply_to_a_customer_with_the_same_department_names(tmp_path):
    # The example file has the demo's own names. 41 is one more than the demo's quota.
    paths = [f"company/{number:03}.md" for number in range(41)]
    _pages(tmp_path / "pages", *paths)

    result, manifest = _customer_build(tmp_path, access=EXAMPLE)

    assert result.returncode == 0, result.stderr
    assert sorted(_rows(manifest)) == paths


def test_a_customer_folder_with_no_eligible_page_stops_and_keeps_the_old_manifest(tmp_path):
    _pages(tmp_path / "pages", "guide/short.md", text="too short")
    (tmp_path / "manifest.csv").write_text("old", encoding="utf-8")

    result, manifest = _customer_build(tmp_path)

    assert result.returncode != 0
    assert "No eligible pages" in result.stderr
    # The report has to explain the failure, so it comes before the error.
    assert "1 skipped: Fewer than 150 words" in result.stderr
    assert manifest.read_text(encoding="utf-8") == "old"


# --- 3. Quotas must name every department exactly ----------------------------------


@pytest.mark.parametrize(
    "targets, named",
    [
        ({}, "finance"),
        ({"finance": 1}, "people"),
        ({**_quotas(finance=1), "legal": 1}, "legal"),
        ({**{name: 0 for name in KNOWN_DEPARTMENTS if name != "finance"}, "Finance": 1}, "Finance"),
    ],
    ids=["empty", "missing", "unknown", "wrong case"],
)
def test_quotas_that_do_not_name_every_department_are_refused(tmp_path, targets, named):
    _pages(tmp_path / "pages", "finance/a.md")
    manifest = tmp_path / "manifest.csv"
    manifest.write_text("old", encoding="utf-8")

    with pytest.raises(ValueError, match="every department") as caught:
        build_manifest(tmp_path / "pages", manifest, targets=targets)

    assert named in str(caught.value)
    assert manifest.read_text(encoding="utf-8") == "old"


def test_quotas_that_name_every_department_are_used(tmp_path):
    _pages(tmp_path / "pages", "finance/a.md", "finance/b.md")

    selected = build_manifest(tmp_path / "pages", tmp_path / "manifest.csv", targets=_quotas(finance=1))

    assert [page.source_path for page in selected] == ["finance/a.md"]


def test_customer_quotas_are_checked_against_the_customers_departments(tmp_path):
    _pages(tmp_path / "pages", "guide/a.md", "guide/b.md", "money/c.md")

    accepted, manifest = _customer_build(tmp_path, targets='{"staff": 1, "payroll": 1}')
    assert accepted.returncode == 0, accepted.stderr
    assert sorted(_rows(manifest)) == ["guide/a.md", "money/c.md"]

    refused, _ = _customer_build(tmp_path, targets='{"staff": 1}')
    assert refused.returncode != 0
    assert "every department" in refused.stderr and "payroll" in refused.stderr


# --- 4. Skipped pages are reported ------------------------------------------------


def test_every_skipped_page_is_counted_with_its_reason(tmp_path, capsys):
    root = tmp_path / "pages"
    _pages(root, "finance/a.md", "finance/b.md", "finance/readmes/person.md", "Hiring/wrong-case.md",
           "security/one.md", "security/two.md")
    _pages(root, "finance/short.md", text="too short")

    build_manifest(root, tmp_path / "manifest.csv", targets=_quotas(finance=1))

    report = capsys.readouterr().err
    assert "1 of 7 pages selected, 6 skipped" in report
    for line, path in {
        "1 skipped: Path differs from its mapping rule in upper or lower case": "Hiring/wrong-case.md",
        "1 skipped: Path is explicitly excluded from ingestion": "finance/readmes/person.md",
        "1 skipped: Fewer than 150 words": "finance/short.md",
        "1 skipped: Not needed for the department's quota": "finance/b.md",
        "2 skipped: Unmapped handbook path": "security/one.md",
    }.items():
        # The path must be listed under its own reason, not only somewhere in the report.
        assert re.search(rf"{re.escape(line)}\n(?: {{4,}}.*\n)*? {{4,}}.*{re.escape(path)}", report), line


def test_a_customer_is_told_about_a_page_in_the_wrong_case(tmp_path):
    _pages(tmp_path / "pages", "guide/a.md", "Money/salaries.md")

    result, manifest = _customer_build(tmp_path)

    assert result.returncode == 0, result.stderr
    assert list(_rows(manifest)) == ["guide/a.md"]
    assert "1 skipped: Path differs from its mapping rule in upper or lower case" in result.stderr
    assert "Money/salaries.md" in result.stderr


def test_a_long_list_of_skipped_pages_is_shortened_but_fully_counted(tmp_path, capsys):
    _pages(tmp_path / "pages", "finance/a.md", *(f"security/{number}.md" for number in range(7)))

    build_manifest(tmp_path / "pages", tmp_path / "manifest.csv", targets=_quotas(finance=1))

    report = capsys.readouterr().err
    assert "7 skipped: Unmapped handbook path" in report
    assert report.count("security/") == 5
    assert "and 2 more" in report


def test_the_report_says_when_nothing_was_skipped(tmp_path, capsys):
    _pages(tmp_path / "pages", "finance/a.md")

    build_manifest(tmp_path / "pages", tmp_path / "manifest.csv", targets=_quotas(finance=1))

    assert "1 of 1 pages selected, 0 skipped" in capsys.readouterr().err


def test_a_strange_file_name_cannot_write_raw_characters_to_the_terminal(tmp_path, capsys):
    # U+202E reverses the text after it, so a raw copy could disguise a file name.
    _pages(tmp_path / "pages", "finance/a.md", "finance/\u202etxt.md")

    build_manifest(tmp_path / "pages", tmp_path / "manifest.csv", targets=_quotas(finance=1))

    report = capsys.readouterr().err
    assert r"\u202e" in report
    assert report.isascii()


def test_an_unmet_quota_still_reports_why_pages_were_skipped(tmp_path, capsys):
    _pages(tmp_path / "pages", "Finance/a.md")

    with pytest.raises(ValueError, match="Not enough eligible pages"):
        build_manifest(tmp_path / "pages", tmp_path / "manifest.csv", targets=_quotas(finance=1))

    assert "1 skipped: Path differs from its mapping rule in upper or lower case" in capsys.readouterr().err


def test_a_page_that_cannot_be_read_stops_the_build(tmp_path):
    _pages(tmp_path / "pages", "finance/a.md")
    # UnicodeDecodeError is a ValueError, so a careless "except ValueError" would hide it.
    (tmp_path / "pages" / "finance" / "broken.md").write_bytes(b"\xff\xfe\xff")

    with pytest.raises(UnicodeDecodeError):
        build_manifest(tmp_path / "pages", tmp_path / "manifest.csv", targets=_quotas(finance=1))

    assert not (tmp_path / "manifest.csv").exists()


# --- 5. Folders are not pages -----------------------------------------------------


def test_a_folder_whose_name_ends_in_md_is_not_a_page(tmp_path, capsys):
    _pages(tmp_path / "pages", "finance/folder.md/page.md")

    selected = build_manifest(tmp_path / "pages", tmp_path / "manifest.csv", targets=_quotas(finance=1))

    assert [page.source_path for page in selected] == ["finance/folder.md/page.md"]
    assert "1 of 1 pages selected, 0 skipped" in capsys.readouterr().err


def test_an_upper_case_file_ending_is_found_on_every_system(tmp_path):
    # Today Windows finds this page and Linux leaves it out without a word.
    _pages(tmp_path / "pages", "finance/POLICY.MD")

    selected = build_manifest(tmp_path / "pages", tmp_path / "manifest.csv", targets=_quotas(finance=1))

    assert [page.source_path for page in selected] == ["finance/POLICY.MD"]


def test_an_unmet_quota_counts_the_eligible_pages_too(tmp_path, capsys):
    _pages(tmp_path / "pages", "finance/a.md", "security/b.md")

    with pytest.raises(ValueError, match="Not enough eligible pages"):
        build_manifest(tmp_path / "pages", tmp_path / "manifest.csv", targets=_quotas(finance=2))

    report = capsys.readouterr().err
    assert "0 of 2 pages selected, 2 skipped" in report
    assert "1 skipped: Eligible, but a quota could not be met" in report


# --- 6. Files that cannot be read yet ---------------------------------------------
# Only Markdown and PDF are read today. A customer who hands over Word files must see that
# they are missing, instead of believing that people can ask about them.


def _listed(report, reason):
    """Return the paths printed under one reason."""
    found = re.search(rf"^  {re.escape(reason)}\n((?: {{6}}.*\n?)*)", report, re.M)
    assert found, f"{reason!r} is not in the report:\n{report}"
    return found[1].splitlines()


def test_files_that_are_not_markdown_are_counted_by_kind_and_named(tmp_path, capsys):
    root = tmp_path / "pages"
    _pages(root, "finance/a.md", "finance/budget.docx", "finance/deep/travel.docx",
           "finance/rules.xlsx", "finance/notes.txt", "finance/old.markdown")

    selected = build_manifest(root, tmp_path / "manifest.csv", targets=_quotas(finance=1))

    # Reported, but never taken: a Word file read as Markdown would be nonsense.
    assert [page.source_path for page in selected] == ["finance/a.md"]
    report = capsys.readouterr().err
    assert "1 of 6 pages selected, 5 skipped" in report
    assert _listed(report, "2 skipped: Not a Markdown or PDF file (.docx)") == [
        "      'finance/budget.docx'", "      'finance/deep/travel.docx'",
    ]
    assert _listed(report, "1 skipped: Not a Markdown or PDF file (.xlsx)") == ["      'finance/rules.xlsx'"]
    assert _listed(report, "1 skipped: Not a Markdown or PDF file (.txt)") == ["      'finance/notes.txt'"]
    assert _listed(report, "1 skipped: Not a Markdown or PDF file (.markdown)") == ["      'finance/old.markdown'"]


def test_one_kind_of_file_is_counted_once_whatever_its_case(tmp_path, capsys):
    _pages(tmp_path / "pages", "finance/a.md", "finance/b.docx", "finance/c.DOCX", "finance/d.Docx")

    build_manifest(tmp_path / "pages", tmp_path / "manifest.csv", targets=_quotas(finance=1))

    assert "3 skipped: Not a Markdown or PDF file (.docx)" in capsys.readouterr().err


def test_a_file_without_an_ending_is_reported_too(tmp_path, capsys):
    _pages(tmp_path / "pages", "finance/a.md", "finance/README")

    build_manifest(tmp_path / "pages", tmp_path / "manifest.csv", targets=_quotas(finance=1))

    assert _listed(capsys.readouterr().err, "1 skipped: Not a Markdown or PDF file (no ending)") == [
        "      'finance/README'"
    ]


def test_many_files_of_one_kind_are_shortened_and_do_not_hide_another_kind(tmp_path, capsys):
    # Hundreds of pictures are normal. The one Word file among them is what the reader must see.
    _pages(tmp_path / "pages", "finance/a.md", "finance/z.docx", *(f"finance/{n}.png" for n in range(7)))

    build_manifest(tmp_path / "pages", tmp_path / "manifest.csv", targets=_quotas(finance=1))

    report = capsys.readouterr().err
    assert len(_listed(report, "7 skipped: Not a Markdown or PDF file (.png)")) == 6
    assert "and 2 more" in report
    assert _listed(report, "1 skipped: Not a Markdown or PDF file (.docx)") == ["      'finance/z.docx'"]


def test_a_folder_is_not_reported_as_an_unread_file(tmp_path, capsys):
    _pages(tmp_path / "pages", "finance/a.md", "finance/archive.docx/b.docx")

    build_manifest(tmp_path / "pages", tmp_path / "manifest.csv", targets=_quotas(finance=1))

    assert _listed(capsys.readouterr().err, "1 skipped: Not a Markdown or PDF file (.docx)") == [
        "      'finance/archive.docx/b.docx'"
    ]


def test_a_strange_file_ending_cannot_write_raw_characters_to_the_terminal(tmp_path, capsys):
    # The ending is printed in the reason as well as in the path, so both must be escaped.
    _pages(tmp_path / "pages", "finance/a.md", "finance/b.\u202efdp")

    build_manifest(tmp_path / "pages", tmp_path / "manifest.csv", targets=_quotas(finance=1))

    report = capsys.readouterr().err
    assert r"Not a Markdown or PDF file (.\u202efdp)" in report
    assert report.isascii()


def test_a_customer_with_only_unusable_pdf_files_is_told_why_nothing_was_selected(tmp_path):
    _pages(tmp_path / "pages", "guide/handbook.pdf", "money/salaries.pdf")
    (tmp_path / "manifest.csv").write_text("old", encoding="utf-8")

    result, manifest = _customer_build(tmp_path)

    assert result.returncode != 0
    assert "No eligible pages" in result.stderr
    assert "2 skipped: PDF is damaged" in result.stderr
    assert manifest.read_text(encoding="utf-8") == "old"


# --- 7. Folders that are only links -----------------------------------------------
# A link can lead anywhere on the computer. Following it could put pages in the manifest
# that the customer never handed over, so it is named in the report and never opened.

LINKED = "1 skipped: Linked folder, not opened"


def test_a_linked_folder_is_named_and_its_pages_are_not_taken(tmp_path, capsys):
    root = tmp_path / "pages"
    _pages(root, "finance/a.md")
    _pages(tmp_path / "outside", "salaries.md", "deep/bonus.md", "scan.pdf")
    link_folder(root / "finance" / "linked", tmp_path / "outside")

    # A quota of 1 would hide a second eligible page, so the report is checked as well.
    selected = build_manifest(root, tmp_path / "manifest.csv", targets=_quotas(finance=1))

    assert [page.source_path for page in selected] == ["finance/a.md"]
    report = capsys.readouterr().err
    # The link counts once. Nothing behind it is counted or named.
    assert "1 of 2 pages selected, 1 skipped" in report
    assert _listed(report, LINKED) == ["      'finance/linked'"]
    assert "salaries" not in report and "bonus" not in report and ".pdf" not in report


def test_a_customer_never_gets_a_page_from_outside_the_folder(tmp_path):
    # Without quotas every eligible page is taken, so a followed link would show here.
    _pages(tmp_path / "pages", "guide/a.md")
    _pages(tmp_path / "outside", "salaries.md")
    link_folder(tmp_path / "pages" / "guide" / "linked", tmp_path / "outside")

    result, manifest = _customer_build(tmp_path)

    assert result.returncode == 0, result.stderr
    assert list(_rows(manifest)) == ["guide/a.md"]
    assert LINKED in result.stderr


def test_a_link_back_to_its_own_folder_does_not_repeat_pages(tmp_path, capsys):
    root = tmp_path / "pages"
    _pages(root, "finance/a.md")
    link_folder(root / "finance" / "again", root / "finance")

    selected = build_manifest(root, tmp_path / "manifest.csv", targets=_quotas(finance=1))

    assert [page.source_path for page in selected] == ["finance/a.md"]
    assert "1 of 2 pages selected, 1 skipped" in capsys.readouterr().err


def test_a_linked_folder_with_a_page_name_is_reported_as_alink_folder(tmp_path, capsys):
    root = tmp_path / "pages"
    _pages(root, "finance/a.md")
    _pages(tmp_path / "outside", "salaries.md")
    link_folder(root / "finance" / "linked.md", tmp_path / "outside")

    build_manifest(root, tmp_path / "manifest.csv", targets=_quotas(finance=1))

    assert _listed(capsys.readouterr().err, LINKED) == ["      'finance/linked.md'"]


def test_a_customer_with_only_a_linked_folder_is_told_why_nothing_was_selected(tmp_path):
    _pages(tmp_path / "outside", "handbook.md")
    link_folder(tmp_path / "pages" / "guide", tmp_path / "outside")
    (tmp_path / "manifest.csv").write_text("old", encoding="utf-8")

    result, manifest = _customer_build(tmp_path)

    assert result.returncode != 0
    assert "No eligible pages" in result.stderr and LINKED in result.stderr
    assert manifest.read_text(encoding="utf-8") == "old"


def test_a_folder_that_cannot_be_read_stops_the_build(tmp_path, monkeypatch):
    # Skipping it would leave out every page inside without a word.
    _pages(tmp_path / "pages", "finance/a.md", "finance/locked/b.md")
    real = Path.iterdir

    def refuse(path):
        if path.name == "locked":
            raise PermissionError(13, "Access is denied")
        return real(path)

    monkeypatch.setattr(Path, "iterdir", refuse)

    with pytest.raises(PermissionError):
        build_manifest(tmp_path / "pages", tmp_path / "manifest.csv", targets=_quotas(finance=1))

    assert not (tmp_path / "manifest.csv").exists()


def test_the_customers_folder_may_itself_be_alink_folder(tmp_path):
    # Whoever runs the command chose this folder, so opening it is what they asked for.
    _pages(tmp_path / "real", "finance/a.md")
    link_folder(tmp_path / "pages", tmp_path / "real")

    selected = build_manifest(tmp_path / "pages", tmp_path / "manifest.csv", targets=_quotas(finance=1))

    assert [page.source_path for page in selected] == ["finance/a.md"]


# --- 8. Files that are only links -------------------------------------------------

LINKED_FILE = "1 skipped: Linked file, not opened"


def test_a_linked_file_is_named_and_not_taken(tmp_path, capsys, monkeypatch):
    root = tmp_path / "pages"
    _pages(root, "finance/b.md")
    _pages(tmp_path / "outside", "salaries.md")
    # "a.md" comes first, so with a quota of 1 it would be chosen instead of the real page.
    link_file(root / "finance" / "a.md", tmp_path / "outside" / "salaries.md", monkeypatch)

    selected = build_manifest(root, tmp_path / "manifest.csv", targets=_quotas(finance=1))

    assert [page.source_path for page in selected] == ["finance/b.md"]
    report = capsys.readouterr().err
    assert "1 of 2 pages selected, 1 skipped" in report
    assert _listed(report, LINKED_FILE) == ["      'finance/a.md'"]
    # Where the link leads is not the reader's business.
    assert "salaries" not in report


def test_a_linked_file_of_another_kind_is_reported_as_a_link(tmp_path, capsys, monkeypatch):
    root = tmp_path / "pages"
    _pages(root, "finance/a.md")
    _pages(tmp_path / "outside", "scan.pdf")
    link_file(root / "finance" / "scan.pdf", tmp_path / "outside" / "scan.pdf", monkeypatch)

    build_manifest(root, tmp_path / "manifest.csv", targets=_quotas(finance=1))

    assert _listed(capsys.readouterr().err, LINKED_FILE) == ["      'finance/scan.pdf'"]
