"""Durability helper shared by journal and config writers."""

from __future__ import annotations

import os
from pathlib import Path


def fsync_directory(path: Path, *, strict: bool = False) -> None:
    """Flush a directory entry to disk so a rename survives a crash.

    POSIX only: Windows has no directory fsync, and the call is a no-op there.
    By default a failure is ignored, because the rename has already happened and this only
    narrows the window in which it could be lost. A ``strict`` caller needs the flush to have
    happened, so a failure raises, and it refuses a symlinked directory.
    """
    if os.name != "posix":
        return
    flags = os.O_RDONLY | (getattr(os, "O_NOFOLLOW", 0) if strict else 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        if strict:
            raise
        return
    try:
        os.fsync(fd)
    except OSError:
        if strict:
            raise
    finally:
        os.close(fd)
