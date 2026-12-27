"""
Prevent two capture runs from using the same data directory at once.
"""

from __future__ import annotations

import os
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO, Iterator

# What: Name of the lock file inside the data directory.
# Business rule: A full run deletes stored captures, so a check started from the
# phone must never overlap with it.
# Format: File name.
LOCK_FILE_NAME = "run.lock"


class RunInProgressError(Exception):
    """
    Report that another capture run holds the lock.
    """


def acquire(handle: BinaryIO) -> None:
    """
    Lock an open file without waiting.

    Parameters
    ----------
    handle : BinaryIO
        Open lock file.

    Raises
    ------
    OSError
        If another process holds the lock.

    Note
    ----
    The operating system frees the lock when the file closes or the process
    ends, so a crash never leaves a stale lock.
    """
    if os.name == "nt":
        import msvcrt

        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)


@contextmanager
def run_lock(data_dir: Path) -> Iterator[None]:
    """
    Hold the capture lock for the duration of a block.

    Parameters
    ----------
    data_dir : Path
        Quote and raw capture root.

    Returns
    -------
    Iterator[None]
        Context that owns the lock.

    Raises
    ------
    RunInProgressError
        If another run holds the lock.
    """
    data_dir.mkdir(parents=True, exist_ok=True)
    with (data_dir / LOCK_FILE_NAME).open("ab") as handle:
        handle.seek(0)
        try:
            acquire(handle)
        except OSError:
            raise RunInProgressError("Another run is already in progress.") from None
        yield
