from __future__ import annotations

import errno
import os
from pathlib import Path

import pytest

from aws_tui.fsync import fsync_directory

posix_only = pytest.mark.skipif(os.name != "posix", reason="directory fsync is POSIX only")


@posix_only
def test_a_directory_that_cannot_be_opened_is_ignored(tmp_path: Path) -> None:
    fsync_directory(tmp_path / "missing")


@posix_only
def test_a_refused_fsync_is_ignored_and_closes_the_descriptor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    descriptors: list[int] = []

    def refuse(fd: int) -> None:
        descriptors.append(fd)
        raise OSError(errno.EINVAL, "directory fsync is not supported")

    monkeypatch.setattr(os, "fsync", refuse)
    fsync_directory(tmp_path)

    [fd] = descriptors
    with pytest.raises(OSError, match="Bad file descriptor"):
        os.fstat(fd)
