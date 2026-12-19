"""Contracts for deterministic selection and manifest output."""

from itertools import permutations

import pytest

from src.ingestion.manifest import PageCandidate, select_pages, write_manifest


_PAGES = (
    PageCandidate("engineering/a/1.md", "engineering", 150, "a"),
    PageCandidate("engineering/a/2.md", "engineering", 150, "b"),
    PageCandidate("engineering/b/1.md", "engineering", 150, "c"),
)


@pytest.mark.parametrize("pages", list(permutations(_PAGES)))
def test_folder_rotation_is_independent_of_discovery_order(pages):
    selected = select_pages(pages, targets={"engineering": 2})

    # The first round visits both folders before taking a second page from one.
    assert selected == (_PAGES[0], _PAGES[2])


def test_empty_manifest_still_contains_its_header(tmp_path):
    output = tmp_path / "nested" / "manifest.csv"

    write_manifest(iter(()), output)

    assert output.read_bytes() == b"source_path,department,sha256\n"


def test_manifest_accepts_a_one_use_iterator(tmp_path):
    output = tmp_path / "manifest.csv"

    write_manifest(reversed(_PAGES), output)

    assert output.read_text(encoding="utf-8").splitlines()[1:] == [
        "engineering/a/1.md,engineering,a",
        "engineering/a/2.md,engineering,b",
        "engineering/b/1.md,engineering,c",
    ]
