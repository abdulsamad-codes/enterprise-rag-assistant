"""Links for tests, made in the way each system allows without extra rights."""

import os
import shutil
from pathlib import Path


def link_folder(link, target):
    """Make a folder that is only a link."""
    link.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        # Windows refuses symbolic links to ordinary users, but not this kind (a junction).
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)


def link_file(link, target, monkeypatch):
    """Make a file that is only a link, or a copy that says it is one where links are refused."""
    link.parent.mkdir(parents=True, exist_ok=True)
    try:
        link.symlink_to(target)
    except OSError:
        # Without this the tests would skip on Windows. CI runs them with real links.
        if target.exists():
            shutil.copy(target, link)
        real = Path.is_symlink
        monkeypatch.setattr(Path, "is_symlink", lambda path: path == link or real(path))
