import pytest

from src.core.config import KNOWN_DEPARTMENTS
from src.ingestion.departments import DEPARTMENT_MAPPINGS, department_for


@pytest.mark.parametrize(
    "source_path, expected_dept",
    [
        ("people-group/general-onboarding/index.md", "onboarding"),
        ("people-group/general-onboarding/tanewki-tips.md", "people"),
        ("people-group/general-onboarding/_index.md", "people"),
        ("people-group/general-onboarding/mr-buddies.md", "onboarding"),
        ("people-group/general-onboarding/onboarding-buddies.md", "onboarding"),
        ("eta/corporate-it/end-user-services/onboarding101/linux-onboarding101.md", "onboarding"),
        ("people-group/time-off-and-absence/policy.md", "people"),
        ("people-policies/code-of-conduct.md", "people"),
        ("total-rewards/compensation/ranges.md", "people"),
        ("hiring/interviewing.md", "people"),
        ("labor-and-employment-notices/poster.md", "people"),
        ("finance/accounting/process.md", "finance"),
        ("engineering/workflow/git.md", "engineering"),
        ("company/mission.md", "general"),
        ("about/index.md", "general"),
        ("values/culture.md", "general"),
        ("communication/style-guide.md", "general"),
        ("leadership/principles.md", "general"),
        ("tools-and-tips/terminal.md", "general"),
    ],
)
def test_valid_paths_map_to_correct_department(source_path: str, expected_dept: str):
    """Verify that legitimate relative handbook paths map to their designated department."""
    assert department_for(source_path) == expected_dept


@pytest.mark.parametrize(
    "path, expected",
    [
        ("people-group/general-onboardingx/x.md", "people"),  # Near-miss must NOT become onboarding
        ("people-group/general-onboarding", "onboarding"),  # Folder name alone
    ],
)
def test_segment_boundaries(path: str, expected: str):
    """Verify exact segment boundary isolation."""
    assert department_for(path) == expected


@pytest.mark.parametrize(
    "path",
    [
        "finance/readmes./x.md",
        "finance/readmes /x.md",
        "people-group/folder./x.md",
    ],
)
def test_segments_with_windows_stripped_characters_are_rejected(path: str):
    """Reject segments whose trailing dot or space could be stripped by Windows."""
    with pytest.raises(ValueError):
        department_for(path)


@pytest.mark.parametrize(
    "path",
    [
        "finance/readmes:stream/x.md",
        "finance/README~1/x.md",
        "finance/readmes\u200b/x.md",
        "finance/\uff26\uff29\uff2e\uff21\uff2e\uff23\uff25/x.md",
    ],
)
def test_segments_reject_exotic_characters(path: str):
    """Reject path characters that could bypass clear department boundaries."""
    with pytest.raises(ValueError):
        department_for(path)


@pytest.mark.parametrize(
    "invalid_path",
    [
        "finance/readmes/danielle-ritter.md",  # Excluded personal readmes
        "finance/jihu-support/release-certification.md",  # Excluded software process
        "finance/Readmes/x.md",  # Case-insensitive exclusion check
        "finance/JIHU-SUPPORT/x.md",  # Case-insensitive exclusion check
        "security/guide.md",  # Unmapped handbook section
        "people-group/../security/guide.md",  # Path traversal attempt
        "people-groupx/test.md",  # Partial segment match attempt
        "People-Group/index.md",  # Incorrect casing (fail closed)
        "/people-group/index.md",  # Leading slash (absolute path)
        "C:/people-group/index.md",  # Windows absolute path
        "people-group\\index.md",  # Backslash separator
        "people-group//x.md",  # Empty segment
        "people-group/./x.md",  # Dot segment
        "people-group/x.md/",  # Trailing slash
        "people-group/x.md\n",  # Control character / newline
        "eta/corporate-it/end-user-services/other.md",  # Unmapped sibling path
        "eta/corporate-it/x.md",  # Unmapped parent path
        "",  # Empty path
        None,  # Non-string input
    ],
)
def test_invalid_or_excluded_paths_raise_value_error(invalid_path: str):
    """Verify that unmapped, excluded, or maliciously formatted paths fail closed."""
    with pytest.raises(ValueError):
        department_for(invalid_path)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "path",
    [
        # The strict rule is "people". The folder's own rule is "onboarding", which every role reads.
        "people-group/general-onboarding/Tanewki-tips.md",
        "people-group/general-onboarding/_INDEX.md",
        # A different case earlier in the path must not hide the rule either.
        "people-group/General-Onboarding/tanewki-tips.md",
        "people-group/General-Onboarding/mr-buddies.md",
        "People-Group/general-onboarding/mr-buddies.md",
        "eta/corporate-it/end-user-services/Onboarding101/x.md",
    ],
)
def test_a_rule_matched_only_by_ignoring_case_refuses_the_path(path: str):
    """A near-miss on the strict rule must never fall back to a wider one."""
    with pytest.raises(ValueError, match="case"):
        department_for(path)


@pytest.mark.parametrize(
    "path, expected",
    [
        # Only the part a rule spells out is compared. Page names may use any case.
        ("people-group/general-onboarding/Mr-Buddies.md", "onboarding"),
        ("people-group/Time-Off/Policy.md", "people"),
        ("engineering/README.md", "engineering"),
        # Not the same folder, whatever the case, so the wider rule is the right one.
        ("people-group/General-Onboardingx/x.md", "people"),
    ],
)
def test_case_outside_the_matched_rule_does_not_matter(path: str, expected: str):
    assert department_for(path) == expected


def test_every_mapped_department_is_a_known_department():
    # Catch mapping typos before they produce labels the access policy does not recognize.
    mapped_departments = set(DEPARTMENT_MAPPINGS.values())
    assert mapped_departments <= KNOWN_DEPARTMENTS
