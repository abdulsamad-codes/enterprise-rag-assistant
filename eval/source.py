"""Where a measurement came from (FR-09).

The code version, the question sets, the models, and the documents where they are read from a
stored database. The other checks take their pages from a set or from code that is named.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
from collections.abc import Iterable, Mapping
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _git(root: Path, *arguments: str) -> str:
    # Git would look for a repository in the folders above too, and name the wrong version.
    environment = os.environ | {"GIT_CEILING_DIRECTORIES": str(root.parent)}
    done = subprocess.run(
        ["git", *arguments], cwd=root, env=environment, capture_output=True, text=True,
        check=True, timeout=30,
    )
    return done.stdout.strip()


def code_version(root: Path = ROOT) -> dict:
    """The commit, and whether files differ from it. None where Git cannot tell."""
    try:
        return {
            "commit": _git(root, "rev-parse", "HEAD"),
            "changed": bool(_git(root, "status", "--porcelain")),
        }
    except (OSError, subprocess.SubprocessError):
        return {"commit": None, "changed": None}


def digest(content: bytes) -> str:
    # With the same line endings everywhere, so Windows and Linux agree on a file.
    return hashlib.sha256(content.replace(b"\r\n", b"\n")).hexdigest()


def documents_of(chunks) -> dict:
    """The number of chunks, and one checksum of all of them.

    Not of the pages: the same pages cut differently give other search results.
    """
    checksum, number = hashlib.sha256(), 0
    for chunk in sorted(chunks, key=lambda chunk: chunk.chunk_id):
        # The title counts too, because search and the model get it. As JSON, so text that
        # moves from one field or chunk to the next cannot leave the checksum the same.
        row = [chunk.chunk_id, chunk.department, chunk.title, chunk.text]
        checksum.update(json.dumps(row).encode("ascii") + b"\n")
        number += 1
    return {"chunks": number, "sha256": checksum.hexdigest()}


def source_of(question_files: Iterable[Path] = (), models: Mapping[str, str] | None = None) -> dict:
    return {
        "code": code_version(),
        # Names only: a path can hold the name of a person or a customer.
        "question_sets": {path.name: digest(path.read_bytes()) for path in question_files},
        "models": dict(models or {}),
    }
