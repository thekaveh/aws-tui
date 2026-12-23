"""Durability helpers shared by journal, config and local file writers."""

from __future__ import annotations

import contextlib
import os
from pathlib import Path
from types import ModuleType

fcntl: ModuleType | None
try:
    import fcntl
except ImportError:  # Windows has no fcntl; os.fsync flushes through the file's handle there.
    fcntl = None


def full_fsync(fd: int) -> None:
    """Flush a file's data to stable storage, or raise.

    On macOS, fsync only hands the data to the drive, which can keep it in a volatile cache;
    ``F_FULLFSYNC`` also flushes that cache. A file system that refuses ``F_FULLFSYNC``, such
    as a network share, gets a plain fsync. A failure of that fsync is raised: the data may
    not be on disk.
    """
    full = getattr(fcntl, "F_FULLFSYNC", None) if fcntl is not None else None
    if fcntl is not None and full is not None:
        try:
            fcntl.fcntl(fd, full)
            return
        except OSError:
            pass
    os.fsync(fd)


def fsync_directory_descriptor(fd: int, *, full: bool = True) -> None:
    """Flush an open directory so a rename into it survives a crash; POSIX only, best effort.

    ``full`` also flushes the drive's cache (see :func:`full_fsync`), which makes every
    write handed to the drive before it durable. It costs a few milliseconds, so the local
    file system does it once per publish, and only fsyncs the files and staged folders.

    A failure is ignored, as in :func:`fsync_directory`: the rename before it has already
    happened, and some network file systems refuse a directory flush every time.
    """
    if os.name != "posix":
        return
    with contextlib.suppress(OSError):
        if full:
            full_fsync(fd)
        else:
            os.fsync(fd)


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


__all__ = ["fsync_directory", "fsync_directory_descriptor", "full_fsync"]
