"""The second step of ingest: every page gets current vectors, and access never waits for it.

docs/09-embeddings-design.md, section 4. A small fake model stands in for the real one, so these
tests run everywhere.
"""

import hashlib
import sqlite3
from contextlib import closing

import pytest

from src.core.chunk_store import VECTOR_LENGTH, ChunkStore
from src.core.config import KNOWN_DEPARTMENTS, allowed_departments
from src.ingestion import ingest as ingest_module
from src.ingestion.chunking import Chunk
from src.ingestion.ingest import ingest
from src.retrieval import embeddings

A, B, C, D = "company/a.md", "company/b.md", "finance/c.md", "finance/d.md"
DEPARTMENTS = {A: "general", B: "general", C: "finance", D: "finance"}


def page_text(source, words="first"):
    # Two sections, long enough to stay two chunks.
    body = " ".join([f"{words} words of {source}"] * 12)
    return f"---\ntitle: Title of {source}\n---\n\n## One\n\n{body}\n\n## Two\n\nMore {body}\n"


class FakeModel:
    """Gives each text its own vector, and notes every text it was asked for."""

    def __init__(self, version="model-a:1", before=lambda text: None):
        self.version = version
        self.before = before
        self.asked = []

    def vector(self, text):
        block = hashlib.sha256(f"{self.version} {text}".encode()).digest()
        # Parts of 256 are exact in 32 bits, so they read back unchanged.
        return [number / 256 for number in block * (VECTOR_LENGTH // len(block))]

    def embed(self, text):
        assert isinstance(text, str)  # One text per call: the real model needs that.
        self.before(text)
        self.asked.append(text)
        return self.vector(text)


class Corpus:
    """Pages on disk, their manifest and their database."""

    def __init__(self, root):
        self.root = root
        self.database = str(root / "chunks.db")
        self.pages = {source: page_text(source) for source in DEPARTMENTS}

    def write(self):
        lines = ["source_path,department,sha256"]
        for source, text in self.pages.items():
            page = self.root / "data" / DEPARTMENTS[source] / source
            page.parent.mkdir(parents=True, exist_ok=True)
            page.write_bytes(text.encode())
            digest = hashlib.sha256(text.encode()).hexdigest()
            lines.append(f"{source},{DEPARTMENTS[source]},{digest}")
        (self.root / "manifest.csv").write_text("\n".join(lines) + "\n", encoding="utf-8")

    def run(self, model, **options):
        """One ingest run, as a program of its own would do it."""
        self.write()
        return self.run_as_it_is(model, **options)

    def run_as_it_is(self, model, **options):
        # Without a model, opened exactly as the command line does it today.
        options_of_store = {} if model is None else {"vectors": True}
        with closing(ChunkStore(self.database, **options_of_store)) as store:
            return ingest(
                self.root / "manifest.csv", self.root / "data", store, model=model, **options
            )

    def chunks(self, departments=KNOWN_DEPARTMENTS):
        with closing(ChunkStore(self.database)) as store:
            return store.get_chunks(departments)

    def vectors(self, version="model-a:1", departments=KNOWN_DEPARTMENTS):
        with closing(ChunkStore(self.database, vectors=True)) as store:
            return {k: list(v) for k, v in store.get_vectors(departments, version).items()}

    def due(self, version="model-a:1"):
        with closing(ChunkStore(self.database, vectors=True)) as store:
            return [document_id for document_id, _ in store.pages_without_vectors(version)]

    def sql(self, statement, *values):
        """Change the file as another program would, without waiting for a lock."""
        with closing(sqlite3.connect(self.database, timeout=0)) as connection, connection:
            assert connection.execute(statement, values).rowcount > 0

    def assert_complete(self, model):
        """Every chunk has the vector of its own title and text, without blanks at the ends."""
        assert self.vectors(model.version) == {
            chunk.chunk_id: model.vector(f"{chunk.title}\n{chunk.text}".strip())
            for chunk in self.chunks()
        }
        assert self.due(model.version) == []


def pages_of(texts):
    """The pages that the texts given to the model came from."""
    return [source for source in DEPARTMENTS if any(f"Title of {source}\n" in t for t in texts)]


@pytest.fixture
def corpus(tmp_path):
    return Corpus(tmp_path)


@pytest.fixture
def ready(corpus):
    """Four pages that already have their vectors."""
    corpus.run(FakeModel())
    return corpus


# ---------- What gets new vectors ----------


def test_the_first_run_gives_every_chunk_the_vector_of_its_title_and_text(corpus):
    model = FakeModel()

    report = corpus.run(model)

    corpus.assert_complete(model)
    assert len(corpus.chunks()) == len(model.asked) == 8
    assert (report.loaded, report.embedded) == (4, 4)


def test_a_run_with_nothing_new_does_not_ask_the_model(ready):
    model = FakeModel()

    report = ready.run(model)

    assert model.asked == []
    assert (report.unchanged, report.embedded) == (4, 0)
    ready.assert_complete(model)


def test_one_edited_page_renews_only_its_own_vectors(ready):
    before = ready.vectors()
    ready.pages[B] = page_text(B, "edited")
    model = FakeModel()

    report = ready.run(model)

    assert pages_of(model.asked) == [B]
    assert len(model.asked) == 2
    assert (report.loaded, report.unchanged, report.embedded) == (1, 3, 1)
    ready.assert_complete(model)
    changed = {key for key, vector in ready.vectors().items() if before[key] != vector}
    assert changed == {f"{B}#000", f"{B}#001"}


def test_a_new_model_renews_all_vectors_and_keeps_the_chunks(ready):
    chunks = ready.chunks()
    model = FakeModel("model-b:1")

    report = ready.run(model)

    assert (report.loaded, report.unchanged, report.embedded) == (0, 4, 4)
    assert ready.chunks() == chunks
    ready.assert_complete(model)
    # Nothing of the old model is left to be compared with a question of the new one.
    assert ready.vectors("model-a:1") == {}


def test_a_new_chunking_version_renews_all_chunks_and_vectors(ready, monkeypatch):
    monkeypatch.setattr(ingest_module, "CHUNKING_VERSION", "a new one")
    monkeypatch.setattr(
        ingest_module,
        "chunk_document",
        lambda source, department, text: [
            Chunk(f"{source}#000", source, department, "one piece", f"Title of {source}")
        ],
    )
    model = FakeModel()

    report = ready.run(model)

    assert (report.loaded, report.embedded) == (4, 4)
    assert len(ready.chunks()) == 4
    ready.assert_complete(model)


def test_a_page_changed_while_embeddings_were_off_gets_vectors_later(ready):
    ready.pages[C] = page_text(C, "edited")
    ready.run(None)
    assert ready.due() == [C]
    model = FakeModel()

    report = ready.run(model)

    assert pages_of(model.asked) == [C]
    assert (report.loaded, report.unchanged, report.embedded) == (0, 4, 1)
    ready.assert_complete(model)


def test_a_page_without_text_is_not_given_to_the_model(ready):
    ready.pages[D] = "\n"
    model = FakeModel()

    report = ready.run(model)

    assert model.asked == []
    assert (report.empty, report.embedded) == (1, 0)
    ready.assert_complete(model)


def test_without_a_model_ingest_works_as_before(corpus):
    report = corpus.run(None)

    assert (report.loaded, report.embedded) == (4, 0)
    with closing(sqlite3.connect(corpus.database)) as connection:
        for table in ("chunks", "documents"):
            columns = [row[1] for row in connection.execute(f"PRAGMA table_info({table})")]
            assert not [name for name in columns if "vector" in name]


# ---------- Groups, and runs that stop half-way ----------


@pytest.fixture
def groups(monkeypatch):
    """Groups of two pages, and the pages of each group that was saved."""
    monkeypatch.setattr(ingest_module, "PAGES_PER_GROUP", 2)
    saved = []
    real = ChunkStore.save_vectors

    def recording(self, pages, version):
        pages = list(pages)
        real(self, pages, version)
        saved.append([page.document_id for page in pages])

    monkeypatch.setattr(ChunkStore, "save_vectors", recording)
    return saved


def test_vectors_are_saved_in_groups(corpus, groups):
    # The service builds its index again after every save, so not page by page. One save at the
    # end would lose everything when a long first run is interrupted.
    del corpus.pages[D]

    corpus.run(FakeModel())

    assert groups == [[A, B], [C]]


def test_a_run_with_nothing_new_saves_nothing(ready, groups):
    ready.run(FakeModel())

    assert groups == []


class Stop(Exception):
    pass


def stop_at(page):
    def before(text):
        if f"Title of {page}\n" in text:
            raise Stop

    return before


def test_an_interrupted_run_continues_with_the_pages_that_are_left(corpus, groups):
    with pytest.raises(Stop):
        corpus.run(FakeModel(before=stop_at(D)))
    # The first group is safe, and C was not saved without its neighbour D.
    assert corpus.due() == [C, D]
    model = FakeModel()

    report = corpus.run(model)

    assert pages_of(model.asked) == [C, D]
    assert (report.unchanged, report.embedded) == (4, 2)
    corpus.assert_complete(model)


def test_all_texts_are_current_before_the_model_starts(ready):
    # If the model fails, keyword search still has today's documents.
    for source in (A, D):
        ready.pages[source] = page_text(source, "edited")

    with pytest.raises(Stop):
        ready.run(FakeModel(before=stop_at(A)))

    texts = {chunk.document_id: chunk.text for chunk in ready.chunks()}
    assert "edited" in texts[A] and "edited" in texts[D]
    # The old vectors are gone with the old text. The other pages keep theirs.
    assert ready.due() == [A, D]


def test_another_program_can_write_while_the_model_works(ready):
    # The model can need many minutes. A lock would stop every other program for that long.
    def write(text):
        ready.sql("UPDATE documents SET department = department")

    model = FakeModel("model-b:1", before=write)

    ready.run(model)

    ready.assert_complete(model)


def test_a_page_that_changes_while_the_model_works_gets_no_wrong_vectors(corpus):
    def change(text):
        if f"Title of {B}\n" in text:
            corpus.sql("UPDATE documents SET checksum = 'new text' WHERE document_id = ?", B)

    with pytest.raises(ValueError, match=B):
        corpus.run(FakeModel(before=change))

    assert not [key for key in corpus.vectors() if key.startswith(B)]


# ---------- Access never waits for the model ----------


def readable(corpus):
    """The pages a new hire can find, in either search."""
    general = allowed_departments("new_hire")
    by_vector = {key.split("#")[0] for key in corpus.vectors(departments=general)}
    return {chunk.document_id for chunk in corpus.chunks(general)} | by_vector


def leave_the_manifest(corpus):
    del corpus.pages[C]


def become_restricted(corpus):
    # As if C was stored before a rule made it a finance page. It keeps its old vectors.
    corpus.sql("UPDATE chunks SET department = 'general' WHERE document_id = ?", C)
    corpus.sql("UPDATE documents SET department = 'general' WHERE document_id = ?", C)
    assert readable(corpus) == {A, B, C}


WITHDRAWN = [leave_the_manifest, become_restricted]


@pytest.mark.parametrize("withdraw", WITHDRAWN)
def test_withdrawn_access_is_gone_before_the_model_starts(ready, withdraw):
    withdraw(ready)
    seen = []

    # A new model, so that there is work to do in every case.
    model = FakeModel("model-b:1", before=lambda text: seen.append(readable(ready)))
    ready.run(model, max_removed_share=1)

    assert seen and all(pages <= {A, B} for pages in seen)
    general = allowed_departments("new_hire")
    assert {key.split("#")[0] for key in ready.vectors("model-b:1", general)} == {A, B}


@pytest.mark.parametrize("withdraw", WITHDRAWN)
def test_withdrawn_access_stays_gone_when_the_model_fails(ready, withdraw):
    withdraw(ready)

    with pytest.raises(Stop):
        ready.run(FakeModel("model-b:1", before=stop_at(A)), max_removed_share=1)

    assert readable(ready) == {A, B}


def test_a_page_that_cannot_be_loaded_stops_the_run_before_the_model(ready):
    become_restricted(ready)
    ready.write()
    (ready.root / "data" / "general" / A).write_text("not what the manifest lists")
    model = FakeModel("model-b:1")

    with pytest.raises(ValueError, match="checksum"):
        ready.run_as_it_is(model)

    assert model.asked == []
    assert readable(ready) == {A, B}


# ---------- The version ----------

# The digest of everything that decides a vector, for each version of our rules. After a change,
# raise TEXT_VERSION in src/retrieval/embeddings.py and save the new digest here.
SAVED = {"1": "7b4d1fc270c49df06d97c68c7b507c12693e4cdbd1664b4a267f42045b0f2327"}


def test_a_change_to_the_text_or_its_limit_needs_a_new_version():
    chunk = Chunk("x.md#000", "x.md", "general", "Ask your manager.", "Leave", section="How")
    untitled = Chunk("y.md#000", "y.md", "general", "Ask your manager.")
    decides = [
        embeddings.text_of(chunk),
        embeddings.text_of(untitled),
        embeddings.MAX_TOKENS,
        sorted(embeddings.MODEL_FILES.items()),
    ]
    digest = hashlib.sha256(repr(decides).encode()).hexdigest()

    assert SAVED.get(embeddings.TEXT_VERSION) == digest


def test_the_version_names_the_model_and_our_rules():
    _, model_hash = embeddings.MODEL_FILES["onnx/model_quint8_avx2.onnx"]

    assert embeddings.VECTOR_VERSION == f"{model_hash}:{embeddings.TEXT_VERSION}"
    # ingest and the service both take it from the model they use.
    assert embeddings.EmbeddingModel.version == embeddings.VECTOR_VERSION


@pytest.mark.parametrize(
    ("title", "text", "expected"),
    [
        ("Leave", "Ask early.", "Leave\nAsk early."),
        ("", "Ask early.", "Ask early."),
        # A chunk can end with a line break. The trial that chose the model left it out.
        ("Leave", "Ask early.\n", "Leave\nAsk early."),
    ],
)
def test_the_model_gets_the_words_that_keyword_search_gets(title, text, expected):
    assert embeddings.text_of(Chunk("x#000", "x", "general", text, title)) == expected
