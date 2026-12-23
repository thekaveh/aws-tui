from __future__ import annotations

import errno
import os
from pathlib import Path

import pytest

from aws_tui import fsync as fsync_module
from aws_tui.fsync import fsync_directory, fsync_directory_descriptor, full_fsync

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


@pytest.mark.skipif(not hasattr(fsync_module.fcntl, "F_FULLFSYNC"), reason="macOS only")
def test_full_fsync_flushes_the_drive_cache_where_the_platform_offers_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []
    real_fcntl = fsync_module.fcntl.fcntl

    def recording_fcntl(fd: int, cmd: int, *args: object) -> object:
        if cmd == fsync_module.fcntl.F_FULLFSYNC:
            calls.append("F_FULLFSYNC")
        return real_fcntl(fd, cmd, *args)

    monkeypatch.setattr(fsync_module.fcntl, "fcntl", recording_fcntl)
    monkeypatch.setattr(os, "fsync", lambda fd: calls.append("fsync"))
    with (tmp_path / "file").open("wb") as handle:
        full_fsync(handle.fileno())

    assert calls == ["F_FULLFSYNC"]


@pytest.mark.skipif(not hasattr(fsync_module.fcntl, "F_FULLFSYNC"), reason="macOS only")
def test_full_fsync_falls_back_to_fsync_when_the_file_system_refuses_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []

    def refuse(fd: int, cmd: int, *args: object) -> object:
        raise OSError(errno.ENOTSUP, "F_FULLFSYNC is not supported")

    monkeypatch.setattr(fsync_module.fcntl, "fcntl", refuse)
    monkeypatch.setattr(os, "fsync", lambda fd: calls.append("fsync"))
    with (tmp_path / "file").open("wb") as handle:
        full_fsync(handle.fileno())

    assert calls == ["fsync"]


def test_full_fsync_reports_a_failed_flush(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A file flush that fails means the data may not be on disk: the caller must know."""
    if fsync_module.fcntl is not None and hasattr(fsync_module.fcntl, "F_FULLFSYNC"):

        def refuse(fd: int, cmd: int, *args: object) -> object:
            raise OSError(errno.ENOTSUP, "F_FULLFSYNC is not supported")

        monkeypatch.setattr(fsync_module.fcntl, "fcntl", refuse)

    def fail(fd: int) -> None:
        raise OSError(errno.EIO, os.strerror(errno.EIO))

    monkeypatch.setattr(os, "fsync", fail)
    with (
        (tmp_path / "file").open("wb") as handle,
        pytest.raises(OSError, match=os.strerror(errno.EIO)) as failed,
    ):
        full_fsync(handle.fileno())

    assert failed.value.errno == errno.EIO


@posix_only
def test_a_refused_directory_descriptor_sync_is_ignored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(fd: int, *args: object) -> object:
        raise OSError(errno.EINVAL, "directory fsync is not supported")

    monkeypatch.setattr(os, "fsync", fail)
    if fsync_module.fcntl is not None:
        monkeypatch.setattr(fsync_module.fcntl, "fcntl", fail)
    fd = os.open(tmp_path, os.O_RDONLY)
    try:
        fsync_directory_descriptor(fd)
    finally:
        os.close(fd)
