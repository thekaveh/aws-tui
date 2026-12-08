from __future__ import annotations

import errno
import os
from pathlib import Path

import pytest

from aws_tui.fsync import fsync_directory

posix_only = pytest.mark.skipif(os.name != "posix", reason="directory fsync is POSIX only")


@posix_only
def test_a_default_fsync_ignores_a_directory_it_cannot_open(tmp_path: Path) -> None:
    fsync_directory(tmp_path / "missing")


@posix_only
def test_a_strict_fsync_raises_when_the_directory_cannot_be_opened(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        fsync_directory(tmp_path / "missing", strict=True)


@posix_only
def test_a_strict_fsync_refuses_a_symlinked_directory(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)

    # The errno is the assertion; the message text differs by platform.
    with pytest.raises(OSError) as caught:  # noqa: PT011
        fsync_directory(link, strict=True)
    assert caught.value.errno == errno.ELOOP
