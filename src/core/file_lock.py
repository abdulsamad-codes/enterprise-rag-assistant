"""A lock that one process holds on a file, on Windows and on Linux.

The operating system keeps it, so it ends with the process, even after a crash. The file
stays behind and means nothing by itself: only the lock on it counts.
"""

import errno
import os
from pathlib import Path

if os.name == "nt":
    import msvcrt

    def _lock(descriptor: int) -> None:
        msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
else:
    import fcntl

    def _lock(descriptor: int) -> None:
        # Not lockf: that lock would let the same process in twice, and would end as soon as
        # the process closed the file anywhere else.
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)

# What the two systems answer when another holder has the lock.
_TAKEN = (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK)


def owner_only(path: str, flags: int) -> int:
    """Open a file for open(..., opener=owner_only). A new one can be used by its owner only.

    The mode is given while the file is made. Set afterwards, somebody could open the file in
    between. Windows ignores it: there a file gets the rights of its folder.
    """
    return os.open(path, flags, 0o600)


class FileInUse(Exception):
    """Somebody else holds the lock."""


class FileLock:
    def __init__(self, path: Path) -> None:
        """Take the lock, or raise FileInUse at once. Any other OSError is left as it is."""
        self._file = open(path, "ab", opener=owner_only)
        try:
            # Windows locks from the current position, so every process must use the same one.
            self._file.seek(0)
            _lock(self._file.fileno())
        except OSError as error:
            self._file.close()
            if error.errno in _TAKEN:
                raise FileInUse from None
            raise

    def release(self) -> None:
        # Closing ends the lock. The file is kept: if it were deleted, two processes could
        # each lock a different file with the same name.
        self._file.close()
