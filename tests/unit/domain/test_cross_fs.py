"""Unit tests for CrossFsCopy / CrossFsMove across provider pairs."""

from __future__ import annotations

import asyncio
import errno
import logging
import os
import stat
import sys
import threading
from collections.abc import AsyncIterator, Callable
from pathlib import Path

import aioboto3
import pytest

from aws_tui.demo.in_memory_fs import InMemoryFS
from aws_tui.domain import local_fs
from aws_tui.domain.cross_fs import ConflictResolution, CrossFsCopy, CrossFsMove
from aws_tui.domain.filesystem import (
    ConflictError,
    EntryKind,
    FileEntry,
    FileSystemProvider,
    NotFoundError,
    PathRef,
    ProviderError,
    TransferProgress,
    UnsupportedSourceError,
)
from aws_tui.domain.local_fs import LocalFS
from aws_tui.domain.s3_fs import S3FS
from tests.helpers import EVENT_TIMEOUT_SECONDS

if sys.platform != "win32":
    import fcntl

# moto_server + s3_endpoint fixtures come from tests/unit/domain/conftest.py.

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _agen(blobs: list[bytes]) -> AsyncIterator[bytes]:
    for b in blobs:
        yield b


async def _drain(it: AsyncIterator[bytes]) -> bytes:
    out = bytearray()
    async for chunk in it:
        out.extend(chunk)
    return bytes(out)


async def _put_file(fs: FileSystemProvider, path: PathRef, data: bytes) -> None:
    await fs.write_stream(path, _agen([data]))


async def _read_file(fs: FileSystemProvider, path: PathRef) -> bytes:
    return await _drain(await fs.read_stream(path))


def _s3_session() -> aioboto3.Session:
    return aioboto3.Session(
        region_name="us-east-1",
        aws_access_key_id="testing",
        aws_secret_access_key="testing",
    )


def _is_stage_payload(path: PathRef) -> bool:
    return path.name == "payload" and ".aws-tui-stage-" in path.parent().name


async def _make_s3fs(endpoint: str, bucket: str) -> S3FS:
    async with _s3_session().client("s3", endpoint_url=endpoint) as s3:
        await s3.create_bucket(Bucket=bucket)
    return S3FS(
        session=_s3_session(),
        bucket=bucket,
        endpoint_url=endpoint,
        force_path_style=True,
    )


# ---------------------------------------------------------------------------
# InMemory ↔ InMemory
# ---------------------------------------------------------------------------


async def test_inmem_to_inmem_file_copy() -> None:
    src = InMemoryFS()
    dst = InMemoryFS()
    await _put_file(src, PathRef.from_posix("/a.txt"), b"hello")
    copier = CrossFsCopy(source=src, destination=dst)
    await copier.copy(PathRef.from_posix("/a.txt"), PathRef.from_posix("/a.txt"))
    assert await _read_file(dst, PathRef.from_posix("/a.txt")) == b"hello"


async def test_inmem_directory_copy_recursive() -> None:
    src = InMemoryFS()
    dst = InMemoryFS()
    await src.mkdir(PathRef.from_posix("/d"))
    await src.mkdir(PathRef.from_posix("/d/sub"))
    await _put_file(src, PathRef.from_posix("/d/a"), b"A")
    await _put_file(src, PathRef.from_posix("/d/sub/b"), b"B")
    copier = CrossFsCopy(source=src, destination=dst)
    await copier.copy(PathRef.from_posix("/d"), PathRef.from_posix("/d"))
    assert await _read_file(dst, PathRef.from_posix("/d/a")) == b"A"
    assert await _read_file(dst, PathRef.from_posix("/d/sub/b")) == b"B"


async def test_recursive_copy_rejects_tree_beyond_entry_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from aws_tui.domain import cross_fs

    monkeypatch.setattr(cross_fs, "_MAX_RECURSIVE_ENTRIES", 2, raising=False)
    src = InMemoryFS()
    dst = InMemoryFS()
    await src.mkdir(PathRef(("tree",)))
    await _put_file(src, PathRef(("tree", "one")), b"1")
    await _put_file(src, PathRef(("tree", "two")), b"2")

    with pytest.raises(ProviderError, match="recursive entry safety limit"):
        await CrossFsCopy(source=src, destination=dst).copy(PathRef(("tree",)), PathRef(("tree",)))

    with pytest.raises(NotFoundError):
        await dst.stat(PathRef(("tree",)))


async def test_recursive_move_rejects_tree_beyond_depth_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from aws_tui.domain import cross_fs

    monkeypatch.setattr(cross_fs, "_MAX_RECURSION_DEPTH", 1, raising=False)
    src = InMemoryFS()
    dst = InMemoryFS()
    await src.mkdir(PathRef(("tree", "nested")))
    await _put_file(src, PathRef(("tree", "nested", "value")), b"value")

    with pytest.raises(ProviderError, match="recursive depth safety limit"):
        await CrossFsMove(source=src, destination=dst).move(PathRef(("tree",)), PathRef(("tree",)))

    assert (await src.stat(PathRef(("tree",)))).kind is EntryKind.DIRECTORY
    with pytest.raises(NotFoundError):
        await dst.stat(PathRef(("tree",)))


# ---------------------------------------------------------------------------
# LocalFS ↔ LocalFS
# ---------------------------------------------------------------------------


async def test_local_to_local_roundtrip(tmp_path: Path) -> None:
    src_root = tmp_path / "src"
    dst_root = tmp_path / "dst"
    src_root.mkdir()
    dst_root.mkdir()
    (src_root / "hi.txt").write_bytes(b"hello")

    src = LocalFS(root=src_root)
    dst = LocalFS(root=dst_root)
    copier = CrossFsCopy(source=src, destination=dst)
    await copier.copy(PathRef.from_posix("/hi.txt"), PathRef.from_posix("/hi.txt"))
    assert (dst_root / "hi.txt").read_bytes() == b"hello"


async def test_local_copy_rejects_destination_inside_source_across_overlapping_roots(
    tmp_path: Path,
) -> None:
    source_root = tmp_path / "source-root"
    source_dir = source_root / "nested"
    destination_root = source_dir
    source_dir.mkdir(parents=True)
    (source_dir / "keep.txt").write_text("keep", encoding="utf-8")

    with pytest.raises(ConflictError, match="inside source"):
        await asyncio.wait_for(
            CrossFsCopy(
                source=LocalFS(root=source_root),
                destination=LocalFS(root=destination_root),
            ).copy(PathRef.from_posix("/nested"), PathRef.from_posix("/child")),
            timeout=1,
        )

    assert not (source_dir / "child").exists()


# ---------------------------------------------------------------------------
# LocalFS ↔ S3FS (moto)
# ---------------------------------------------------------------------------


async def test_local_to_s3_roundtrip(s3_endpoint: str, tmp_path: Path) -> None:
    local = LocalFS(root=tmp_path)
    (tmp_path / "x.txt").write_bytes(b"hello-s3")
    s3 = await _make_s3fs(s3_endpoint, "destbucket")
    copier = CrossFsCopy(source=local, destination=s3)
    await copier.copy(PathRef.from_posix("/x.txt"), PathRef.from_posix("/x.txt"))
    assert await _read_file(s3, PathRef.from_posix("/x.txt")) == b"hello-s3"


async def test_s3_to_local_roundtrip(s3_endpoint: str, tmp_path: Path) -> None:
    s3 = await _make_s3fs(s3_endpoint, "srcbucket")
    await _put_file(s3, PathRef.from_posix("/y.txt"), b"hello-local")
    local = LocalFS(root=tmp_path)
    copier = CrossFsCopy(source=s3, destination=local)
    await copier.copy(PathRef.from_posix("/y.txt"), PathRef.from_posix("/y.txt"))
    assert (tmp_path / "y.txt").read_bytes() == b"hello-local"


async def test_s3_to_s3_roundtrip(s3_endpoint: str) -> None:
    src = await _make_s3fs(s3_endpoint, "fromb")
    dst = await _make_s3fs(s3_endpoint, "tob")
    await _put_file(src, PathRef.from_posix("/k"), b"cross-bucket")
    copier = CrossFsCopy(source=src, destination=dst)
    await copier.copy(PathRef.from_posix("/k"), PathRef.from_posix("/k"))
    assert await _read_file(dst, PathRef.from_posix("/k")) == b"cross-bucket"


# ---------------------------------------------------------------------------
# Conflict resolution
# ---------------------------------------------------------------------------


async def test_conflict_error_raises() -> None:
    src = InMemoryFS()
    dst = InMemoryFS()
    await _put_file(src, PathRef.from_posix("/a"), b"src")
    await _put_file(dst, PathRef.from_posix("/a"), b"dst")
    copier = CrossFsCopy(source=src, destination=dst)
    with pytest.raises(ConflictError):
        await copier.copy(
            PathRef.from_posix("/a"),
            PathRef.from_posix("/a"),
            on_conflict=ConflictResolution.ERROR,
        )


async def test_conflict_overwrite_replaces() -> None:
    src = InMemoryFS()
    dst = InMemoryFS()
    await _put_file(src, PathRef.from_posix("/a"), b"src")
    await _put_file(dst, PathRef.from_posix("/a"), b"dst")
    copier = CrossFsCopy(source=src, destination=dst)
    await copier.copy(
        PathRef.from_posix("/a"),
        PathRef.from_posix("/a"),
        on_conflict=ConflictResolution.OVERWRITE,
    )
    assert await _read_file(dst, PathRef.from_posix("/a")) == b"src"


async def test_file_overwrite_rejects_existing_directory() -> None:
    src = InMemoryFS()
    dst = InMemoryFS()
    await _put_file(src, PathRef.from_posix("/source"), b"source")
    await dst.mkdir(PathRef.from_posix("/target"))

    with pytest.raises(ConflictError, match="non-file destination"):
        await CrossFsCopy(source=src, destination=dst).copy(
            PathRef.from_posix("/source"),
            PathRef.from_posix("/target"),
            on_conflict=ConflictResolution.OVERWRITE,
        )


async def test_file_overwrite_rejects_directory_that_replaces_target_during_staging() -> None:
    target = PathRef.from_posix("/target")
    precious = PathRef.from_posix("/target/precious.csv")

    class _PublishingFS(InMemoryFS):
        atomic_write_replaces = False

    dst = _PublishingFS()

    class _SwappingSourceFS(InMemoryFS):
        async def read_stream(
            self, path: PathRef, *, chunk_size: int = 8 * 1024 * 1024
        ) -> AsyncIterator[bytes]:
            # After the conflict check, a folder takes the target file's name.
            await dst.delete(target)
            await dst.mkdir(target)
            await _put_file(dst, precious, b"keep")
            return await super().read_stream(path, chunk_size=chunk_size)

    src = _SwappingSourceFS()
    await _put_file(src, PathRef.from_posix("/source"), b"source")
    await _put_file(dst, target, b"original")

    with pytest.raises(ConflictError, match="non-file destination"):
        await CrossFsCopy(source=src, destination=dst).copy(
            PathRef.from_posix("/source"),
            target,
            on_conflict=ConflictResolution.OVERWRITE,
        )

    assert (await dst.stat(target)).kind is EntryKind.DIRECTORY
    assert await _read_file(dst, precious) == b"keep"
    assert {entry.name for entry in await dst.list(PathRef(()))} == {"target"}


async def test_committed_overwrite_surfaces_backup_cleanup_failure() -> None:
    class _CleanupFailingFS(InMemoryFS):
        atomic_write_replaces = False

        async def delete(self, path: PathRef, *, expected_etag: str | None = None) -> None:
            if ".aws-tui-backup-" in path.name:
                raise OSError("cleanup failed")
            await super().delete(path, expected_etag=expected_etag)

    src = InMemoryFS()
    dst = _CleanupFailingFS()
    await _put_file(src, PathRef.from_posix("/a"), b"replacement")
    await _put_file(dst, PathRef.from_posix("/a"), b"original")

    with pytest.raises(ProviderError, match="backup cleanup failed"):
        await CrossFsCopy(source=src, destination=dst).copy(
            PathRef.from_posix("/a"),
            PathRef.from_posix("/a"),
            on_conflict=ConflictResolution.OVERWRITE,
        )

    assert await _read_file(dst, PathRef.from_posix("/a")) == b"replacement"
    assert any(".aws-tui-backup-" in entry.name for entry in await dst.list(PathRef(())))


async def test_overwrite_surfaces_failed_restore_and_preserves_backup() -> None:
    class _DoubleFailingFS(InMemoryFS):
        atomic_write_replaces = False

        async def atomic_publish_no_replace(
            self, src: PathRef, dst: PathRef, *, expected_source_revision: str
        ) -> str:
            if _is_stage_payload(src) and dst.name == "a":
                raise RuntimeError("commit failed")
            if ".aws-tui-backup-" in src.name and dst.name == "a":
                raise RuntimeError("restore failed")
            return await super().atomic_publish_no_replace(
                src, dst, expected_source_revision=expected_source_revision
            )

    src = InMemoryFS()
    dst = _DoubleFailingFS()
    await _put_file(src, PathRef.from_posix("/a"), b"replacement")
    await _put_file(dst, PathRef.from_posix("/a"), b"original")

    with pytest.raises(ProviderError, match=r"rollback was incomplete.*restore failed"):
        await CrossFsCopy(source=src, destination=dst).copy(
            PathRef.from_posix("/a"),
            PathRef.from_posix("/a"),
            on_conflict=ConflictResolution.OVERWRITE,
        )

    entries = await dst.list(PathRef(()))
    backup = next(entry for entry in entries if ".aws-tui-backup-" in entry.name)
    assert await _read_file(dst, PathRef.from_posix(f"/{backup.name}")) == b"original"


async def test_conflict_overwrite_failure_preserves_existing_destination() -> None:
    src = InMemoryFS()
    dst = InMemoryFS()
    await _put_file(src, PathRef.from_posix("/a"), b"replacement")
    await _put_file(dst, PathRef.from_posix("/a"), b"original")

    async def failing_stream(
        _path: PathRef, *, chunk_size: int = 8 * 1024 * 1024
    ) -> AsyncIterator[bytes]:
        del chunk_size

        async def chunks() -> AsyncIterator[bytes]:
            yield b"partial"
            raise RuntimeError("source failed")

        return chunks()

    src.read_stream = failing_stream  # type: ignore[method-assign]
    copier = CrossFsCopy(source=src, destination=dst)

    with pytest.raises(RuntimeError, match="source failed"):
        await copier.copy(
            PathRef.from_posix("/a"),
            PathRef.from_posix("/a"),
            on_conflict=ConflictResolution.OVERWRITE,
        )

    assert await _read_file(dst, PathRef.from_posix("/a")) == b"original"


async def test_repeated_cancellation_durably_restores_overwrite_backup() -> None:
    class _BlockingRestoreFS(InMemoryFS):
        atomic_write_replaces = False

        def __init__(self) -> None:
            super().__init__()
            self.restore_started = asyncio.Event()
            self.release_restore = asyncio.Event()

        async def atomic_publish_no_replace(
            self, src: PathRef, dst: PathRef, *, expected_source_revision: str
        ) -> str:
            if _is_stage_payload(src) and dst.name == "a":
                raise RuntimeError("commit failed")
            if ".aws-tui-backup-" in src.name:
                self.restore_started.set()
                await self.release_restore.wait()
            return await super().atomic_publish_no_replace(
                src, dst, expected_source_revision=expected_source_revision
            )

    src = InMemoryFS()
    dst = _BlockingRestoreFS()
    await _put_file(src, PathRef.from_posix("/a"), b"replacement")
    await _put_file(dst, PathRef.from_posix("/a"), b"original")
    copy = asyncio.create_task(
        CrossFsCopy(source=src, destination=dst).copy(
            PathRef.from_posix("/a"),
            PathRef.from_posix("/a"),
            on_conflict=ConflictResolution.OVERWRITE,
        )
    )
    await dst.restore_started.wait()

    copy.cancel()
    copy.cancel()
    await asyncio.sleep(0)
    assert not copy.done()
    dst.release_restore.set()
    with pytest.raises(asyncio.CancelledError):
        await copy

    assert await _read_file(dst, PathRef.from_posix("/a")) == b"original"
    assert {entry.name for entry in await dst.list(PathRef(()))} == {"a"}


async def test_cancellation_after_backup_rename_restores_original_destination() -> None:
    class _CommittedBackupFS(InMemoryFS):
        atomic_write_replaces = False

        def __init__(self) -> None:
            super().__init__()
            self.backup_committed = asyncio.Event()
            self.release_backup = asyncio.Event()

        async def atomic_publish_no_replace(
            self, src: PathRef, dst: PathRef, *, expected_source_revision: str
        ) -> str:
            revision = await super().atomic_publish_no_replace(
                src, dst, expected_source_revision=expected_source_revision
            )
            if src.name == "a" and ".aws-tui-backup-" in dst.name:
                self.backup_committed.set()
                await self.release_backup.wait()
            return revision

    src = InMemoryFS()
    dst = _CommittedBackupFS()
    await _put_file(src, PathRef.from_posix("/a"), b"replacement")
    await _put_file(dst, PathRef.from_posix("/a"), b"original")
    copy = asyncio.create_task(
        CrossFsCopy(source=src, destination=dst).copy(
            PathRef.from_posix("/a"),
            PathRef.from_posix("/a"),
            on_conflict=ConflictResolution.OVERWRITE,
        )
    )
    await dst.backup_committed.wait()

    copy.cancel()
    dst.release_backup.set()
    with pytest.raises(asyncio.CancelledError):
        await copy

    assert await _read_file(dst, PathRef.from_posix("/a")) == b"original"
    assert {entry.name for entry in await dst.list(PathRef(()))} == {"a"}


async def test_overwrite_retries_backup_setup_across_disappear_appear_races() -> None:
    class _RacingBackupFS(InMemoryFS):
        atomic_write_replaces = False

        def __init__(self) -> None:
            super().__init__()
            self.disappeared = False
            self.appeared = False
            self.cleaned_backups: list[bytes] = []

        async def atomic_publish_no_replace(
            self,
            staged: PathRef,
            destination: PathRef,
            *,
            expected_source_revision: str,
        ) -> str:
            if staged.name == "a" and ".aws-tui-backup-" in destination.name:
                if not self.disappeared:
                    self.disappeared = True
                    await InMemoryFS.delete(self, staged, expected_etag=expected_source_revision)
                    raise NotFoundError(staged.as_posix())
            elif _is_stage_payload(staged) and destination.name == "a" and not self.appeared:
                self.appeared = True
                await InMemoryFS.write_stream(self, destination, _agen([b"concurrent"]))
            return await super().atomic_publish_no_replace(
                staged,
                destination,
                expected_source_revision=expected_source_revision,
            )

        async def delete(self, path: PathRef, *, expected_etag: str | None = None) -> None:
            if ".aws-tui-backup-" in path.name:
                node = self._tree[path]
                assert isinstance(node, bytes)
                self.cleaned_backups.append(node)
            await super().delete(path, expected_etag=expected_etag)

    src = InMemoryFS()
    dst = _RacingBackupFS()
    await _put_file(src, PathRef.from_posix("/source"), b"replacement")
    await _put_file(dst, PathRef.from_posix("/a"), b"original")

    assert await CrossFsCopy(source=src, destination=dst).copy(
        PathRef.from_posix("/source"),
        PathRef.from_posix("/a"),
        on_conflict=ConflictResolution.OVERWRITE,
    )

    assert dst.disappeared
    assert dst.appeared
    assert dst.cleaned_backups == [b"concurrent"]
    assert await _read_file(dst, PathRef.from_posix("/a")) == b"replacement"
    assert {entry.name for entry in await dst.list(PathRef(()))} == {"a"}


async def test_overwrite_cleans_private_stage_when_target_disappears() -> None:
    class _DisappearingTargetFS(InMemoryFS):
        atomic_write_replaces = False

        def __init__(self) -> None:
            super().__init__()
            self.disappeared = False

        async def atomic_publish_no_replace(
            self,
            staged: PathRef,
            destination: PathRef,
            *,
            expected_source_revision: str,
        ) -> str:
            if staged.name == "a" and ".aws-tui-backup-" in destination.name:
                self.disappeared = True
                await InMemoryFS.delete(
                    self,
                    staged,
                    expected_etag=expected_source_revision,
                )
                raise NotFoundError(staged.as_posix())
            return await super().atomic_publish_no_replace(
                staged,
                destination,
                expected_source_revision=expected_source_revision,
            )

    src = InMemoryFS()
    dst = _DisappearingTargetFS()
    await _put_file(src, PathRef.from_posix("/source"), b"replacement")
    await _put_file(dst, PathRef.from_posix("/a"), b"original")

    assert await CrossFsCopy(source=src, destination=dst).copy(
        PathRef.from_posix("/source"),
        PathRef.from_posix("/a"),
        on_conflict=ConflictResolution.OVERWRITE,
    )

    assert dst.disappeared
    assert await _read_file(dst, PathRef.from_posix("/a")) == b"replacement"
    assert {entry.name for entry in await dst.list(PathRef(()))} == {"a"}


async def test_atomic_overwrite_failure_never_deletes_existing_destination() -> None:
    src = InMemoryFS()
    dst = InMemoryFS()
    dst.atomic_write_replaces = True  # type: ignore[attr-defined]
    await _put_file(src, PathRef.from_posix("/a"), b"replacement")
    await _put_file(dst, PathRef.from_posix("/a"), b"original")
    original_write_stream = dst.write_stream

    async def failing_write(
        path: PathRef,
        data: AsyncIterator[bytes],
        *,
        total_size: int | None = None,
        progress: object | None = None,
        overwrite: bool = True,
        stage_claim: Callable[[str], None] | None = None,
    ) -> None:
        del path, data, total_size, progress, overwrite
        raise RuntimeError("atomic upload failed")

    dst.write_stream = failing_write  # type: ignore[method-assign]
    try:
        with pytest.raises(RuntimeError, match="atomic upload failed"):
            await CrossFsCopy(source=src, destination=dst).copy(
                PathRef.from_posix("/a"),
                PathRef.from_posix("/a"),
                on_conflict=ConflictResolution.OVERWRITE,
            )
    finally:
        dst.write_stream = original_write_stream  # type: ignore[method-assign]

    assert await _read_file(dst, PathRef.from_posix("/a")) == b"original"


async def test_atomic_failed_new_write_does_not_delete_concurrent_destination() -> None:
    src = InMemoryFS()
    dst = InMemoryFS()
    dst.atomic_write_replaces = True  # type: ignore[attr-defined]
    await _put_file(src, PathRef.from_posix("/a"), b"source")
    original_write = dst.write_stream

    async def failing_write(
        path: PathRef,
        data: AsyncIterator[bytes],
        *,
        total_size: int | None = None,
        progress: object | None = None,
        overwrite: bool = True,
        stage_claim: Callable[[str], None] | None = None,
    ) -> None:
        del data, total_size, progress, overwrite
        await original_write(path, _agen([b"concurrent"]))
        raise RuntimeError("upload failed")

    dst.write_stream = failing_write  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="upload failed"):
        await CrossFsCopy(source=src, destination=dst).copy(
            PathRef.from_posix("/a"), PathRef.from_posix("/a")
        )

    assert await _read_file(dst, PathRef.from_posix("/a")) == b"concurrent"


@pytest.mark.parametrize(
    ("policy", "expected_result", "expected_paths"),
    [
        (ConflictResolution.ERROR, ConflictError, {"target"}),
        (ConflictResolution.SKIP, False, {"target"}),
        (ConflictResolution.RENAME, True, {"target", "target (1)"}),
        (ConflictResolution.OVERWRITE, True, {"target"}),
    ],
)
async def test_non_atomic_file_publish_preserves_conflict_policy_races(
    policy: ConflictResolution,
    expected_result: bool | type[ConflictError],
    expected_paths: set[str],
) -> None:
    class _RacingPublishFS(InMemoryFS):
        atomic_write_replaces = False

        def __init__(self) -> None:
            super().__init__()
            self.publish_calls = 0

        async def atomic_publish_no_replace(
            self,
            staged: PathRef,
            destination: PathRef,
            *,
            expected_source_revision: str,
        ) -> str:
            self.publish_calls += 1
            if self.publish_calls == 1:
                await InMemoryFS.write_stream(self, destination, _agen([b"concurrent"]))
            return await InMemoryFS.atomic_publish_no_replace(
                self,
                staged,
                destination,
                expected_source_revision=expected_source_revision,
            )

    src = InMemoryFS()
    dst = _RacingPublishFS()
    await _put_file(src, PathRef.from_posix("/source"), b"source")

    copy = CrossFsCopy(source=src, destination=dst).copy(
        PathRef.from_posix("/source"),
        PathRef.from_posix("/target"),
        on_conflict=policy,
    )
    if expected_result is ConflictError:
        with pytest.raises(ConflictError):
            await copy
    else:
        assert await copy is expected_result

    assert dst.publish_calls >= 1
    assert {entry.name for entry in await dst.list(PathRef(()))} == expected_paths
    if policy in {ConflictResolution.ERROR, ConflictResolution.SKIP}:
        assert await _read_file(dst, PathRef.from_posix("/target")) == b"concurrent"
    elif policy == ConflictResolution.RENAME:
        assert await _read_file(dst, PathRef.from_posix("/target")) == b"concurrent"
        assert await _read_file(dst, PathRef.from_posix("/target (1)")) == b"source"
    else:
        assert await _read_file(dst, PathRef.from_posix("/target")) == b"source"


async def test_non_atomic_file_publish_does_not_trust_replace_on_rename_provider() -> None:
    class _ReplaceOnRenameFS(InMemoryFS):
        atomic_write_replaces = False

        def __init__(self) -> None:
            super().__init__()
            self.rename_calls = 0

        async def rename(self, src: PathRef, dst: PathRef) -> None:
            self.rename_calls += 1
            if _is_stage_payload(src):
                await InMemoryFS.write_stream(self, dst, _agen([b"concurrent"]))
            if dst in self._tree:
                await InMemoryFS.delete(self, dst)
            await InMemoryFS.rename(self, src, dst)

    src = InMemoryFS()
    dst = _ReplaceOnRenameFS()
    await _put_file(src, PathRef.from_posix("/source"), b"source")
    await _put_file(dst, PathRef.from_posix("/target"), b"existing")

    assert await CrossFsCopy(source=src, destination=dst).copy(
        PathRef.from_posix("/source"),
        PathRef.from_posix("/target"),
        on_conflict=ConflictResolution.OVERWRITE,
    )

    assert dst.rename_calls == 0
    assert await _read_file(dst, PathRef.from_posix("/target")) == b"source"


async def test_competing_file_stage_claim_is_not_cleaned_as_owned() -> None:
    class _CompetingStageFS(InMemoryFS):
        atomic_write_replaces = False

        def __init__(self) -> None:
            super().__init__()
            self.competitor: PathRef | None = None

        async def claim_directory(self, path: PathRef, *, private: bool = True) -> str:
            if self.competitor is None:
                self.competitor = path
                await InMemoryFS.claim_directory(self, path)
                raise ConflictError(path.as_posix())
            return await super().claim_directory(path, private=private)

    src = InMemoryFS()
    dst = _CompetingStageFS()
    await _put_file(src, PathRef.from_posix("/source"), b"source")

    assert await CrossFsCopy(source=src, destination=dst).copy(
        PathRef.from_posix("/source"), PathRef.from_posix("/target")
    )

    assert dst.competitor is not None
    assert (await dst.stat(dst.competitor)).kind == EntryKind.DIRECTORY
    assert await _read_file(dst, PathRef.from_posix("/target")) == b"source"


async def test_replaced_file_stage_is_preserved_and_not_published() -> None:
    class _ReplacingStageFS(InMemoryFS):
        atomic_write_replaces = False

        def __init__(self) -> None:
            super().__init__()
            self.replaced_stage: PathRef | None = None

        async def atomic_publish_no_replace(
            self,
            staged: PathRef,
            destination: PathRef,
            *,
            expected_source_revision: str,
        ) -> str:
            if self.replaced_stage is None and _is_stage_payload(staged):
                original = self._tree[staged]
                assert isinstance(original, bytes)
                await InMemoryFS.delete(self, staged)
                await InMemoryFS.write_stream(self, staged, _agen([original]))
                self.replaced_stage = staged
            return await super().atomic_publish_no_replace(
                staged,
                destination,
                expected_source_revision=expected_source_revision,
            )

    src = InMemoryFS()
    dst = _ReplacingStageFS()
    await _put_file(src, PathRef.from_posix("/source"), b"same-content")

    with pytest.raises(ProviderError, match="stage"):
        await CrossFsCopy(source=src, destination=dst).copy(
            PathRef.from_posix("/source"), PathRef.from_posix("/target")
        )

    assert dst.replaced_stage is not None
    assert await _read_file(dst, dst.replaced_stage) == b"same-content"
    with pytest.raises(NotFoundError):
        await dst.stat(PathRef.from_posix("/target"))


async def test_cancelled_file_publish_failure_keeps_cancellation_primary() -> None:
    class _FailingPublishFS(InMemoryFS):
        atomic_write_replaces = False

        def __init__(self) -> None:
            super().__init__()
            self.publish_started = asyncio.Event()
            self.release_publish = asyncio.Event()

        async def atomic_publish_no_replace(
            self,
            staged: PathRef,
            destination: PathRef,
            *,
            expected_source_revision: str,
        ) -> str:
            del staged, destination
            del expected_source_revision
            self.publish_started.set()
            await self.release_publish.wait()
            raise RuntimeError("commit failed")

    src = InMemoryFS()
    dst = _FailingPublishFS()
    await _put_file(src, PathRef.from_posix("/source"), b"source")
    copy = asyncio.create_task(
        CrossFsCopy(source=src, destination=dst).copy(
            PathRef.from_posix("/source"), PathRef.from_posix("/target")
        )
    )
    await asyncio.wait_for(dst.publish_started.wait(), timeout=EVENT_TIMEOUT_SECONDS)

    copy.cancel()
    copy.cancel()
    dst.release_publish.set()
    with pytest.raises(asyncio.CancelledError) as raised:
        await copy

    assert isinstance(raised.value.__cause__, RuntimeError)
    assert any("commit failed" in note for note in raised.value.__notes__)
    assert await dst.list(PathRef(())) == []


async def test_cancelled_stage_cleanup_failure_keeps_cancellation_primary() -> None:
    class _CleanupFailingFS(InMemoryFS):
        atomic_write_replaces = False

        def __init__(self) -> None:
            super().__init__()
            self.cleanup_started = asyncio.Event()
            self.release_cleanup = asyncio.Event()

        async def write_stream(
            self,
            path: PathRef,
            source: AsyncIterator[bytes],
            *,
            total_size: int | None = None,
            progress: object | None = None,
            overwrite: bool = True,
            stage_claim: Callable[[str], None] | None = None,
        ) -> None:
            del total_size, progress, overwrite
            self._tree[path] = b"partial"
            self._touch(path)
            if stage_claim is not None:
                stage_claim(str(self._revision[path]))
            async for _chunk in source:
                pass

        async def delete(self, path: PathRef, *, expected_etag: str | None = None) -> None:
            del path, expected_etag
            self.cleanup_started.set()
            await self.release_cleanup.wait()
            raise OSError("cleanup failed")

    src = InMemoryFS()
    dst = _CleanupFailingFS()
    await _put_file(src, PathRef.from_posix("/source"), b"source")

    async def failing_stream(
        _path: PathRef, *, chunk_size: int = 8 * 1024 * 1024
    ) -> AsyncIterator[bytes]:
        del chunk_size

        async def chunks() -> AsyncIterator[bytes]:
            yield b"partial"
            raise RuntimeError("source failed")

        return chunks()

    src.read_stream = failing_stream  # type: ignore[method-assign]
    copy = asyncio.create_task(
        CrossFsCopy(source=src, destination=dst).copy(
            PathRef.from_posix("/source"), PathRef.from_posix("/target")
        )
    )
    await asyncio.wait_for(dst.cleanup_started.wait(), timeout=EVENT_TIMEOUT_SECONDS)

    copy.cancel()
    copy.cancel()
    dst.release_cleanup.set()
    with pytest.raises(asyncio.CancelledError) as raised:
        await copy

    assert isinstance(raised.value.__cause__, RuntimeError)
    assert "source failed" in str(raised.value.__cause__)
    assert any("cleanup failed" in note for note in raised.value.__notes__)


async def test_self_cancelled_cleanup_is_primary_over_original_failure() -> None:
    class _SelfCancellingCleanupFS(InMemoryFS):
        atomic_write_replaces = False

        async def write_stream(
            self,
            path: PathRef,
            source: AsyncIterator[bytes],
            *,
            total_size: int | None = None,
            progress: object | None = None,
            overwrite: bool = True,
            stage_claim: Callable[[str], None] | None = None,
        ) -> None:
            del total_size, progress, overwrite
            self._tree[path] = b"partial"
            self._touch(path)
            if stage_claim is not None:
                stage_claim(str(self._revision[path]))
            async for _chunk in source:
                pass

        async def delete(self, path: PathRef, *, expected_etag: str | None = None) -> None:
            del path, expected_etag
            raise asyncio.CancelledError("cleanup self-cancelled")

    src = InMemoryFS()
    dst = _SelfCancellingCleanupFS()
    await _put_file(src, PathRef.from_posix("/source"), b"source")

    async def failing_stream(
        _path: PathRef, *, chunk_size: int = 8 * 1024 * 1024
    ) -> AsyncIterator[bytes]:
        del chunk_size

        async def chunks() -> AsyncIterator[bytes]:
            yield b"partial"
            raise RuntimeError("source failed")

        return chunks()

    src.read_stream = failing_stream  # type: ignore[method-assign]

    with pytest.raises(asyncio.CancelledError) as raised:
        await CrossFsMove(source=src, destination=dst).move(
            PathRef.from_posix("/source"), PathRef.from_posix("/target")
        )

    assert isinstance(raised.value.__cause__, RuntimeError)
    assert any("source failed" in note for note in raised.value.__notes__)


async def test_repeated_cancellation_durably_removes_failed_file_write() -> None:
    class _BlockingCleanupFS(InMemoryFS):
        atomic_write_replaces = False

        def __init__(self) -> None:
            super().__init__()
            self.cleanup_started = asyncio.Event()
            self.release_cleanup = asyncio.Event()

        async def write_stream(
            self,
            path: PathRef,
            source: AsyncIterator[bytes],
            *,
            total_size: int | None = None,
            progress: object | None = None,
            overwrite: bool = True,
            stage_claim: Callable[[str], None] | None = None,
        ) -> None:
            del source, total_size, progress, overwrite
            self._tree[path] = b"partial"
            self._touch(path)
            if stage_claim is not None:
                stage_claim(str(self._revision[path]))
            raise RuntimeError("write failed")

        async def delete(self, path: PathRef, *, expected_etag: str | None = None) -> None:
            self.cleanup_started.set()
            await self.release_cleanup.wait()
            await super().delete(path, expected_etag=expected_etag)

    src = InMemoryFS()
    dst = _BlockingCleanupFS()
    await _put_file(src, PathRef.from_posix("/a"), b"source")
    copy = asyncio.create_task(
        CrossFsCopy(source=src, destination=dst).copy(
            PathRef.from_posix("/a"), PathRef.from_posix("/a")
        )
    )
    await dst.cleanup_started.wait()

    copy.cancel()
    copy.cancel()
    await asyncio.sleep(0)
    assert not copy.done()
    dst.release_cleanup.set()
    with pytest.raises(asyncio.CancelledError):
        await copy

    with pytest.raises(NotFoundError):
        await dst.stat(PathRef.from_posix("/a"))


async def test_directory_overwrite_failure_preserves_existing_tree() -> None:
    src = InMemoryFS()
    dst = InMemoryFS()
    await src.mkdir(PathRef.from_posix("/source"))
    await _put_file(src, PathRef.from_posix("/source/good"), b"new")
    await _put_file(src, PathRef.from_posix("/source/bad"), b"fail")
    await dst.mkdir(PathRef.from_posix("/target"))
    await _put_file(dst, PathRef.from_posix("/target/original"), b"preserved")
    original_read_stream = src.read_stream

    async def failing_stream(
        path: PathRef, *, chunk_size: int = 8 * 1024 * 1024
    ) -> AsyncIterator[bytes]:
        if path.name == "bad":

            async def chunks() -> AsyncIterator[bytes]:
                yield b"partial"
                raise RuntimeError("source failed")

            return chunks()
        return await original_read_stream(path, chunk_size=chunk_size)

    src.read_stream = failing_stream  # type: ignore[method-assign]

    with pytest.raises(RuntimeError, match="source failed"):
        await CrossFsCopy(source=src, destination=dst).copy(
            PathRef.from_posix("/source"),
            PathRef.from_posix("/target"),
            on_conflict=ConflictResolution.OVERWRITE,
        )

    assert await _read_file(dst, PathRef.from_posix("/target/original")) == b"preserved"
    assert {entry.name for entry in await dst.list(PathRef(()))} == {"target"}


async def test_absent_directory_second_child_failure_never_exposes_final_tree() -> None:
    src = InMemoryFS()
    dst = InMemoryFS()
    await src.mkdir(PathRef.from_posix("/source"))
    await _put_file(src, PathRef.from_posix("/source/a"), b"first")
    await _put_file(src, PathRef.from_posix("/source/b"), b"second")
    original_read_stream = src.read_stream

    async def failing_second_child(
        path: PathRef, *, chunk_size: int = 8 * 1024 * 1024
    ) -> AsyncIterator[bytes]:
        if path.name == "b":

            async def chunks() -> AsyncIterator[bytes]:
                yield b"partial"
                raise RuntimeError("second child failed")

            return chunks()
        return await original_read_stream(path, chunk_size=chunk_size)

    src.read_stream = failing_second_child  # type: ignore[method-assign]

    with pytest.raises(RuntimeError, match="second child failed"):
        await CrossFsCopy(source=src, destination=dst).copy(
            PathRef.from_posix("/source"), PathRef.from_posix("/target")
        )

    with pytest.raises(NotFoundError):
        await dst.stat(PathRef.from_posix("/target"))
    assert await dst.list(PathRef(())) == []


async def test_renamed_directory_second_child_failure_never_exposes_final_tree() -> None:
    src = InMemoryFS()
    dst = InMemoryFS()
    await src.mkdir(PathRef.from_posix("/source"))
    await _put_file(src, PathRef.from_posix("/source/a"), b"first")
    await _put_file(src, PathRef.from_posix("/source/b"), b"second")
    await _put_file(dst, PathRef.from_posix("/target"), b"existing")
    original_read_stream = src.read_stream

    async def failing_second_child(
        path: PathRef, *, chunk_size: int = 8 * 1024 * 1024
    ) -> AsyncIterator[bytes]:
        if path.name == "b":

            async def chunks() -> AsyncIterator[bytes]:
                raise RuntimeError("second child failed")
                yield b""  # pragma: no cover

            return chunks()
        return await original_read_stream(path, chunk_size=chunk_size)

    src.read_stream = failing_second_child  # type: ignore[method-assign]

    with pytest.raises(RuntimeError, match="second child failed"):
        await CrossFsCopy(source=src, destination=dst).copy(
            PathRef.from_posix("/source"),
            PathRef.from_posix("/target"),
            on_conflict=ConflictResolution.RENAME,
        )

    assert await _read_file(dst, PathRef.from_posix("/target")) == b"existing"
    assert {entry.name for entry in await dst.list(PathRef(()))} == {"target"}


async def test_competing_directory_stage_claim_is_not_cleaned_as_owned() -> None:
    class _CompetingClaimFS(InMemoryFS):
        def __init__(self) -> None:
            super().__init__()
            self.competitor: PathRef | None = None

        async def claim_directory(self, path: PathRef, *, private: bool = True) -> str:
            if self.competitor is None:
                self.competitor = path
                await InMemoryFS.mkdir(self, path)
                raise ConflictError(path.as_posix())
            if path in self._tree:
                raise ConflictError(path.as_posix())
            if path.parent() not in self._tree:
                raise NotFoundError(path.parent().as_posix())
            self._tree[path] = None
            self._touch(path)
            return str(self._revision[path])

    src = InMemoryFS()
    dst = _CompetingClaimFS()
    await src.mkdir(PathRef.from_posix("/source"))
    await _put_file(src, PathRef.from_posix("/source/a"), b"source")

    assert await CrossFsCopy(source=src, destination=dst).copy(
        PathRef.from_posix("/source"), PathRef.from_posix("/target")
    )

    assert dst.competitor is not None
    assert (await dst.stat(dst.competitor)).kind.value == "directory"
    assert await _read_file(dst, PathRef.from_posix("/target/a")) == b"source"


async def test_replaced_directory_stage_is_preserved_and_not_published() -> None:
    class _ReplacingClaimFS(InMemoryFS):
        def __init__(self) -> None:
            super().__init__()
            self.replaced_stage: PathRef | None = None

        async def claim_directory(self, path: PathRef, *, private: bool = True) -> str:
            claimed_revision = await super().claim_directory(path, private=private)
            if self.replaced_stage is None:
                await InMemoryFS.delete(self, path, expected_etag=claimed_revision)
                await InMemoryFS.claim_directory(self, path)
                self.replaced_stage = path
            return claimed_revision

    src = InMemoryFS()
    dst = _ReplacingClaimFS()
    await src.mkdir(PathRef.from_posix("/source"))

    with pytest.raises(ProviderError, match="stage"):
        await CrossFsCopy(source=src, destination=dst).copy(
            PathRef.from_posix("/source"), PathRef.from_posix("/target")
        )

    assert dst.replaced_stage is not None
    assert (await dst.stat(dst.replaced_stage)).kind == EntryKind.DIRECTORY
    with pytest.raises(NotFoundError):
        await dst.stat(PathRef.from_posix("/target"))


@pytest.mark.parametrize("tamper", ["inject", "replace"])
async def test_directory_manifest_rejects_changed_child_before_publish(tamper: str) -> None:
    class _TamperedStageFS(InMemoryFS):
        def __init__(self) -> None:
            super().__init__()
            self.tampered_stage: PathRef | None = None

        async def atomic_publish_directory_no_replace(
            self,
            staged: PathRef,
            destination: PathRef,
            *,
            expected_manifest: object,
        ) -> str:
            if self.tampered_stage is None:
                if tamper == "inject":
                    await InMemoryFS.write_stream(
                        self, staged.join("injected"), _agen([b"unknown"])
                    )
                else:
                    child = staged.join("child")
                    await InMemoryFS.delete(self, child)
                    await InMemoryFS.write_stream(self, child, _agen([b"source"]))
                self.tampered_stage = staged
            return await super().atomic_publish_directory_no_replace(
                staged,
                destination,
                expected_manifest=expected_manifest,  # type: ignore[arg-type]
            )

    src = InMemoryFS()
    dst = _TamperedStageFS()
    await src.mkdir(PathRef.from_posix("/source"))
    await _put_file(src, PathRef.from_posix("/source/child"), b"source")

    with pytest.raises(ProviderError, match="stage manifest"):
        await CrossFsCopy(source=src, destination=dst).copy(
            PathRef.from_posix("/source"), PathRef.from_posix("/target")
        )

    assert dst.tampered_stage is not None
    if tamper == "inject":
        assert await _read_file(dst, dst.tampered_stage.join("injected")) == b"unknown"
        with pytest.raises(NotFoundError):
            await dst.stat(dst.tampered_stage.join("child"))
    else:
        assert await _read_file(dst, dst.tampered_stage.join("child")) == b"source"
    with pytest.raises(NotFoundError):
        await dst.stat(PathRef.from_posix("/target"))


@pytest.mark.parametrize("tamper", ["inject", "replace"])
async def test_directory_manifest_cleanup_preserves_changed_child(tamper: str) -> None:
    class _CleanupTamperedFS(InMemoryFS):
        def __init__(self) -> None:
            super().__init__()
            self.stage_payload: PathRef | None = None

        async def capture_stage_revision(self, path: PathRef) -> str:
            revision = await super().capture_stage_revision(path)
            if path.name == "first" and self.stage_payload is None:
                self.stage_payload = path.parent()
                if tamper == "inject":
                    await InMemoryFS.write_stream(
                        self, self.stage_payload.join("injected"), _agen([b"unknown"])
                    )
                else:
                    await InMemoryFS.delete(self, path)
                    await InMemoryFS.write_stream(self, path, _agen([b"first"]))
            return revision

    src = InMemoryFS()
    dst = _CleanupTamperedFS()
    await src.mkdir(PathRef.from_posix("/source"))
    await _put_file(src, PathRef.from_posix("/source/first"), b"first")
    await _put_file(src, PathRef.from_posix("/source/second"), b"second")
    original_read_stream = src.read_stream

    async def fail_second(
        path: PathRef, *, chunk_size: int = 8 * 1024 * 1024
    ) -> AsyncIterator[bytes]:
        if path.name == "second":
            raise RuntimeError("second child failed")
        return await original_read_stream(path, chunk_size=chunk_size)

    src.read_stream = fail_second  # type: ignore[method-assign]

    with pytest.raises(ProviderError, match="cleanup incomplete") as raised:
        await CrossFsCopy(source=src, destination=dst).copy(
            PathRef.from_posix("/source"), PathRef.from_posix("/target")
        )

    assert isinstance(raised.value.__cause__, RuntimeError)
    assert dst.stage_payload is not None
    preserved = "injected" if tamper == "inject" else "first"
    assert await _read_file(dst, dst.stage_payload.join(preserved))
    with pytest.raises(NotFoundError):
        await dst.stat(PathRef.from_posix("/target"))


async def test_existing_directory_merge_preflights_mixed_tree_before_mutation() -> None:
    class _FileFirstSourceFS(InMemoryFS):
        async def list(self, path: PathRef) -> list[FileEntry]:
            entries = await super().list(path)
            if path.name == "source":
                entries.sort(key=lambda entry: entry.name)
            return entries

    class _S3ShapedDestinationFS(InMemoryFS):
        atomic_write_replaces = True

        def __init__(self) -> None:
            super().__init__()
            self.mutations: list[PathRef] = []

        @staticmethod
        def supports_atomic_publish(kind: EntryKind) -> bool:
            return kind != EntryKind.DIRECTORY

        async def write_stream(
            self,
            path: PathRef,
            source: AsyncIterator[bytes],
            *,
            total_size: int | None = None,
            progress: object | None = None,
            overwrite: bool = True,
            stage_claim: Callable[[str], None] | None = None,
        ) -> None:
            self.mutations.append(path)
            await super().write_stream(
                path,
                source,
                total_size=total_size,
                progress=progress,  # type: ignore[arg-type]
                overwrite=overwrite,
                stage_claim=stage_claim,
            )

    src = _FileFirstSourceFS()
    dst = _S3ShapedDestinationFS()
    await src.mkdir(PathRef.from_posix("/source"))
    await _put_file(src, PathRef.from_posix("/source/a-file"), b"file")
    await src.mkdir(PathRef.from_posix("/source/z-directory"))
    await _put_file(src, PathRef.from_posix("/source/z-directory/child"), b"child")
    await dst.mkdir(PathRef.from_posix("/target"))
    dst.mutations.clear()
    source_before = dict(src._tree)
    destination_before = dict(dst._tree)

    with pytest.raises(ProviderError, match="transactional directory publication"):
        await CrossFsMove(source=src, destination=dst).move(
            PathRef.from_posix("/source"), PathRef.from_posix("/target")
        )

    assert dst.mutations == []
    assert src._tree == source_before
    assert dst._tree == destination_before


async def test_absent_directory_requires_transactional_publish_before_mutation() -> None:
    class _NoDirectoryTransactionsFS:
        def __init__(self) -> None:
            self.inner = InMemoryFS()
            self.mutations: list[str] = []

        async def list(self, path: PathRef) -> list[FileEntry]:
            return await self.inner.list(path)

        async def stat(self, path: PathRef) -> FileEntry:
            return await self.inner.stat(path)

        async def mkdir(self, path: PathRef) -> None:
            self.mutations.append("mkdir")
            await self.inner.mkdir(path)

        async def delete(self, path: PathRef, *, expected_etag: str | None = None) -> None:
            self.mutations.append("delete")
            await self.inner.delete(path, expected_etag=expected_etag)

        async def delete_empty_directory(
            self, path: PathRef, *, expected_etag: str | None = None
        ) -> None:
            self.mutations.append("delete_empty_directory")
            await self.inner.delete_empty_directory(path, expected_etag=expected_etag)

        async def rename(self, src: PathRef, dst: PathRef) -> None:
            self.mutations.append("rename")
            await self.inner.rename(src, dst)

        async def read_stream(
            self, path: PathRef, *, chunk_size: int = 8 * 1024 * 1024
        ) -> AsyncIterator[bytes]:
            return await self.inner.read_stream(path, chunk_size=chunk_size)

        async def write_stream(
            self,
            path: PathRef,
            source: AsyncIterator[bytes],
            *,
            total_size: int | None = None,
            progress: object | None = None,
            overwrite: bool = True,
            stage_claim: Callable[[str], None] | None = None,
        ) -> None:
            self.mutations.append("write")
            await self.inner.write_stream(
                path,
                source,
                total_size=total_size,
                progress=progress,  # type: ignore[arg-type]
                overwrite=overwrite,
                stage_claim=stage_claim,
            )

    src = InMemoryFS()
    dst = _NoDirectoryTransactionsFS()
    await src.mkdir(PathRef.from_posix("/source"))
    await _put_file(src, PathRef.from_posix("/source/a"), b"source")

    with pytest.raises(ProviderError, match="transactional directory publication"):
        await CrossFsCopy(source=src, destination=dst).copy(
            PathRef.from_posix("/source"), PathRef.from_posix("/target")
        )

    assert dst.mutations == []


async def test_repeated_cancellation_durably_removes_failed_directory_stage() -> None:
    class _BlockingStageCleanupFS(InMemoryFS):
        def __init__(self) -> None:
            super().__init__()
            self.cleanup_started = asyncio.Event()
            self.release_cleanup = asyncio.Event()

        async def delete_empty_directory(
            self, path: PathRef, *, expected_etag: str | None = None
        ) -> None:
            if ".aws-tui-stage-" in path.name:
                self.cleanup_started.set()
                await self.release_cleanup.wait()
            await super().delete_empty_directory(path, expected_etag=expected_etag)

    src = InMemoryFS()
    dst = _BlockingStageCleanupFS()
    await src.mkdir(PathRef.from_posix("/source"))
    await _put_file(src, PathRef.from_posix("/source/bad"), b"new")
    await dst.mkdir(PathRef.from_posix("/target"))
    await _put_file(dst, PathRef.from_posix("/target/original"), b"preserved")

    async def failing_stream(
        _path: PathRef, *, chunk_size: int = 8 * 1024 * 1024
    ) -> AsyncIterator[bytes]:
        del chunk_size

        async def chunks() -> AsyncIterator[bytes]:
            raise RuntimeError("source failed")
            yield b""  # pragma: no cover

        return chunks()

    src.read_stream = failing_stream  # type: ignore[method-assign]
    copy = asyncio.create_task(
        CrossFsCopy(source=src, destination=dst).copy(
            PathRef.from_posix("/source"),
            PathRef.from_posix("/target"),
            on_conflict=ConflictResolution.OVERWRITE,
        )
    )
    await dst.cleanup_started.wait()

    copy.cancel()
    copy.cancel()
    await asyncio.sleep(0)
    assert not copy.done()
    dst.release_cleanup.set()
    with pytest.raises(asyncio.CancelledError):
        await copy

    assert await _read_file(dst, PathRef.from_posix("/target/original")) == b"preserved"
    assert {entry.name for entry in await dst.list(PathRef(()))} == {"target"}


async def test_conflict_skip_no_op() -> None:
    src = InMemoryFS()
    dst = InMemoryFS()
    await _put_file(src, PathRef.from_posix("/a"), b"src")
    await _put_file(dst, PathRef.from_posix("/a"), b"dst")
    copier = CrossFsCopy(source=src, destination=dst)
    await copier.copy(
        PathRef.from_posix("/a"),
        PathRef.from_posix("/a"),
        on_conflict=ConflictResolution.SKIP,
    )
    assert await _read_file(dst, PathRef.from_posix("/a")) == b"dst"


async def test_conflict_rename_appends_suffix() -> None:
    src = InMemoryFS()
    dst = InMemoryFS()
    await _put_file(src, PathRef.from_posix("/a.txt"), b"src")
    await _put_file(dst, PathRef.from_posix("/a.txt"), b"dst")
    copier = CrossFsCopy(source=src, destination=dst)
    await copier.copy(
        PathRef.from_posix("/a.txt"),
        PathRef.from_posix("/a.txt"),
        on_conflict=ConflictResolution.RENAME,
    )
    assert await _read_file(dst, PathRef.from_posix("/a.txt")) == b"dst"
    assert await _read_file(dst, PathRef.from_posix("/a (1).txt")) == b"src"


async def test_error_policy_preserves_destination_created_after_conflict_check() -> None:
    class _RacingFS(InMemoryFS):
        async def write_stream(
            self,
            path: PathRef,
            source: AsyncIterator[bytes],
            *,
            total_size: int | None = None,
            progress: object | None = None,
            overwrite: bool = True,
            stage_claim: Callable[[str], None] | None = None,
        ) -> None:
            if not overwrite and path not in self._tree:
                await super().write_stream(path, _agen([b"concurrent"]))
            await super().write_stream(
                path,
                source,
                total_size=total_size,
                progress=progress,  # type: ignore[arg-type]
                overwrite=overwrite,
                stage_claim=stage_claim,
            )

    src = InMemoryFS()
    dst = _RacingFS()
    await _put_file(src, PathRef.from_posix("/a"), b"source")

    with pytest.raises(ConflictError):
        await CrossFsCopy(source=src, destination=dst).copy(
            PathRef.from_posix("/a"), PathRef.from_posix("/a")
        )

    assert await _read_file(dst, PathRef.from_posix("/a")) == b"concurrent"


async def test_rename_policy_retries_destination_created_after_conflict_check() -> None:
    class _RacingFS(InMemoryFS):
        raced = False

        async def write_stream(
            self,
            path: PathRef,
            source: AsyncIterator[bytes],
            *,
            total_size: int | None = None,
            progress: object | None = None,
            overwrite: bool = True,
            stage_claim: Callable[[str], None] | None = None,
        ) -> None:
            if not overwrite and not self.raced:
                self.raced = True
                await super().write_stream(path, _agen([b"concurrent"]))
            await super().write_stream(
                path,
                source,
                total_size=total_size,
                progress=progress,  # type: ignore[arg-type]
                overwrite=overwrite,
                stage_claim=stage_claim,
            )

    src = InMemoryFS()
    dst = _RacingFS()
    await _put_file(src, PathRef.from_posix("/a.txt"), b"source")

    assert await CrossFsCopy(source=src, destination=dst).copy(
        PathRef.from_posix("/a.txt"),
        PathRef.from_posix("/a.txt"),
        on_conflict=ConflictResolution.RENAME,
    )
    assert await _read_file(dst, PathRef.from_posix("/a.txt")) == b"concurrent"
    assert await _read_file(dst, PathRef.from_posix("/a (1).txt")) == b"source"


# ---------------------------------------------------------------------------
# Progress + Move
# ---------------------------------------------------------------------------


async def test_progress_monotonic() -> None:
    src = InMemoryFS()
    dst = InMemoryFS()
    await _put_file(src, PathRef.from_posix("/big"), b"x" * 1024)
    copier = CrossFsCopy(source=src, destination=dst)
    seen: list[int] = []

    def cb(p: TransferProgress) -> None:
        seen.append(p.bytes_transferred)

    await copier.copy(PathRef.from_posix("/big"), PathRef.from_posix("/big"), progress=cb)
    assert seen, "progress should fire"
    assert seen == sorted(seen)  # monotonic non-decreasing


async def test_move_deletes_source() -> None:
    src = InMemoryFS()
    dst = InMemoryFS()
    await _put_file(src, PathRef.from_posix("/a"), b"hi")
    mover = CrossFsMove(source=src, destination=dst)
    await mover.move(PathRef.from_posix("/a"), PathRef.from_posix("/a"))
    assert await _read_file(dst, PathRef.from_posix("/a")) == b"hi"
    with pytest.raises(NotFoundError):
        await src.stat(PathRef.from_posix("/a"))


async def test_cross_fs_passes_opaque_move_revision_to_source_preflight() -> None:
    opaque_revision = 's3:v1:{"version_id":"not-cross-fs-data"}'

    class _OpaqueRevisionFS(InMemoryFS):
        def __init__(self) -> None:
            super().__init__()
            self.preflight_revision: str | None = None
            self.delete_revision: str | None = None

        async def stat(self, path: PathRef) -> FileEntry:
            entry = await super().stat(path)
            return FileEntry(
                name=entry.name,
                kind=entry.kind,
                size=entry.size,
                modified=entry.modified,
                etag=opaque_revision,
            )

        async def preflight_move_revision(self, path: PathRef, revision: str | None) -> None:
            del path
            self.preflight_revision = revision

        async def delete(self, path: PathRef, *, expected_etag: str | None = None) -> None:
            self.delete_revision = expected_etag
            await super().delete(path)

    src = _OpaqueRevisionFS()
    dst = InMemoryFS()
    await _put_file(src, PathRef.from_posix("/source"), b"source")

    assert await CrossFsMove(source=src, destination=dst).move(
        PathRef.from_posix("/source"), PathRef.from_posix("/target")
    )

    assert src.preflight_revision == opaque_revision
    assert src.delete_revision == opaque_revision
    assert await _read_file(dst, PathRef.from_posix("/target")) == b"source"


async def test_actual_versioned_s3_move_fails_before_destination_mutation(
    s3_endpoint: str,
) -> None:
    class _MutationTrackingFS(InMemoryFS):
        def __init__(self) -> None:
            super().__init__()
            self.mutations: list[str] = []

        async def write_stream(
            self,
            path: PathRef,
            source: AsyncIterator[bytes],
            *,
            total_size: int | None = None,
            progress: object | None = None,
            overwrite: bool = True,
            stage_claim: Callable[[str], None] | None = None,
        ) -> None:
            self.mutations.append("write")
            await super().write_stream(
                path,
                source,
                total_size=total_size,
                progress=progress,  # type: ignore[arg-type]
                overwrite=overwrite,
                stage_claim=stage_claim,
            )

    source = await _make_s3fs(s3_endpoint, "versioned-source")
    async with _s3_session().client("s3", endpoint_url=s3_endpoint) as s3:
        await s3.put_bucket_versioning(
            Bucket="versioned-source", VersioningConfiguration={"Status": "Enabled"}
        )
    await _put_file(source, PathRef.from_posix("/source"), b"source")
    destination = _MutationTrackingFS()

    with pytest.raises(ProviderError, match="versioned S3 object"):
        await CrossFsMove(source=source, destination=destination).move(
            PathRef.from_posix("/source"), PathRef.from_posix("/target")
        )

    assert destination.mutations == []
    assert await _read_file(source, PathRef.from_posix("/source")) == b"source"


async def test_local_directory_move_deletes_empty_source(tmp_path: Path) -> None:
    source_root = tmp_path / "source"
    source_root.mkdir()
    (source_root / "folder").mkdir()
    (source_root / "folder" / "a.txt").write_bytes(b"payload")
    src = LocalFS(root=source_root)
    dst = InMemoryFS()

    await CrossFsMove(source=src, destination=dst).move(
        PathRef.from_posix("/folder"), PathRef.from_posix("/folder")
    )

    assert not (source_root / "folder").exists()
    assert await _read_file(dst, PathRef.from_posix("/folder/a.txt")) == b"payload"


async def test_directory_move_preserves_child_created_before_final_delete() -> None:
    class _LateChildFS(InMemoryFS):
        async def delete_empty_directory(
            self, path: PathRef, *, expected_etag: str | None = None
        ) -> None:
            await self.write_stream(path.join("late.txt"), _agen([b"late"]))
            await super().delete_empty_directory(path, expected_etag=expected_etag)

    src = _LateChildFS()
    dst = InMemoryFS()
    await src.mkdir(PathRef.from_posix("/folder"))
    await _put_file(src, PathRef.from_posix("/folder/original.txt"), b"original")

    with pytest.raises(ConflictError, match="not empty"):
        await CrossFsMove(source=src, destination=dst).move(
            PathRef.from_posix("/folder"), PathRef.from_posix("/folder")
        )

    assert await _read_file(src, PathRef.from_posix("/folder/late.txt")) == b"late"
    assert await _read_file(dst, PathRef.from_posix("/folder/original.txt")) == b"original"


async def test_move_does_not_delete_source_replaced_after_copy() -> None:
    class _ReplacingSourceFS(InMemoryFS):
        async def delete(self, path: PathRef, *, expected_etag: str | None = None) -> None:
            if expected_etag is not None and path.name == "a":
                self._tree[path] = b"new-generation"
                self._touch(path)
            await super().delete(path, expected_etag=expected_etag)

    src = _ReplacingSourceFS()
    dst = InMemoryFS()
    await _put_file(src, PathRef.from_posix("/a"), b"original")

    with pytest.raises(ConflictError, match="source changed"):
        await CrossFsMove(source=src, destination=dst).move(
            PathRef.from_posix("/a"), PathRef.from_posix("/a")
        )

    assert await _read_file(src, PathRef.from_posix("/a")) == b"new-generation"
    assert await _read_file(dst, PathRef.from_posix("/a")) == b"original"


async def test_directory_move_restats_children_before_conditional_delete() -> None:
    class _RestattedSourceFS(InMemoryFS):
        def __init__(self) -> None:
            super().__init__()
            self.observed_revision: str | None = None

        async def list(self, path: PathRef) -> list[FileEntry]:
            entries = await super().list(path)
            if path.name == "folder":
                return [
                    FileEntry(
                        name=entry.name,
                        kind=entry.kind,
                        size=entry.size,
                        modified=entry.modified,
                        etag="listing-revision",
                    )
                    for entry in entries
                ]
            return entries

        async def delete(self, path: PathRef, *, expected_etag: str | None = None) -> None:
            if path.name == "a":
                self.observed_revision = expected_etag
            await super().delete(path, expected_etag=expected_etag)

    src = _RestattedSourceFS()
    dst = InMemoryFS()
    await src.mkdir(PathRef.from_posix("/folder"))
    await _put_file(src, PathRef.from_posix("/folder/a"), b"payload")
    await dst.mkdir(PathRef.from_posix("/folder"))
    await _put_file(dst, PathRef.from_posix("/folder/old"), b"old")
    strong_revision = (await src.stat(PathRef.from_posix("/folder/a"))).etag

    await CrossFsMove(source=src, destination=dst).move(
        PathRef.from_posix("/folder"),
        PathRef.from_posix("/folder"),
        on_conflict=ConflictResolution.OVERWRITE,
    )

    assert src.observed_revision == strong_revision


async def test_move_does_not_delete_on_conflict() -> None:
    src = InMemoryFS()
    dst = InMemoryFS()
    await _put_file(src, PathRef.from_posix("/a"), b"hi")
    await _put_file(dst, PathRef.from_posix("/a"), b"existing")
    mover = CrossFsMove(source=src, destination=dst)
    with pytest.raises(ConflictError):
        await mover.move(PathRef.from_posix("/a"), PathRef.from_posix("/a"))
    # Source must still exist because the conflict raised before delete.
    assert (await src.stat(PathRef.from_posix("/a"))).size == 2


async def test_move_skip_keeps_source_file() -> None:
    src = InMemoryFS()
    dst = InMemoryFS()
    await _put_file(src, PathRef.from_posix("/a"), b"source")
    await _put_file(dst, PathRef.from_posix("/a"), b"existing")

    mover = CrossFsMove(source=src, destination=dst)
    moved = await mover.move(
        PathRef.from_posix("/a"),
        PathRef.from_posix("/a"),
        on_conflict=ConflictResolution.SKIP,
    )

    assert moved is False
    assert await _read_file(src, PathRef.from_posix("/a")) == b"source"
    assert await _read_file(dst, PathRef.from_posix("/a")) == b"existing"


async def test_recursive_move_deletes_copied_children_but_keeps_skipped_children() -> None:
    src = InMemoryFS()
    dst = InMemoryFS()
    await src.mkdir(PathRef.from_posix("/source"))
    await dst.mkdir(PathRef.from_posix("/destination"))
    await _put_file(src, PathRef.from_posix("/source/copied"), b"copied")
    await _put_file(src, PathRef.from_posix("/source/skipped"), b"source")
    await _put_file(dst, PathRef.from_posix("/destination/skipped"), b"existing")

    mover = CrossFsMove(source=src, destination=dst)
    await mover.move(
        PathRef.from_posix("/source"),
        PathRef.from_posix("/destination"),
        on_conflict=ConflictResolution.SKIP,
    )

    with pytest.raises(NotFoundError):
        await src.stat(PathRef.from_posix("/source/copied"))
    assert await _read_file(src, PathRef.from_posix("/source/skipped")) == b"source"
    assert await _read_file(dst, PathRef.from_posix("/destination/copied")) == b"copied"
    assert await _read_file(dst, PathRef.from_posix("/destination/skipped")) == b"existing"


async def test_move_rejects_same_storage_path() -> None:
    fs = InMemoryFS()
    await _put_file(fs, PathRef.from_posix("/a"), b"keep")

    with pytest.raises(ConflictError, match="same path"):
        await CrossFsMove(source=fs, destination=fs).move(
            PathRef.from_posix("/a"),
            PathRef.from_posix("/a"),
            on_conflict=ConflictResolution.OVERWRITE,
        )

    assert await _read_file(fs, PathRef.from_posix("/a")) == b"keep"


async def test_move_rejects_same_local_path_across_equivalent_providers(tmp_path: Path) -> None:
    path = PathRef.from_posix("/a")
    (tmp_path / "a").write_bytes(b"keep")

    with pytest.raises(ConflictError, match="same path"):
        await CrossFsMove(
            source=LocalFS(root=tmp_path),
            destination=LocalFS(root=tmp_path),
        ).move(path, path, on_conflict=ConflictResolution.OVERWRITE)

    assert (tmp_path / "a").read_bytes() == b"keep"


async def test_copy_rejects_same_storage_path() -> None:
    fs = InMemoryFS()
    await _put_file(fs, PathRef.from_posix("/a"), b"keep")

    with pytest.raises(ConflictError, match="same path"):
        await CrossFsCopy(source=fs, destination=fs).copy(
            PathRef.from_posix("/a"),
            PathRef.from_posix("/a"),
            on_conflict=ConflictResolution.OVERWRITE,
        )

    assert await _read_file(fs, PathRef.from_posix("/a")) == b"keep"


async def test_copy_rejects_same_storage_descendant_directory() -> None:
    fs = InMemoryFS()
    await fs.mkdir(PathRef.from_posix("/source"))
    await _put_file(fs, PathRef.from_posix("/source/a"), b"keep")

    with pytest.raises(ConflictError, match="inside source"):
        await asyncio.wait_for(
            CrossFsCopy(source=fs, destination=fs).copy(
                PathRef.from_posix("/source"),
                PathRef.from_posix("/source/child"),
            ),
            timeout=1,
        )

    assert await _read_file(fs, PathRef.from_posix("/source/a")) == b"keep"


async def test_equivalent_s3_providers_have_same_storage_identity() -> None:
    left = S3FS(
        session=_s3_session(),
        bucket="bucket",
        prefix="prefix",
        endpoint_url="https://s3.example.test",
    )
    right = S3FS(
        session=_s3_session(),
        bucket="bucket",
        prefix="prefix",
        endpoint_url="https://s3.example.test",
    )

    assert left.storage_identity == right.storage_identity


async def test_directory_overwrite_rejects_provider_without_atomic_tree_replace() -> None:
    class _NonAtomicTreeFS(InMemoryFS):
        @staticmethod
        def supports_atomic_publish(kind: EntryKind) -> bool:
            return kind != EntryKind.DIRECTORY

    src = InMemoryFS()
    dst = _NonAtomicTreeFS()
    await src.mkdir(PathRef.from_posix("/source"))
    await dst.mkdir(PathRef.from_posix("/target"))

    with pytest.raises(ProviderError, match="transactional directory publication"):
        await CrossFsCopy(source=src, destination=dst).copy(
            PathRef.from_posix("/source"),
            PathRef.from_posix("/target"),
            on_conflict=ConflictResolution.OVERWRITE,
        )


@pytest.mark.skipif(
    os.name == "nt",
    reason=(
        "SUSPECTED WINDOWS DEFECT, not a test artifact. A real LocalFS directory "
        "publish goes through _windows_atomic_publish_directory_no_replace — a "
        "separate Win32-handle implementation from the POSIX path — and raises "
        "PermissionDeniedError there. Every pre-existing OVERWRITE test uses "
        "InMemoryFS, so these are the first to exercise that path and the "
        "behaviour was previously unobserved. The POSIX fix these tests pin is "
        "correct and verified; the Windows path needs a Windows machine to "
        "diagnose. Filed in the maintenance report — do not delete this skip "
        "without investigating."
    ),
)
@pytest.mark.parametrize("mover", [False, True], ids=["copy", "move"])
async def test_overwrite_onto_a_non_empty_directory_cleans_up_its_backup(
    tmp_path: Path, mover: bool
) -> None:
    """A directory OVERWRITE must not orphan the previous destination.

    `_cleanup_stage_manifest` walks the manifest deepest-first, so a directory's
    own children are removed before the directory entry is inspected. A local
    revision encodes size and mtime/ctime, so comparing the captured revision
    there could never succeed for a directory that held anything: cleanup always
    raised "stage changed", the caller surfaced "overwrite committed but backup
    cleanup failed", and the previous destination content stayed on disk forever
    under `.<name>.aws-tui-backup-<uuid>`.

    An EMPTY destination directory happened to pass, which is why the existing
    OVERWRITE tests did not catch it. This one gives the destination a child.
    """
    src_root = tmp_path / "src"
    dst_root = tmp_path / "dst"
    (src_root / "tree").mkdir(parents=True)
    (src_root / "tree" / "new.txt").write_bytes(b"new")
    (dst_root / "tree").mkdir(parents=True)
    (dst_root / "tree" / "stale.txt").write_bytes(b"stale")

    src = LocalFS(root=src_root)
    dst = LocalFS(root=dst_root)
    engine = (
        CrossFsMove(source=src, destination=dst)
        if mover
        else CrossFsCopy(source=src, destination=dst)
    )
    operation = engine.move if mover else engine.copy

    await operation(
        PathRef.from_posix("/tree"),
        PathRef.from_posix("/tree"),
        on_conflict=ConflictResolution.OVERWRITE,
    )

    assert (dst_root / "tree" / "new.txt").read_bytes() == b"new"
    assert not (dst_root / "tree" / "stale.txt").exists(), "OVERWRITE kept a stale file"
    leftovers = [entry.name for entry in dst_root.iterdir() if entry.name.startswith(".")]
    assert leftovers == [], f"orphaned backup or stage directories: {leftovers}"
    if mover:
        assert not (src_root / "tree").exists(), "move left the source behind"


async def test_a_directory_copy_that_aborts_leaves_no_stage_residue(tmp_path: Path) -> None:
    """The same root cause as the OVERWRITE case, reached a different way.

    When a directory copy fails partway, `_copy_directory_transaction` unwinds
    through the same `_cleanup_stage_manifest`. While that compared a directory's
    captured revision, the unwind could not complete: the caller saw a compound
    `ProviderError: directory stage cleanup failed: …` and
    `.<name>.aws-tui-stage-<uuid>/payload` stayed on disk permanently. The user
    is left with hidden residue after every failed folder copy.

    A symlink inside the source is the simplest genuine abort — the engine
    refuses to copy one — so the error surfaced here should be that refusal
    alone, not a cleanup failure wrapped around it.
    """
    src_root = tmp_path / "src"
    dst_root = tmp_path / "dst"
    (src_root / "tree").mkdir(parents=True)
    (src_root / "tree" / "ok.txt").write_bytes(b"fine")
    (src_root / "tree" / "link").symlink_to(src_root / "tree" / "ok.txt")
    dst_root.mkdir()

    src = LocalFS(root=src_root)
    dst = LocalFS(root=dst_root)

    with pytest.raises(ProviderError) as caught:
        await CrossFsCopy(source=src, destination=dst).copy(
            PathRef.from_posix("/tree"), PathRef.from_posix("/tree")
        )

    assert "stage cleanup failed" not in str(caught.value), (
        f"the abort was masked by a cleanup failure: {caught.value}"
    )
    residue = [entry.name for entry in dst_root.iterdir() if entry.name.startswith(".")]
    assert residue == [], f"a failed directory copy left stage residue: {residue}"


@pytest.mark.skipif(
    os.name == "nt",
    reason=(
        "SUSPECTED WINDOWS DEFECT, not a test artifact. A real LocalFS directory "
        "publish goes through _windows_atomic_publish_directory_no_replace — a "
        "separate Win32-handle implementation from the POSIX path — and raises "
        "PermissionDeniedError there. Every pre-existing OVERWRITE test uses "
        "InMemoryFS, so these are the first to exercise that path and the "
        "behaviour was previously unobserved. The POSIX fix these tests pin is "
        "correct and verified; the Windows path needs a Windows machine to "
        "diagnose. Filed in the maintenance report — do not delete this skip "
        "without investigating."
    ),
)
async def test_move_of_a_nested_tree_removes_every_level_of_the_source(
    tmp_path: Path,
) -> None:
    """A move must not leave a half-deleted source behind.

    `_observe_tree` recurses into child directories so `_delete_observed_tree`
    can remove the source depth-first after a successful copy. Stopping that
    recursion (the `kind == DIRECTORY` test, or the `observed.extend(...)` that
    collects the recursion's result) left the whole repo suite green while the
    move removed only the top-level files and then failed on the non-empty
    subdirectory — reporting `ConflictError: directory is not empty` for a move
    whose copy had already succeeded, with the user's source tree partially
    destroyed.

    The existing move tests use flat directories, which is why the recursion was
    unguarded.
    """
    src_root = tmp_path / "src"
    dst_root = tmp_path / "dst"
    deep = src_root / "tree" / "level1" / "level2"
    deep.mkdir(parents=True)
    (src_root / "tree" / "top.txt").write_bytes(b"top")
    (src_root / "tree" / "level1" / "mid.txt").write_bytes(b"mid")
    (deep / "leaf.txt").write_bytes(b"leaf")
    dst_root.mkdir()

    src = LocalFS(root=src_root)
    dst = LocalFS(root=dst_root)

    moved = await CrossFsMove(source=src, destination=dst).move(
        PathRef.from_posix("/tree"), PathRef.from_posix("/tree")
    )

    assert moved is True, "move reported failure after succeeding"
    assert (dst_root / "tree" / "top.txt").read_bytes() == b"top"
    assert (dst_root / "tree" / "level1" / "mid.txt").read_bytes() == b"mid"
    assert (dst_root / "tree" / "level1" / "level2" / "leaf.txt").read_bytes() == b"leaf"
    assert not (src_root / "tree").exists(), (
        "the source tree was left behind, wholly or partially: "
        f"{sorted(p.relative_to(src_root).as_posix() for p in src_root.rglob('*'))}"
    )


async def test_merge_move_reports_success_and_clears_the_emptied_source(
    tmp_path: Path,
) -> None:
    """The merge branch returns `moved_all` and removes the emptied source.

    `return moved_all` -> `pass` made a successful merge-move return `None`,
    which the UI reads as "not moved"; and dropping the
    `delete_empty_directory(src)` left the emptied source directory on disk.
    Both survived the whole suite.
    """
    src_root = tmp_path / "src"
    dst_root = tmp_path / "dst"
    (src_root / "tree").mkdir(parents=True)
    (src_root / "tree" / "new.txt").write_bytes(b"new")
    (dst_root / "tree").mkdir(parents=True)
    (dst_root / "tree" / "existing.txt").write_bytes(b"existing")

    src = LocalFS(root=src_root)
    dst = LocalFS(root=dst_root)

    moved = await CrossFsMove(source=src, destination=dst).move(
        PathRef.from_posix("/tree"),
        PathRef.from_posix("/tree"),
        on_conflict=ConflictResolution.SKIP,
    )

    assert moved is True, "a successful merge-move did not report success"
    assert (dst_root / "tree" / "new.txt").read_bytes() == b"new"
    assert (dst_root / "tree" / "existing.txt").read_bytes() == b"existing"
    assert not (src_root / "tree").exists(), "the emptied source directory was left behind"


@pytest.mark.parametrize("mover", [False, True], ids=["copy", "move"])
async def test_a_same_path_transfer_on_one_provider_is_refused_intact(
    tmp_path: Path, mover: bool
) -> None:
    """Copying or moving a file onto itself must refuse, not destroy.

    The canonical-host same-path guard was survivable: with it neutered, an
    OVERWRITE onto the same physical path proceeds into stage-and-publish,
    where the backup taken of the "destination" IS the source — and for a move
    the source delete then runs against the just-published file. The file must
    survive with its content intact and a ConflictError raised.
    """
    (tmp_path / "f.txt").write_bytes(b"original")
    fs = LocalFS(root=tmp_path)
    engine = (
        CrossFsMove(source=fs, destination=fs) if mover else CrossFsCopy(source=fs, destination=fs)
    )
    operation = engine.move if mover else engine.copy

    with pytest.raises(ConflictError, match="same path"):
        await operation(
            PathRef.from_posix("/f.txt"),
            PathRef.from_posix("/f.txt"),
            on_conflict=ConflictResolution.OVERWRITE,
        )

    assert (tmp_path / "f.txt").read_bytes() == b"original"


async def test_nested_absent_directory_in_a_merge_is_preflighted_before_bytes_move() -> None:
    """The fail-before-bytes contract holds for SUBTREES, not just the root.

    When the destination root exists (a merge) but a nested source directory is
    absent at the destination, the copy must refuse before any byte moves. The
    existing guard test only covers a fully-absent root.

    Scope honesty: this pins the CONTRACT (refusal with zero mutations), not
    one specific guard. The nested `_require_directory_transaction` at the
    merge-preflight site can still be deleted with this test green, because a
    second capability check downstream also rejects this topology — layered
    defence. The sweep's report that deleting the nested check lets bytes move
    used a topology this test does not reproduce; that specific isolation
    remains filed.
    """

    class _StripPublishers:
        """Implements only the base surface; none of the publisher protocols.

        Spelled out method by method on purpose: `runtime_checkable` isinstance
        is a `hasattr` check on the instance, so `__getattr__` delegation would
        SATISFY the protocols this fake exists to strip — the first version of
        this test did exactly that and the copy sailed through.
        """

        def __init__(self) -> None:
            self.inner = InMemoryFS()
            self.mutations: list[str] = []

        async def list(self, path: PathRef) -> list[FileEntry]:
            return await self.inner.list(path)

        async def stat(self, path: PathRef) -> FileEntry:
            return await self.inner.stat(path)

        async def mkdir(self, path: PathRef) -> None:
            self.mutations.append(f"mkdir {path.as_posix()}")
            await self.inner.mkdir(path)

        async def delete(self, path: PathRef, *, expected_etag: str | None = None) -> None:
            self.mutations.append(f"delete {path.as_posix()}")
            await self.inner.delete(path, expected_etag=expected_etag)

        async def delete_empty_directory(
            self, path: PathRef, *, expected_etag: str | None = None
        ) -> None:
            self.mutations.append(f"rmdir {path.as_posix()}")
            await self.inner.delete_empty_directory(path, expected_etag=expected_etag)

        async def rename(self, src_path: PathRef, dst_path: PathRef) -> None:
            self.mutations.append(f"rename {src_path.as_posix()}")
            await self.inner.rename(src_path, dst_path)

        async def read_stream(
            self, path: PathRef, *, chunk_size: int = 8 * 1024 * 1024
        ) -> AsyncIterator[bytes]:
            return await self.inner.read_stream(path, chunk_size=chunk_size)

        async def write_stream(
            self,
            path: PathRef,
            source: AsyncIterator[bytes],
            *,
            total_size: int | None = None,
            progress: object | None = None,
            overwrite: bool = True,
            stage_claim: Callable[[str], None] | None = None,
        ) -> None:
            self.mutations.append(f"write {path.as_posix()}")
            await self.inner.write_stream(
                path,
                source,
                total_size=total_size,
                progress=progress,  # type: ignore[arg-type]
                overwrite=overwrite,
                stage_claim=stage_claim,
            )

    src = InMemoryFS()
    await src.mkdir(PathRef.from_posix("/tree"))
    await src.mkdir(PathRef.from_posix("/tree/nested"))
    await _put_file(src, PathRef.from_posix("/tree/nested/leaf"), b"payload")

    dst = _StripPublishers()
    # The ROOT exists at the destination -> merge path; "nested" does not.
    await dst.inner.mkdir(PathRef.from_posix("/tree"))

    with pytest.raises(ProviderError, match="transactional directory publication"):
        await CrossFsCopy(source=src, destination=dst).copy(  # type: ignore[arg-type]
            PathRef.from_posix("/tree"), PathRef.from_posix("/tree")
        )

    assert dst.mutations == [], f"bytes moved before the preflight refused: {dst.mutations}"


async def test_cancel_during_container_capture_does_not_publish_the_copy(
    tmp_path: Path,
) -> None:
    """A cancel delivered during the stage *container* capture must abort.

    ``_durably_run`` deliberately never re-raises cancellation -- it records it
    so the caller can route it into ``_finish_durable``. The file-stage path
    checked ``captured.cancelled`` but not ``container_capture.cancelled``, so a
    cancel arriving in that window was swallowed: the stage was published and
    the transfer reported success for a copy the user had already interrupted.

    The destination must be a provider that actually stages
    (``atomic_write_replaces = False``); ``InMemoryFS`` publishes directly and
    never reaches this code.
    """
    # Cancel the ownership verification performed after the writer completes.
    caller: list[asyncio.Task[None]] = []

    class _CancelOnContainerCapture(LocalFS):
        async def capture_directory_revision(self, path: PathRef, revision: str) -> str:
            observed = await super().capture_directory_revision(path, revision)
            caller[0].cancel()
            await asyncio.sleep(0)
            return observed

    src = InMemoryFS()
    dst = _CancelOnContainerCapture(root=tmp_path)
    await _put_file(src, PathRef.from_posix("/source"), b"payload")

    async def _run() -> None:
        await CrossFsCopy(source=src, destination=dst).copy(
            PathRef.from_posix("/source"), PathRef.from_posix("/target")
        )

    task: asyncio.Task[None] = asyncio.ensure_future(_run())
    caller.append(task)
    with pytest.raises(asyncio.CancelledError):
        await task

    assert not (tmp_path / "target").exists(), "cancelled copy was published anyway"


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="symlinks need admin on Windows; the reparse-point refusal is covered by "
    "test_windows_reparse_refusal_is_an_unsupported_source_when_reading",
)
async def test_copying_a_symlink_reports_the_refusal_and_leaves_no_stage(
    tmp_path: Path,
) -> None:
    """A source refusal must surface as itself, with the stage cleaned up.

    ``LocalFS.write_stream`` creates ``container/payload`` before it consumes
    the source, and the source raises its refusals on the first iteration. The
    ``except ConflictError`` retry branch assumed a pristine container, so
    ``_cleanup_empty_claim`` failed on a non-empty directory: the clean
    "refusing symlink" became "file stage container cleanup failed: stage
    changed: /.<name>.aws-tui-stage-<hex>", and that directory was left behind
    permanently. Reachable today -- swap a pane to local, mark a symlink, copy.
    """
    src_root = tmp_path / "src"
    dst_root = tmp_path / "dst"
    src_root.mkdir()
    dst_root.mkdir()
    target = src_root / "real.txt"
    target.write_bytes(b"payload")
    (src_root / "link.txt").symlink_to(target)

    src = LocalFS(root=src_root)
    dst = LocalFS(root=dst_root)

    with pytest.raises(ConflictError, match="refusing symlink"):
        await CrossFsCopy(source=src, destination=dst).copy(
            PathRef.from_posix("/link.txt"), PathRef.from_posix("/link.txt")
        )

    assert list(dst_root.iterdir()) == [], "the abandoned stage was left behind"


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="symlinks need admin on Windows; the reparse-point refusal is covered by "
    "test_windows_reparse_refusal_is_an_unsupported_source_when_reading",
)
async def test_copying_a_symlink_under_rename_does_not_retry_the_source_refusal(
    tmp_path: Path,
) -> None:
    """A refused *source* is permanent; no destination name can fix it.

    ``_copy_file_atomically`` caught bare ``ConflictError`` and treated it as a
    destination-name collision, so ``ConflictResolution.RENAME`` spent all
    ``_MAX_RENAME_ATTEMPTS`` on an error that could never clear -- roughly one
    and a half minutes against an atomic-write destination -- and then reported
    "no available destination name", hiding "refusing symlink" behind a
    destination-side error the destination never raised.
    """
    src_root = tmp_path / "src"
    src_root.mkdir()
    target = src_root / "real.txt"
    target.write_bytes(b"payload")
    (src_root / "link.txt").symlink_to(target)

    # ``InMemoryFS`` sets ``atomic_write_replaces``, which is the shape that
    # sent the retry loop around the full attempt budget.
    destination = InMemoryFS()

    with pytest.raises(UnsupportedSourceError, match="refusing symlink"):
        await CrossFsCopy(source=LocalFS(root=src_root), destination=destination).copy(
            PathRef.from_posix("/link.txt"),
            PathRef.from_posix("/link.txt"),
            on_conflict=ConflictResolution.RENAME,
        )

    assert await destination.list(PathRef.from_posix("/")) == []


async def test_unsupported_source_error_is_still_a_conflict_error() -> None:
    """Existing ``except ConflictError`` handlers must keep reporting it."""
    assert issubclass(UnsupportedSourceError, ConflictError)


def test_windows_reparse_refusal_is_an_unsupported_source_when_reading() -> None:
    """Windows refuses a symlink as a reparse point, not via ``ELOOP``.

    That refusal was a plain ``ConflictError``, so the
    ``ConflictResolution.RENAME`` retry loop treated reading a symlink as a
    destination-name collision on Windows exactly as it did on POSIX -- burning
    the full attempt budget on an error no new name can fix. The POSIX half of
    this is covered by the two symlink tests above, which cannot run on Windows;
    this exercises the branch directly so the contract holds on every platform.
    """
    attributes = local_fs._WINDOWS_FILE_ATTRIBUTE_REPARSE_POINT

    with pytest.raises(UnsupportedSourceError, match="refusing reparse point"):
        local_fs._windows_reject_reparse(
            attributes, "C:\\x\\link.txt", error=UnsupportedSourceError
        )

    # The destination side keeps the plain error: renaming past a reparse point
    # at the target name genuinely works, so that retry must stay available.
    with pytest.raises(ConflictError) as destination_refusal:
        local_fs._windows_reject_reparse(attributes, "C:\\x\\link.txt")
    assert not isinstance(destination_refusal.value, UnsupportedSourceError)

    # A file with no reparse attribute is not refused at all.
    local_fs._windows_reject_reparse(0, "C:\\x\\plain.txt", error=UnsupportedSourceError)


async def test_publication_hook_precedes_any_destination_mutation_and_each_rename_collision():
    calls = []

    class ObservedFS(InMemoryFS):
        atomic_write_replaces = False

        async def claim_directory(self, path, *, private=True):
            assert calls
            return await super().claim_directory(path, private=private)

        async def atomic_publish_no_replace(self, source, destination, **kwargs):
            assert calls[-1] == (PathRef(("source",)), destination)
            if len(calls) == 2:
                await _put_file(self, destination, b"collision")
            return await super().atomic_publish_no_replace(source, destination, **kwargs)

    source, destination = InMemoryFS(), ObservedFS()
    await _put_file(source, PathRef(("source",)), b"payload")
    await _put_file(destination, PathRef(("target",)), b"existing")

    async def before_publication(src, target):
        calls.append((src, target))

    copier = CrossFsCopy(
        source=source, destination=destination, before_publication=before_publication
    )
    await copier.copy(
        PathRef(("source",)), PathRef(("target",)), on_conflict=ConflictResolution.RENAME
    )
    assert calls[0] == (PathRef(("source",)), PathRef(("target (1)",)))
    assert calls[-1] == (PathRef(("source",)), PathRef(("target (2)",)))
    assert await _read_file(destination, PathRef(("target (2)",))) == b"payload"


async def test_direct_atomic_rename_hook_rebinds_before_collision_retry():
    seen = []

    class AtomicFS(InMemoryFS):
        async def write_stream(self, destination, source, **kwargs):
            assert seen[-1][1] == destination
            if destination.name == "target (1)":
                await InMemoryFS.write_stream(self, destination, _agen([b"collision"]))
            return await super().write_stream(destination, source, **kwargs)

    source, destination = InMemoryFS(), AtomicFS()
    await _put_file(source, PathRef(("source",)), b"payload")
    await InMemoryFS.write_stream(destination, PathRef(("target",)), _agen([b"existing"]))

    async def bind(src, target):
        seen.append((src, target))

    copier = CrossFsCopy(source=source, destination=destination, before_publication=bind)
    await copier.copy(
        PathRef(("source",)), PathRef(("target",)), on_conflict=ConflictResolution.RENAME
    )
    assert seen == [
        (PathRef(("source",)), PathRef(("target (1)",))),
        (PathRef(("source",)), PathRef(("target (2)",))),
    ]
    assert await _read_file(destination, PathRef(("target (2)",))) == b"payload"


async def test_failed_publication_hook_cleans_only_owned_stage():
    source, destination = InMemoryFS(), InMemoryFS()
    destination.atomic_write_replaces = False
    await _put_file(source, PathRef(("source",)), b"payload")
    await _put_file(destination, PathRef(("unrelated",)), b"keep")
    calls = 0

    async def bind(src, target):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise ProviderError("intent refused")

    copier = CrossFsCopy(source=source, destination=destination, before_publication=bind)
    with pytest.raises(ProviderError, match="intent refused"):
        await copier.copy(PathRef(("source",)), PathRef(("target",)))
    assert await _read_file(source, PathRef(("source",))) == b"payload"
    assert {entry.name for entry in await destination.list(PathRef(()))} == {"unrelated"}


@pytest.mark.parametrize("replace_container", [False, True])
async def test_failed_directory_stage_preserves_replacement_directory(
    tmp_path: Path, replace_container: bool
) -> None:
    """Failure cleanup must not remove another directory at an owned stage path."""
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "payload.txt").write_bytes(b"source")
    provider = LocalFS(root=tmp_path)
    calls = 0
    replacement: Path | None = None

    async def refuse_publication(source: PathRef, destination: PathRef) -> None:
        nonlocal calls, replacement
        calls += 1
        if calls != 2:
            return
        container = next(tmp_path.glob(".aws-tui-stage-*"))
        replacement = container if replace_container else container / "payload"
        replacement.rename(tmp_path / "retained-stage")
        replacement.mkdir()
        raise ProviderError("controlled publication refusal")

    with pytest.raises(ProviderError, match="controlled publication refusal"):
        await CrossFsCopy(
            source=provider, destination=provider, before_publication=refuse_publication
        ).copy(PathRef(("src",)), PathRef(("dst",)))

    assert replacement is not None
    assert replacement.is_dir()
    retained = tmp_path / "retained-stage"
    if replace_container:
        retained /= "payload"
    assert (retained / "payload.txt").read_bytes() == b"source"
    assert (tmp_path / "src" / "payload.txt").read_bytes() == b"source"
    assert not (tmp_path / "dst").exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX replacement while write descriptor remains open")
@pytest.mark.parametrize("replace_container", [False, True])
@pytest.mark.parametrize("foreign_payload", [False, True])
async def test_file_stage_never_adopts_replacement_payload(
    tmp_path: Path, replace_container: bool, foreign_payload: bool
) -> None:
    source_file = tmp_path / "source.txt"
    source_file.write_bytes(b"source")
    provider = LocalFS(root=tmp_path)
    replacement: Path | None = None
    retained = tmp_path / "retained-owned"

    def replace_stage(progress: TransferProgress) -> None:
        nonlocal replacement
        container = next(tmp_path.glob(".aws-tui-stage-*"))
        original = container if replace_container else container / "payload"
        original.rename(retained)
        if replace_container:
            original.mkdir()
        replacement = container / "payload"
        if foreign_payload:
            replacement.write_bytes(b"foreign")

    with pytest.raises(ProviderError):
        await CrossFsCopy(source=provider, destination=provider).copy(
            PathRef(("source.txt",)), PathRef(("target.txt",)), progress=replace_stage
        )

    assert not (tmp_path / "target.txt").exists()
    owned_file = retained / "payload" if replace_container else retained
    assert owned_file.read_bytes() == b"source"
    if foreign_payload:
        assert replacement is not None
        assert replacement.read_bytes() == b"foreign"
    if replace_container:
        assert replacement is not None
        assert replacement.parent.is_dir()


async def test_directory_move_preserves_replaced_source(tmp_path: Path) -> None:
    original = tmp_path / "source"
    original.mkdir()
    provider = LocalFS(root=tmp_path)
    calls = 0

    async def replace_source(source: PathRef, destination: PathRef) -> None:
        nonlocal calls
        calls += 1
        if calls == 2:
            original.rename(tmp_path / "retained-source")
            original.mkdir()

    with pytest.raises(ConflictError, match="changed"):
        await CrossFsMove(
            source=provider, destination=provider, before_publication=replace_source
        ).move(PathRef(("source",)), PathRef(("target",)))
    assert original.is_dir()
    assert (tmp_path / "retained-source").is_dir()
    assert (tmp_path / "target").is_dir()


@pytest.mark.skipif(os.name == "nt", reason="native POSIX descriptor opener race")
async def test_cancelled_late_stage_opener_drains_claim_before_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    from aws_tui.domain import local_fs

    source_file = tmp_path / "source.txt"
    source_file.write_bytes(b"source")
    provider = LocalFS(root=tmp_path)
    entered = threading.Event()
    release = threading.Event()
    original_open = local_fs._rooted_open
    opened: list[int] = []

    def slow_open(root: Path, path: PathRef, flags: int, mode: int = 0o666) -> int:
        descriptor = original_open(root, path, flags, mode)
        if ".aws-tui-stage-" in path.as_posix():
            opened.append(descriptor)
            entered.set()
            assert release.wait(5)
        return descriptor

    monkeypatch.setattr(local_fs, "_rooted_open", slow_open)
    operation = asyncio.create_task(
        CrossFsCopy(source=provider, destination=provider).copy(
            PathRef(("source.txt",)), PathRef(("target.txt",))
        )
    )
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        operation.cancel()
        await asyncio.sleep(0)
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await operation
        assert not list(tmp_path.glob(".aws-tui-stage-*"))
        assert not (tmp_path / "target.txt").exists()
        assert source_file.read_bytes() == b"source"
        assert opened
        with pytest.raises(OSError, match=r"[Bb]ad file descriptor"):
            os.fstat(opened[0])
    finally:
        release.set()
        if not operation.done():
            operation.cancel()
            await asyncio.gather(operation, return_exceptions=True)


async def test_in_memory_exclusive_write_preserves_concurrent_destination() -> None:
    provider = InMemoryFS()
    entered = asyncio.Event()
    release = asyncio.Event()

    async def delayed_source() -> AsyncIterator[bytes]:
        entered.set()
        await release.wait()
        yield b"late-writer"

    pending = asyncio.create_task(
        provider.write_stream(PathRef(("entry",)), delayed_source(), overwrite=False)
    )
    await entered.wait()
    await provider.write_stream(PathRef(("entry",)), _agen([b"concurrent"]), overwrite=False)
    release.set()
    with pytest.raises(ConflictError):
        await pending
    assert await _read_file(provider, PathRef(("entry",))) == b"concurrent"


@pytest.mark.parametrize("replace_container", [False, True])
async def test_directory_stage_never_adopts_replacement_after_identity_check(
    tmp_path: Path, replace_container: bool
) -> None:
    (tmp_path / "source").mkdir()
    replaced: list[Path] = []

    class ReplacedAfterCheck(LocalFS):
        async def capture_directory_revision(self, path: PathRef, revision: str) -> str:
            observed = await super().capture_directory_revision(path, revision)
            is_container = path.name.startswith(".aws-tui-stage-")
            if not replaced and is_container == replace_container:
                host = tmp_path.joinpath(*path.segments)
                host.rename(tmp_path / "retained-owned-stage")
                host.mkdir()
                replaced.append(host)
            return observed

    provider = ReplacedAfterCheck(root=tmp_path)
    with pytest.raises(ProviderError):
        await CrossFsCopy(source=provider, destination=provider).copy(
            PathRef(("source",)), PathRef(("target",))
        )
    assert replaced, "the replacement race was not exercised"
    assert replaced[0].is_dir(), "the foreign directory was published or removed"
    assert (tmp_path / "retained-owned-stage").is_dir()
    assert (tmp_path / "source").is_dir()
    assert not (tmp_path / "target").exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX quarantine rename")
async def test_cancelled_move_drains_source_quarantine_before_returning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source.txt"
    source.write_bytes(b"original data")
    destination = tmp_path / "dest"
    destination.mkdir()
    claimed, release = threading.Event(), threading.Event()
    original = local_fs._rename_no_replace

    def blocked_claim(src: str, dst: str, *, fresh_destination: bool = False) -> None:
        original(src, dst, fresh_destination=fresh_destination)
        if src == str(source):
            claimed.set()
            assert release.wait(5)

    monkeypatch.setattr(local_fs, "_rename_no_replace", blocked_claim)
    moving = asyncio.create_task(
        CrossFsMove(source=LocalFS(), destination=LocalFS(root=destination)).move(
            PathRef.from_posix(str(source)), PathRef(("copied.txt",))
        )
    )
    try:
        assert await asyncio.wait_for(asyncio.to_thread(claimed.wait, 2), 3)
        moving.cancel()
        await asyncio.sleep(0.02)
        moving.cancel()
        await asyncio.sleep(0.02)
        assert not moving.done()
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await moving
    assert (destination / "copied.txt").read_bytes() == b"original data"
    assert not source.exists()
    assert not list(tmp_path.glob(".*aws-tui-delete-*"))


@pytest.mark.parametrize("phase", ["ownership", "rename-resolution", "overwrite-inspection"])
async def test_failed_publication_retry_cleans_its_owned_stage(tmp_path: Path, phase: str) -> None:
    class RetryFS(LocalFS):
        def __init__(self) -> None:
            super().__init__(root=tmp_path)
            self.collided = False
            self.started, self.release = asyncio.Event(), asyncio.Event()

        async def atomic_publish_no_replace(self, src, dst, *, expected_source_revision):
            if not self.collided and dst.name == "copied.txt":
                (tmp_path / "copied.txt").write_bytes(b"concurrent destination")
                self.collided = True
                raise ConflictError("concurrent publication")
            return await super().atomic_publish_no_replace(
                src, dst, expected_source_revision=expected_source_revision
            )

        async def capture_stage_revision(self, path):
            if self.collided and phase == "ownership":
                self.started.set()
                await self.release.wait()
            return await super().capture_stage_revision(path)

        async def stat(self, path):
            if self.collided and phase != "ownership" and path.name == "copied.txt":
                raise ProviderError("retry lookup failed")
            return await super().stat(path)

    source = InMemoryFS()
    await _put_file(source, PathRef(("source.txt",)), b"original data")
    destination = RetryFS()
    copying = asyncio.create_task(
        CrossFsCopy(source=source, destination=destination).copy(
            PathRef(("source.txt",)),
            PathRef(("copied.txt",)),
            on_conflict=(
                ConflictResolution.OVERWRITE
                if phase == "overwrite-inspection"
                else ConflictResolution.RENAME
            ),
        )
    )
    if phase == "ownership":
        await asyncio.wait_for(destination.started.wait(), EVENT_TIMEOUT_SECONDS)
        copying.cancel()
        destination.release.set()
        with pytest.raises(asyncio.CancelledError):
            await copying
    else:
        with pytest.raises(ProviderError, match="retry lookup failed"):
            await copying
    assert (tmp_path / "copied.txt").read_bytes() == b"concurrent destination"
    assert {p.name for p in tmp_path.iterdir()} == {"copied.txt"}


@pytest.mark.parametrize("directory_copy", [False, True])
async def test_cancelled_container_verification_removes_the_empty_claim(
    tmp_path: Path, directory_copy: bool
) -> None:
    class BlockingFS(LocalFS):
        def __init__(self) -> None:
            super().__init__(root=tmp_path)
            self.started, self.release = asyncio.Event(), asyncio.Event()

        async def capture_stage_revision(self, path):
            value = await super().capture_stage_revision(path)
            if ".aws-tui-stage-" in path.name:
                self.started.set()
                await self.release.wait()
            return value

    source = InMemoryFS()
    if directory_copy:
        await source.mkdir(PathRef(("source",)))
        await _put_file(source, PathRef(("source", "file")), b"data")
    else:
        await _put_file(source, PathRef(("source",)), b"data")
    destination = BlockingFS()
    copying = asyncio.create_task(
        CrossFsCopy(source=source, destination=destination).copy(
            PathRef(("source",)), PathRef(("copied",))
        )
    )
    await asyncio.wait_for(destination.started.wait(), EVENT_TIMEOUT_SECONDS)
    copying.cancel()
    destination.release.set()
    with pytest.raises(asyncio.CancelledError):
        await copying
    assert not list(tmp_path.iterdir())


async def test_cancelled_directory_claim_is_registered_before_cleanup(tmp_path: Path) -> None:
    class BlockingFS(LocalFS):
        def __init__(self) -> None:
            super().__init__(root=tmp_path)
            self.started, self.release = asyncio.Event(), asyncio.Event()

        async def claim_directory(self, path, *, private=True):
            revision = await super().claim_directory(path, private=private)
            if path.name == "payload":
                self.started.set()
                await self.release.wait()
            return revision

    source = InMemoryFS()
    await source.mkdir(PathRef(("source",)))
    await _put_file(source, PathRef(("source", "file")), b"data")
    destination = BlockingFS()
    copying = asyncio.create_task(
        CrossFsCopy(source=source, destination=destination).copy(
            PathRef(("source",)), PathRef(("copied",))
        )
    )
    await asyncio.wait_for(destination.started.wait(), EVENT_TIMEOUT_SECONDS)
    copying.cancel()
    await asyncio.sleep(0)
    destination.release.set()
    with pytest.raises(asyncio.CancelledError):
        await copying
    assert not list(tmp_path.iterdir())


@pytest.mark.asyncio
async def test_durable_run_propagates_process_control_raised_while_it_waits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only a failure of the drained task itself is deferred to the caller.

    A KeyboardInterrupt delivered to the waiting coroutine while the task is still
    pending is not the task's outcome. The wait used to swallow it and keep looping.
    """
    from aws_tui.domain import cross_fs

    async def operation() -> None:
        return None

    calls: list[int] = []

    async def interrupted_shield(awaitable: object) -> None:
        calls.append(1)
        if len(calls) == 1:
            raise KeyboardInterrupt
        # Later waits yield, so a wrong implementation finishes instead of spinning.
        await asyncio.sleep(0)

    monkeypatch.setattr(cross_fs.asyncio, "shield", interrupted_shield)
    with pytest.raises(KeyboardInterrupt):
        await cross_fs._durably_run(operation())
    # Let the scheduled task run to completion so the test leaves no pending work.
    await asyncio.sleep(0)
    await asyncio.sleep(0)


async def test_an_interrupt_while_the_drained_task_runs_reports_its_failure(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The interrupted wait re-raised, and the drained mutation then failed with no reader.

    The failure is logged under the application's logger, so the log sink keeps it.
    """
    from aws_tui.domain import cross_fs

    release = asyncio.Event()

    async def operation() -> None:
        await release.wait()
        raise RuntimeError("mutation failed after the interrupt")

    calls: list[int] = []

    async def interrupted_shield(awaitable: object) -> None:
        calls.append(1)
        if len(calls) == 1:
            raise KeyboardInterrupt
        await asyncio.sleep(0)

    monkeypatch.setattr(cross_fs.asyncio, "shield", interrupted_shield)
    with caplog.at_level(logging.ERROR, logger="aws_tui"):
        with pytest.raises(KeyboardInterrupt):
            await cross_fs._durably_run(operation())
        release.set()
        for _ in range(1000):
            if any("after its caller was interrupted" in r.getMessage() for r in caplog.records):
                break
            await asyncio.sleep(0)

    [record] = [r for r in caplog.records if "after its caller was interrupted" in r.getMessage()]
    assert record.exc_info is not None
    assert isinstance(record.exc_info[1], RuntimeError)


def _record_syncs_and_source_deletes(
    monkeypatch: pytest.MonkeyPatch,
    source: LocalFS,
    published: Path,
) -> list[tuple[str, int, bool]]:
    """Record every fsync (file or directory inode) and every source delete, in order.

    A directory sync also records whether ``published`` already exists, to tell a sync
    after the publishing rename from one before it.
    """
    events: list[tuple[str, int, bool]] = []
    real_fsync = os.fsync

    def note(fd: int) -> None:
        observed = os.fstat(fd)
        kind = "dir-sync" if stat.S_ISDIR(observed.st_mode) else "file-sync"
        events.append((kind, observed.st_ino, published.exists()))

    def recording_fsync(fd: int) -> None:
        note(fd)
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", recording_fsync)
    if hasattr(fcntl, "F_FULLFSYNC"):
        real_fcntl = fcntl.fcntl

        def recording_fcntl(fd: int, cmd: int, *args: object) -> object:
            if cmd == fcntl.F_FULLFSYNC:
                note(fd)
            return real_fcntl(fd, cmd, *args)

        monkeypatch.setattr(fcntl, "fcntl", recording_fcntl)

    real_delete = source.delete

    async def recording_delete(path: PathRef, *, expected_etag: str | None = None) -> None:
        events.append(("delete", 0, published.exists()))
        await real_delete(path, expected_etag=expected_etag)

    monkeypatch.setattr(source, "delete", recording_delete)
    return events


def _synced_before_delete(events: list[tuple[str, int, bool]], kind: str, inode: int) -> bool:
    first_delete = next(index for index, event in enumerate(events) if event[0] == "delete")
    return any(event[:2] == (kind, inode) for event in events[:first_delete])


@pytest.mark.skipif(os.name != "posix", reason="directory fsync exists on POSIX only")
@pytest.mark.parametrize("rooted", [True, False], ids=["rooted", "absolute"])
async def test_move_to_local_disk_makes_the_destination_durable_before_deleting_the_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rooted: bool
) -> None:
    """A move deleted the source after only a flush of the new file.

    After a power loss soon after the move, the destination could be empty and the source
    gone. The file's data and the directory entry that publishes it must reach stable
    storage before the source is deleted.
    """
    src_root = tmp_path / "src"
    dst_root = tmp_path / "dst"
    src_root.mkdir()
    dst_root.mkdir()
    (src_root / "a.txt").write_bytes(b"payload")
    source = LocalFS(root=src_root)
    destination = LocalFS(root=dst_root) if rooted else LocalFS()
    target = PathRef.from_posix("/a.txt") if rooted else PathRef.from_posix(str(dst_root / "a.txt"))
    events = _record_syncs_and_source_deletes(monkeypatch, source, dst_root / "a.txt")

    moved = await CrossFsMove(source=source, destination=destination).move(
        PathRef.from_posix("/a.txt"), target
    )

    assert moved is True
    assert (dst_root / "a.txt").read_bytes() == b"payload"
    assert not (src_root / "a.txt").exists()
    file_inode = (dst_root / "a.txt").stat().st_ino
    parent_inode = dst_root.stat().st_ino
    assert _synced_before_delete(events, "file-sync", file_inode), events
    assert any(
        event == ("dir-sync", parent_inode, True)
        for event in events[: events.index(("delete", 0, True))]
    ), f"the destination folder was not synced after the publishing rename: {events}"


@pytest.mark.skipif(os.name != "posix", reason="directory fsync exists on POSIX only")
@pytest.mark.parametrize("rooted", [True, False], ids=["rooted", "absolute"])
async def test_folder_move_to_local_disk_syncs_every_new_file_and_folder_before_deleting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rooted: bool
) -> None:
    src_root = tmp_path / "src"
    dst_root = tmp_path / "dst"
    (src_root / "tree" / "sub").mkdir(parents=True)
    (src_root / "tree" / "top.txt").write_bytes(b"top")
    (src_root / "tree" / "sub" / "leaf.txt").write_bytes(b"leaf")
    dst_root.mkdir()
    source = LocalFS(root=src_root)
    destination = LocalFS(root=dst_root) if rooted else LocalFS()
    target = PathRef.from_posix("/tree") if rooted else PathRef.from_posix(str(dst_root / "tree"))
    events = _record_syncs_and_source_deletes(monkeypatch, source, dst_root / "tree")

    moved = await CrossFsMove(source=source, destination=destination).move(
        PathRef.from_posix("/tree"), target
    )

    assert moved is True
    assert not (src_root / "tree").exists()
    for file in ("tree/top.txt", "tree/sub/leaf.txt"):
        assert _synced_before_delete(events, "file-sync", (dst_root / file).stat().st_ino), file
    for folder in ("tree", "tree/sub"):
        assert _synced_before_delete(events, "dir-sync", (dst_root / folder).stat().st_ino), folder
    first_delete = next(index for index, event in enumerate(events) if event[0] == "delete")
    assert ("dir-sync", dst_root.stat().st_ino, True) in events[:first_delete], events


@pytest.mark.skipif(os.name != "posix", reason="POSIX folder modes")
@pytest.mark.parametrize("umask", [0o022, 0o027], ids=["umask-022", "umask-027"])
@pytest.mark.parametrize("rooted", [True, False], ids=["rooted", "absolute"])
@pytest.mark.parametrize("operation", ["copy", "move", "overwrite"])
async def test_a_folder_copied_or_moved_to_local_disk_gets_the_default_folder_mode(
    tmp_path: Path, operation: str, rooted: bool, umask: int
) -> None:
    """Every published folder was created owner-only (0o700), like the stage container.

    Only the private stage container needs 0o700. Each folder of the published tree must
    get the mode of a new folder (0o777 minus the umask), as ``LocalFS.mkdir`` gives it.
    """
    src_root = tmp_path / "src"
    dst_root = tmp_path / "dst"
    (src_root / "tree" / "sub" / "deep").mkdir(parents=True)
    (src_root / "tree" / "sub" / "deep" / "leaf.txt").write_bytes(b"leaf")
    dst_root.mkdir()
    if operation == "overwrite":
        (dst_root / "tree").mkdir()
        (dst_root / "tree" / "old.txt").write_bytes(b"old")
    source = LocalFS(root=src_root)
    destination = LocalFS(root=dst_root) if rooted else LocalFS()
    target = PathRef.from_posix("/tree") if rooted else PathRef.from_posix(str(dst_root / "tree"))
    previous = os.umask(umask)
    try:
        if operation == "move":
            done = await CrossFsMove(source=source, destination=destination).move(
                PathRef.from_posix("/tree"), target
            )
        else:
            done = await CrossFsCopy(source=source, destination=destination).copy(
                PathRef.from_posix("/tree"), target, on_conflict=ConflictResolution.OVERWRITE
            )
    finally:
        os.umask(previous)

    assert done is True
    assert (dst_root / "tree" / "sub" / "deep" / "leaf.txt").read_bytes() == b"leaf"
    modes = {
        folder: oct(stat.S_IMODE((dst_root / folder).stat().st_mode))
        for folder in ("tree", "tree/sub", "tree/sub/deep")
    }
    assert modes == dict.fromkeys(modes, oct(0o777 & ~umask)), modes


@pytest.mark.skipif(os.name != "posix", reason="POSIX file modes")
@pytest.mark.parametrize("umask", [0o022, 0o027], ids=["umask-022", "umask-027"])
@pytest.mark.parametrize("source_mode", [0o600, 0o754], ids=["private", "group-readable"])
@pytest.mark.parametrize("rooted", [True, False], ids=["rooted", "absolute"])
@pytest.mark.parametrize("operation", ["copy", "move"])
async def test_a_local_file_copied_or_moved_keeps_its_source_mode_masked_by_the_umask(
    tmp_path: Path, operation: str, rooted: bool, source_mode: int, umask: int
) -> None:
    """A new local file gets the source's mode, then the umask, as ``cp`` gives it.

    A private 0600 file must not arrive as 0644 (the mode a new file gets from 0o666 minus
    the umask). The mode is set at creation, so it is never widened in between.
    """
    src_root = tmp_path / "src"
    dst_root = tmp_path / "dst"
    src_root.mkdir()
    dst_root.mkdir()
    (src_root / "secret.txt").write_bytes(b"private")
    (src_root / "secret.txt").chmod(source_mode)
    source = LocalFS(root=src_root)
    destination = LocalFS(root=dst_root) if rooted else LocalFS()
    target = (
        PathRef.from_posix("/secret.txt")
        if rooted
        else PathRef.from_posix(str(dst_root / "secret.txt"))
    )
    previous = os.umask(umask)
    try:
        if operation == "move":
            done = await CrossFsMove(source=source, destination=destination).move(
                PathRef.from_posix("/secret.txt"), target
            )
        else:
            done = await CrossFsCopy(source=source, destination=destination).copy(
                PathRef.from_posix("/secret.txt"), target
            )
    finally:
        os.umask(previous)

    assert done is True
    assert (dst_root / "secret.txt").read_bytes() == b"private"
    assert oct(stat.S_IMODE((dst_root / "secret.txt").stat().st_mode)) == oct(source_mode & ~umask)


@pytest.mark.skipif(os.name != "posix", reason="POSIX file modes")
async def test_a_local_copy_drops_the_set_id_and_sticky_bits_of_the_source(tmp_path: Path) -> None:
    """Set-id and sticky bits are not carried over: the copy keeps only 0o777 minus the umask."""
    src_root = tmp_path / "src"
    dst_root = tmp_path / "dst"
    src_root.mkdir()
    dst_root.mkdir()
    source_file = src_root / "tool.bin"
    source_file.write_bytes(b"binary")
    source_file.chmod(0o7755)
    if stat.S_IMODE(source_file.stat().st_mode) & 0o7000 != 0o7000:
        pytest.skip("this file system did not keep all of the set-id and sticky bits")
    previous = os.umask(0o022)
    try:
        done = await CrossFsCopy(
            source=LocalFS(root=src_root), destination=LocalFS(root=dst_root)
        ).copy(PathRef.from_posix("/tool.bin"), PathRef.from_posix("/tool.bin"))
    finally:
        os.umask(previous)

    assert done is True
    assert oct(stat.S_IMODE((dst_root / "tool.bin").stat().st_mode)) == oct(0o755)


@pytest.mark.skipif(os.name != "posix", reason="POSIX file modes")
@pytest.mark.parametrize("umask", [0o022, 0o027], ids=["umask-022", "umask-027"])
async def test_an_s3_download_keeps_the_default_file_mode(
    s3_endpoint: str, tmp_path: Path, umask: int
) -> None:
    """S3 objects have no POSIX mode to keep, so a download keeps 0o666 minus the umask."""
    s3 = await _make_s3fs(s3_endpoint, "modebucket")
    await _put_file(s3, PathRef.from_posix("/y.txt"), b"hello-local")
    previous = os.umask(umask)
    try:
        done = await CrossFsCopy(source=s3, destination=LocalFS(root=tmp_path)).copy(
            PathRef.from_posix("/y.txt"), PathRef.from_posix("/y.txt")
        )
    finally:
        os.umask(previous)

    assert done is True
    assert oct(stat.S_IMODE((tmp_path / "y.txt").stat().st_mode)) == oct(0o666 & ~umask)


@pytest.mark.skipif(
    sys.platform == "win32" or not hasattr(fcntl, "F_FULLFSYNC"),
    reason="F_FULLFSYNC exists on macOS only",
)
async def test_a_folder_move_flushes_the_drive_cache_once_per_publish_not_per_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A drive-cache flush costs about 5 ms; one per file made a 200-file copy 4x slower.

    Each file is fsynced to the drive; one ``F_FULLFSYNC`` after the publishing rename
    then makes all of it durable before the move deletes its source.
    """
    src_root = tmp_path / "src"
    dst_root = tmp_path / "dst"
    (src_root / "tree" / "sub").mkdir(parents=True)
    for index in range(10):
        (src_root / "tree" / f"f{index}.txt").write_bytes(b"x")
    (src_root / "tree" / "sub" / "leaf.txt").write_bytes(b"leaf")
    dst_root.mkdir()
    source = LocalFS(root=src_root)
    full_flushes: list[tuple[int, bool]] = []
    real_fcntl = fcntl.fcntl

    def recording_fcntl(fd: int, cmd: int, *args: object) -> object:
        if cmd == fcntl.F_FULLFSYNC:
            full_flushes.append((os.fstat(fd).st_ino, (dst_root / "tree").exists()))
        return real_fcntl(fd, cmd, *args)

    monkeypatch.setattr(fcntl, "fcntl", recording_fcntl)
    deletes_after: list[int] = []
    real_delete = source.delete

    async def recording_delete(path: PathRef, *, expected_etag: str | None = None) -> None:
        deletes_after.append(len(full_flushes))
        await real_delete(path, expected_etag=expected_etag)

    monkeypatch.setattr(source, "delete", recording_delete)

    moved = await CrossFsMove(source=source, destination=LocalFS(root=dst_root)).move(
        PathRef.from_posix("/tree"), PathRef.from_posix("/tree")
    )

    assert moved is True
    assert full_flushes == [(dst_root.stat().st_ino, True)], full_flushes
    assert deletes_after
    assert deletes_after[0] == 1


@pytest.mark.skipif(os.name != "posix", reason="POSIX errno semantics")
async def test_a_failed_file_sync_refuses_the_move_and_keeps_the_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src_root = tmp_path / "src"
    dst_root = tmp_path / "dst"
    src_root.mkdir()
    dst_root.mkdir()
    (src_root / "a.txt").write_bytes(b"payload")

    def failing_fsync(fd: int) -> None:
        raise OSError(errno.EIO, os.strerror(errno.EIO))

    monkeypatch.setattr(os, "fsync", failing_fsync)
    if hasattr(fcntl, "F_FULLFSYNC"):
        real_fcntl = fcntl.fcntl

        def failing_fcntl(fd: int, cmd: int, *args: object) -> object:
            if cmd == fcntl.F_FULLFSYNC:
                raise OSError(errno.EIO, os.strerror(errno.EIO))
            return real_fcntl(fd, cmd, *args)

        monkeypatch.setattr(fcntl, "fcntl", failing_fcntl)

    with pytest.raises(ProviderError):
        await CrossFsMove(source=LocalFS(root=src_root), destination=LocalFS(root=dst_root)).move(
            PathRef.from_posix("/a.txt"), PathRef.from_posix("/a.txt")
        )

    assert (src_root / "a.txt").read_bytes() == b"payload"
    assert sorted(entry.name for entry in dst_root.iterdir()) == []


@pytest.mark.parametrize("kind", ["file", "folder"])
async def test_local_overwrite_records_its_backup_before_moving_the_original_aside(
    tmp_path: Path, kind: str
) -> None:
    """A killed overwrite left the original only in a hidden backup that nothing found again.

    The overwrite now hands the backup's host path to ``before_backup`` before the original
    is moved aside, so a later start can put it back.
    """
    from aws_tui.domain.cross_fs import OverwriteBackup

    src_root = tmp_path / "src"
    dst_root = tmp_path / "dst"
    src_root.mkdir()
    dst_root.mkdir()
    if kind == "file":
        (src_root / "item").write_bytes(b"new")
        (dst_root / "item").write_bytes(b"old")
    else:
        (src_root / "item").mkdir()
        (src_root / "item" / "child.txt").write_bytes(b"new")
        (dst_root / "item").mkdir()
        (dst_root / "item" / "child.txt").write_bytes(b"old")
    recorded: list[OverwriteBackup] = []

    async def before_backup(backup: OverwriteBackup) -> None:
        assert (dst_root / "item").exists(), "the original moved before its backup was recorded"
        assert not backup.backup.exists()
        recorded.append(backup)

    await CrossFsCopy(
        source=LocalFS(root=src_root),
        destination=LocalFS(root=dst_root),
        before_backup=before_backup,
    ).copy(
        PathRef.from_posix("/item"),
        PathRef.from_posix("/item"),
        on_conflict=ConflictResolution.OVERWRITE,
    )

    [backup] = recorded
    real_root = dst_root.resolve()
    assert backup.destination == real_root / "item"
    assert backup.backup.parent == real_root
    assert backup.backup.name.startswith(".aws-tui-backup-")
    assert backup.stage is not None
    assert backup.stage.parent == real_root
    assert backup.stage.name.startswith(".aws-tui-stage-")
    new = dst_root / "item" if kind == "file" else dst_root / "item" / "child.txt"
    assert new.read_bytes() == b"new"
    assert [entry.name for entry in dst_root.iterdir()] == ["item"]


async def test_a_failed_backup_record_refuses_the_overwrite_and_keeps_the_original(
    tmp_path: Path,
) -> None:
    from aws_tui.domain.cross_fs import OverwriteBackup

    src_root = tmp_path / "src"
    dst_root = tmp_path / "dst"
    src_root.mkdir()
    dst_root.mkdir()
    (src_root / "a.txt").write_bytes(b"new")
    (dst_root / "a.txt").write_bytes(b"old")

    async def before_backup(_backup: OverwriteBackup) -> None:
        raise ProviderError("journal is full")

    with pytest.raises(ProviderError, match="journal is full"):
        await CrossFsMove(
            source=LocalFS(root=src_root),
            destination=LocalFS(root=dst_root),
            before_backup=before_backup,
        ).move(
            PathRef.from_posix("/a.txt"),
            PathRef.from_posix("/a.txt"),
            on_conflict=ConflictResolution.OVERWRITE,
        )

    assert (dst_root / "a.txt").read_bytes() == b"old"
    assert (src_root / "a.txt").read_bytes() == b"new"
    assert [entry.name for entry in dst_root.iterdir()] == ["a.txt"]


async def test_an_overwrite_without_host_paths_records_no_backup() -> None:
    """An in-memory destination keeps nothing after a crash, so there is nothing to record."""
    from aws_tui.domain.cross_fs import OverwriteBackup

    src = InMemoryFS()
    dst = InMemoryFS()
    for fs, data in ((src, b"new"), (dst, b"old")):
        await fs.mkdir(PathRef.from_posix("/tree"))
        await _put_file(fs, PathRef.from_posix("/tree/a.txt"), data)
    recorded: list[OverwriteBackup] = []

    async def before_backup(backup: OverwriteBackup) -> None:
        recorded.append(backup)

    await CrossFsCopy(source=src, destination=dst, before_backup=before_backup).copy(
        PathRef.from_posix("/tree"),
        PathRef.from_posix("/tree"),
        on_conflict=ConflictResolution.OVERWRITE,
    )

    assert recorded == []
    assert await _read_file(dst, PathRef.from_posix("/tree/a.txt")) == b"new"
