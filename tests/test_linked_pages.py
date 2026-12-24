"""Ingestion never reads a page through a link inside the data folder.

A page's department comes from where it lies. A link can show a restricted file at an open
path, and everyone could then ask about it. The manifest checksum does not help: whoever
builds the manifest through the same link gets the checksum of the restricted file.
"""

import hashlib

import pytest

from src.core.chunk_store import ChunkStore
from src.core.config import KNOWN_DEPARTMENTS
from src.ingestion.ingest import ingest
from tests.links import link_folder

SECRET = "The chief executive earns five million"


def _page(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def _manifest(tmp_path, *rows):
    """List pages with the checksum of the text given for each."""
    lines = ["source_path,department,sha256"]
    lines += [f"{path},{department},{hashlib.sha256(text.encode()).hexdigest()}" for path, department, text in rows]
    manifest = tmp_path / "manifest.csv"
    manifest.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return manifest


@pytest.fixture
def store():
    store = ChunkStore(":memory:")
    yield store
    store.close()


def _stored(store):
    return {chunk.document_id for chunk in store.get_chunks(KNOWN_DEPARTMENTS)}


def _link_out_of_data(tmp_path):
    _page(tmp_path / "outside" / "policy.md", SECRET)
    link_folder(tmp_path / "data" / "general" / "company", tmp_path / "outside")


def _link_to_another_department(tmp_path):
    _page(tmp_path / "data" / "finance" / "finance" / "policy.md", SECRET)
    link_folder(tmp_path / "data" / "general" / "company", tmp_path / "data" / "finance" / "finance")


def _department_is_a_link(tmp_path):
    # Comparing with the department folder after following it would miss this one.
    _page(tmp_path / "data" / "finance" / "company" / "policy.md", SECRET)
    link_folder(tmp_path / "data" / "general", tmp_path / "data" / "finance")


@pytest.mark.parametrize(
    "make_link", [_link_out_of_data, _link_to_another_department, _department_is_a_link]
)
def test_a_page_behind_a_link_is_refused_and_not_stored(tmp_path, store, make_link):
    make_link(tmp_path)
    manifest = _manifest(tmp_path, ("company/policy.md", "general", SECRET))

    with pytest.raises(ValueError, match="link") as caught:
        ingest(manifest, tmp_path / "data", store)

    # The message names the page to repair, but not where the link leads.
    assert "company/policy.md" in str(caught.value)
    assert "outside" not in str(caught.value)
    assert store.count() == 0


def test_an_ingested_page_that_becomes_a_link_is_refused(tmp_path, store):
    # Its checksum has not changed, so an early "nothing changed" would let it pass.
    _page(tmp_path / "data" / "general" / "company" / "policy.md", SECRET)
    manifest = _manifest(tmp_path, ("company/policy.md", "general", SECRET))
    assert ingest(manifest, tmp_path / "data", store).chunks == 1

    (tmp_path / "data" / "general" / "company").rename(tmp_path / "outside")
    link_folder(tmp_path / "data" / "general" / "company", tmp_path / "outside")

    with pytest.raises(ValueError, match="link"):
        ingest(manifest, tmp_path / "data", store)


def test_a_link_does_not_delay_the_removal_of_withdrawn_pages(tmp_path, store):
    # The same rule as for a missing page: withdrawn access never waits for a repair.
    names = [f"finance/{number}.md" for number in range(5)]
    for name in names:
        _page(tmp_path / "data" / "finance" / name, name)
    ingest(_manifest(tmp_path, *((name, "finance", name) for name in names)), tmp_path / "data", store)
    _link_out_of_data(tmp_path)
    kept = [(name, "finance", name) for name in names[1:]]

    with pytest.raises(ValueError, match="link"):
        ingest(_manifest(tmp_path, ("company/policy.md", "general", SECRET), *kept), tmp_path / "data", store)

    assert _stored(store) == set(names[1:])


def test_the_data_folder_may_itself_be_a_link(tmp_path, store):
    # Whoever runs the command chose this folder, for example on another drive.
    _page(tmp_path / "real" / "general" / "company" / "policy.md", "Open to all")
    link_folder(tmp_path / "data", tmp_path / "real")
    manifest = _manifest(tmp_path, ("company/policy.md", "general", "Open to all"))

    assert ingest(manifest, tmp_path / "data", store).chunks == 1
