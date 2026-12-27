"""Staging files a killed writer leaves behind, and the rule for removing them.

Each writer names its staging file ``<prefix><pid>-<random>``. A sweep removes a staging file only
when the process that named it is gone, so a live writer's file is never touched.
"""

from __future__ import annotations

import contextlib
import os
import time
from pathlib import Path

# A pid that is absent here may belong to a live writer in another PID namespace (a container,
# or another host sharing the folder). A stage is swept only once it has been idle this long.
_STAGE_MIN_IDLE_SECONDS = 60 * 60


def stage_prefix(prefix: str) -> str:
    """Return ``prefix`` with this process's id, so a later sweep can tell the owner."""
    return f"{prefix}{os.getpid()}-"


def sweep_orphaned_stages(directory: Path, prefix: str, suffix: str = "") -> int:
    """Remove staging files whose owning process has exited; return how many were removed.

    A file is removed only when its name is ``<prefix><pid>-...<suffix>``, it is a regular
    file rather than a symlink, its process id is not running, and it has been unmodified
    for an hour. A live owner, an unknown owner, a recent stage and any name outside this
    scheme keep their files. Windows is not swept: there, signal 0 terminates a process
    instead of probing it.
    """
    if os.name != "posix":
        return 0
    try:
        entries = list(directory.iterdir())
    except OSError:
        return 0
    removed = 0
    for entry in entries:
        name = entry.name
        if not name.startswith(prefix) or (suffix and not name.endswith(suffix)):
            continue
        pid_text = name[len(prefix) :].partition("-")[0]
        if not (pid_text.isascii() and pid_text.isdigit()) or not owner_has_exited(int(pid_text)):
            continue
        if entry.is_symlink() or not entry.is_file():
            continue
        try:
            idle_seconds = time.time() - entry.stat(follow_symlinks=False).st_mtime
        except OSError:
            continue
        if idle_seconds < _STAGE_MIN_IDLE_SECONDS:
            continue
        with contextlib.suppress(OSError):
            entry.unlink()
            removed += 1
    return removed


def owner_has_exited(pid: int) -> bool:
    """Tell whether process ``pid`` has certainly exited. POSIX only.

    Any doubt, such as a pid that is running, unknown or not ours to signal, answers False.
    """
    # A digit string too large for a pid is not a live process of ours; it is never swept.
    if pid <= 0 or pid >= 2**31 or pid == os.getpid():
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except OSError:
        return False
    return False
