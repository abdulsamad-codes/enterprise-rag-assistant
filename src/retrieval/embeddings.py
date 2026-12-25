"""Turn a text into a vector, with a model that runs on this computer.

The design is docs/09-embeddings-design.md, sections 5 to 7. Nothing here is used unless search
by meaning is switched on with EMBEDDINGS_ENABLED. Importing this file loads none of the model's
packages.
"""

import hashlib
import os
from pathlib import Path

from src.ingestion.chunking import Chunk

# The only files we accept, with their size in bytes and SHA-256 hash. Another model gives other
# vectors, which cannot be compared with the stored ones.
MODEL_FILES = {
    "onnx/model_quint8_avx2.onnx": (
        98_247_878,
        "a6022dd8220ea6f6595562a1328ee216f4a94faa55362f2f4747c80f1e78772e",
    ),
    "tokenizer.json": (
        25_301_672,
        "4f2842d568e2724370aec203652a42ac783c7937f8347a1a2cc7506d71f1582f",
    ),
}

# The model's word pieces, not words. Longer texts take more time and memory, so they are cut.
MAX_TOKENS = 1024

# Raise this when text_of or MAX_TOKENS changes. The stored vectors were made with the old rule,
# and a new number makes the next ingest renew them. A test fails if it is forgotten.
TEXT_VERSION = "1"

# Stored with every page's vectors. Vectors of two versions are never compared.
VECTOR_VERSION = f"{MODEL_FILES['onnx/model_quint8_avx2.onnx'][1]}:{TEXT_VERSION}"


class EmbeddingModelError(RuntimeError):
    """The model cannot be used. The message names the setting or list to correct."""


def embedding_model() -> "EmbeddingModel | None":
    """Return the model if EMBEDDINGS_ENABLED switches it on, or None if it is off."""
    enabled = os.environ.get("EMBEDDINGS_ENABLED", "")
    if enabled in ("", "0"):
        return None
    # Never a guess: someone who writes "true" would believe that it is on.
    if enabled != "1":
        raise EmbeddingModelError("EMBEDDINGS_ENABLED must be 1 or 0")
    folder = os.environ.get("EMBEDDINGS_MODEL_DIR", "")
    if not folder.strip():  # An empty path would mean the current folder.
        raise EmbeddingModelError("EMBEDDINGS_MODEL_DIR must name the folder with the model")
    return EmbeddingModel(Path(folder))


def _checked(folder: Path, name: str) -> bytes:
    """Return the content of a model file, or raise if it is not exactly the file we expect."""
    size, digest = MODEL_FILES[name]
    content = None
    try:
        file = Path(folder) / name
        # The size first: the setting may name a folder with something huge in it.
        if file.is_file() and file.stat().st_size == size:
            content = file.read_bytes()
    except OSError:
        pass  # A file that cannot be read gets the same message as a missing one.
    if content is None or hashlib.sha256(content).hexdigest() != digest:
        # The setting's name, never its value: a path can tell a reader about the server.
        raise EmbeddingModelError(
            f"EMBEDDINGS_MODEL_DIR: {name} is missing or is not the right file"
        )
    return content


def text_of(chunk: Chunk) -> str:
    """Return the text that stands for a chunk: its page's title, then its own words."""
    # The same words that keyword search uses. A chunk often leaves out the subject that its
    # title names. Blanks at the ends would change the vector without changing the meaning.
    return f"{chunk.title or ''}\n{chunk.text}".strip()


class EmbeddingModel:
    """The model, loaded once and then used by all threads."""

    version = VECTOR_VERSION

    def __init__(self, folder: Path):
        # Both files are checked before any package sees one of them.
        model, tokenizer = (_checked(folder, name) for name in MODEL_FILES)

        # ONNX Runtime can send usage events to Microsoft. This must be set before the import,
        # and always, so that a value from outside cannot switch them on again.
        os.environ["ORT_DISABLE_TELEMETRY"] = "1"
        try:
            # Imported here because these packages are optional.
            import numpy
            import onnxruntime
            from tokenizers import Tokenizer, Truncation
        except ImportError:
            raise EmbeddingModelError(
                "Install requirements-embeddings.txt to use search by meaning"
            ) from None
        self._numpy = numpy

        options = onnxruntime.SessionOptions()
        options.log_severity_level = 3  # Errors only.
        # Both are loaded from the checked bytes. Given a path, a package would open the file
        # again, and it could have been swapped since the check.
        self._session = onnxruntime.InferenceSession(
            model, options, providers=["CPUExecutionProvider"]
        )
        encoder = Tokenizer.from_str(tokenizer.decode("utf-8"))
        # The file can bring its own settings for these two, so both are set here.
        encoder.padding = None
        encoder.truncation = Truncation(
            max_length=MAX_TOKENS, strategy="longest_first", direction="right"
        )
        self._tokenizer = encoder.compile()

    def embed(self, text: str):
        """Return the text's vector: 384 numbers (numpy, float32), scaled to length 1."""
        numpy = self._numpy
        # One text per call. In a group, this model rounds a text's numbers differently depending
        # on its neighbours, so the same text would get different vectors.
        ids = numpy.array([self._tokenizer.encode(text).ids], dtype=numpy.int64)
        inputs = {"input_ids": ids, "attention_mask": numpy.ones_like(ids)}
        output = self._session.run(None, inputs)[0]
        # The model's makers use the vector of the first word piece for the whole text.
        vector = output[0, 0] if output.ndim == 3 else output[0]
        # With length 1, search can compare two vectors by multiplying them.
        return (vector / numpy.linalg.norm(vector)).astype(numpy.float32)
