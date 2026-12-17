"""Durability helper shared by journal and config writers."""

from __future__ import annotations

import contextlib
import os
from pathlib import Path


def fsync_directory(path: Path) -> None:
    """Flush a directory entry to disk so a rename survives a crash.

    POSIX only: Windows has no directory fsync, and the call is a no-op there.
    A failure is ignored. The rename or unlink before it has already happened, so reporting an
    error would deny a change that is on disk. The flush only narrows the window in which a
    crash could lose it, and some network file systems refuse it every time.
    """
    if os.name != "posix":
        return
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        with contextlib.suppress(OSError):
            os.fsync(fd)
    finally:
        os.close(fd)


__all__ = ["fsync_directory"]
