"""LocalFS — :class:`~.filesystem.FileSystemProvider` over the host filesystem.

Uses ``anyio.Path`` (async wrapper on top of pathlib) for control-plane
operations and ``aiofiles`` for streaming I/O. Blocking work like
``shutil.rmtree`` is offloaded to the threadpool via ``anyio.to_thread``.

Errors from the OS layer are mapped to the :class:`ProviderError`
taxonomy so callers can handle them uniformly across providers.
"""

from __future__ import annotations

import asyncio
import ctypes
import errno
import ntpath
import os
import shutil
import stat
import threading
from collections.abc import AsyncIterator, Callable, Iterator, Sequence
from contextlib import asynccontextmanager, contextmanager, suppress
from ctypes import wintypes
from datetime import UTC, datetime
from functools import partial
from pathlib import Path, PureWindowsPath
from string import ascii_uppercase
from typing import Any, Literal, cast

import anyio
from aiofiles.threadpool import wrap
from aiofiles.threadpool.binary import AsyncBufferedIOBase
from anyio import Path as AnyioPath

from aws_tui.domain._operation_names import operation_name
from aws_tui.domain.filesystem import (
    ConflictError,
    EntryKind,
    FileEntry,
    NotFoundError,
    PathRef,
    PermissionDeniedError,
    PreviewSourceChangedError,
    ProgressCallback,
    ProviderError,
    ReadSnapshot,
    StageManifestEntry,
    TransferProgress,
    UnsupportedSourceError,
)
from aws_tui.domain.preview_limits import PreviewBudget, PreviewRequestKind
from aws_tui.domain.recursive_upload import UploadSourceChangedError
from aws_tui.fsync import fsync_directory_descriptor

# Default streaming chunk size. 8 MiB matches S3 multipart minimum-friendly
# blocks and keeps memory bounded on slow disks.
_DEFAULT_CHUNK_SIZE: int = 8 * 1024 * 1024
_WINDOWS = os.name == "nt"
_O_DIRECTORY = cast(int, os.__dict__.get("O_DIRECTORY", 0))
_STAGE_IDENTITY_PREFIX = "local-stage:v1:"
# PaneVM consumes one complete listing. Bound the provider-side materialization
# until the shared filesystem protocol exposes continuation tokens.
_MAX_LISTING_ENTRIES: int = 10_000
_List = list  # LocalFS.list otherwise shadows the builtin in later method annotations.


class LocalFS:
    """A FileSystemProvider over the host filesystem.

    If ``root`` is provided, all :class:`PathRef` arguments are
    interpreted relative to that root and cannot escape it (no ``..``
    traversal). If ``root`` is ``None``, PathRefs are treated as
    absolute (their ``as_posix()`` form is fed to the OS directly).
    """

    atomic_write_replaces = False

    def __init__(self, *, root: Path | None = None) -> None:
        self._root: Path | None = root.resolve() if root is not None else None
        self._stage_publish_lock = asyncio.Lock()

    @property
    def storage_identity(self) -> tuple[str, str]:
        if self._root is None and _WINDOWS:
            return ("local", "windows-drives")
        return ("local", str(self._root or Path("/").resolve()))

    def canonical_path(self, path: PathRef) -> Path:
        """Return the physical host path used for cross-provider safety checks."""
        if self._root is not None:
            candidate = self._root.joinpath(*path.segments)
        elif _WINDOWS:
            candidate = Path(_windows_path_ref(path))
        else:
            candidate = Path(path.as_posix())
        return candidate.resolve(strict=False)

    def navigation_path(self, path: PathRef) -> str:
        """Capture native navigation intent without filesystem resolution."""
        if self._root is not None:
            return str(self._root.joinpath(*path.segments))
        if _WINDOWS and not path.is_root:
            return str(_windows_path_ref(path))
        return path.as_posix()

    def path_from_navigation(self, value: str) -> PathRef:
        """Map native intent under this configured anchor; listing validates it."""
        if not isinstance(value, str) or "\x00" in value:
            raise ProviderError("saved local location is unavailable")
        if _WINDOWS and self._root is None and value == "/":
            return PathRef()  # The existing local drive-picker root.
        native = PureWindowsPath(value) if _WINDOWS else Path(value)
        if not native.is_absolute() or any(part in {".", ".."} for part in native.parts):
            raise ProviderError("saved local location is unavailable")
        if self._root is not None:
            try:
                relative = native.relative_to(self._root)
            except ValueError:
                raise ProviderError("saved local location is outside the configured root") from None
            return PathRef(relative.parts)
        if _WINDOWS:
            windows = PureWindowsPath(value)
            if windows.drive.startswith("\\\\"):
                raise ProviderError("saved share location requires its configured local root")
            return PathRef((windows.drive, *windows.relative_to(windows.anchor).parts))
        return PathRef(native.parts[1:])

    # ------------------------------------------------------------------
    # Path resolution
    # ------------------------------------------------------------------

    def _resolve(self, path: PathRef) -> AnyioPath:
        """Map a PathRef to a concrete anyio.Path on the host.

        When ``root`` was provided the docstring contract promises
        "no ``..`` traversal" — but ``Path.joinpath`` does NOT
        normalize ``..`` and the OS interprets it literally, so a
        ``PathRef(segments=("..", "..", "etc", "passwd"))`` would
        escape the sandbox. Resolve the joined path and verify it
        stays under ``_root``; raise ``ProviderError`` otherwise so
        the violation surfaces typed (rather than silently reading
        outside the sandbox or raising a generic OSError later).
        """
        if self._root is not None:
            joined = self._root.joinpath(*path.segments) if path.segments else self._root
            resolved = joined.resolve()
            if resolved != self._root and not resolved.is_relative_to(self._root):
                raise ProviderError(f"path {path.as_posix()!r} escapes sandbox root {self._root}")
            host = resolved
        else:
            host = Path(_windows_path_ref(path)) if _WINDOWS else Path(path.as_posix())
        return AnyioPath(host)

    def _resolve_leaf(self, path: PathRef) -> AnyioPath:
        """Resolve a mutation path without following its final symlink."""
        if any(segment in {".", ".."} for segment in path.segments):
            raise ProviderError(f"path {path.as_posix()!r} contains an unsafe dot segment")
        if self._root is None:
            host = Path(_windows_path_ref(path)) if _WINDOWS else Path(path.as_posix())
            return AnyioPath(host)
        if path.is_root:
            return AnyioPath(self._root)
        joined = self._root.joinpath(*path.segments)
        if _WINDOWS:
            _validate_windows_relative(path)
            return AnyioPath(joined)
        parent = joined.parent.resolve()
        if parent != self._root and not parent.is_relative_to(self._root):
            raise ProviderError(f"path {path.as_posix()!r} escapes sandbox root {self._root}")
        return AnyioPath(parent / joined.name)

    # ------------------------------------------------------------------
    # Read paths
    # ------------------------------------------------------------------

    async def list(self, path: PathRef) -> list[FileEntry]:
        if self._root is None and _WINDOWS and path.is_root:
            return await anyio.to_thread.run_sync(_windows_drive_entries)
        if _WINDOWS:
            try:
                windows_rows = await anyio.to_thread.run_sync(
                    _windows_list,
                    self._root,
                    path,
                )
            except FileNotFoundError as exc:
                raise NotFoundError(path.as_posix()) from exc
            except PermissionError as exc:
                raise PermissionDeniedError(path.as_posix()) from exc
            except NotADirectoryError as exc:
                raise ConflictError(f"not a directory: {path.as_posix()}") from exc
            except OSError as exc:
                raise _map_os_error(exc, path.as_posix()) from exc
            windows_entries = [
                _entry_from_stat(name, value, etag=etag) for name, value, etag in windows_rows
            ]
            windows_entries.sort(key=lambda e: (e.kind != EntryKind.DIRECTORY, e.name))
            return windows_entries
        if self._root is not None:
            try:
                rooted_rows = await anyio.to_thread.run_sync(_rooted_list, self._root, path)
            except FileNotFoundError as exc:
                raise NotFoundError(path.as_posix()) from exc
            except PermissionError as exc:
                raise PermissionDeniedError(path.as_posix()) from exc
            except NotADirectoryError as exc:
                raise ConflictError(f"not a directory: {path.as_posix()}") from exc
            except OSError as exc:
                raise _map_os_error(exc, path.as_posix()) from exc
            rooted_entries = [_entry_from_stat(name, value) for name, value in rooted_rows]
            rooted_entries.sort(key=lambda e: (e.kind != EntryKind.DIRECTORY, e.name))
            return rooted_entries
        host = self._resolve(path)
        try:
            children: list[AnyioPath] = []
            async for child in host.iterdir():
                if len(children) >= _MAX_LISTING_ENTRIES:
                    raise ProviderError(
                        f"local directory listing exceeded the listing safety limit "
                        f"of {_MAX_LISTING_ENTRIES} entries"
                    )
                children.append(child)
        except FileNotFoundError as exc:
            raise NotFoundError(host.as_posix()) from exc
        except PermissionError as exc:
            raise PermissionDeniedError(host.as_posix()) from exc
        except NotADirectoryError as exc:
            raise ConflictError(f"not a directory: {host.as_posix()}") from exc
        except OSError as exc:
            raise _map_os_error(exc, host.as_posix()) from exc

        entries: list[FileEntry] = []
        for child in children:
            try:
                entries.append(await _stat_entry(child))
            except FileNotFoundError:
                # Race: entry removed between iterdir and stat. Skip it.
                continue
            except PermissionError as exc:
                raise PermissionDeniedError(host.as_posix()) from exc
        entries.sort(key=lambda e: (e.kind != EntryKind.DIRECTORY, e.name))
        return entries

    async def list_upload_directory(self, path: PathRef) -> _List[FileEntry]:
        """Enumerate via no-follow component traversal, including unrooted paths."""
        try:
            if _WINDOWS:
                windows_rows = await anyio.to_thread.run_sync(_windows_list, self._root, path)
                return [
                    _entry_from_stat(name, value, etag=etag) for name, value, etag in windows_rows
                ]
            rows = await anyio.to_thread.run_sync(_rooted_list, self._root or Path("/"), path)
            entries = [_entry_from_stat(name, value) for name, value in rows]
            entries.sort(key=lambda entry: (entry.kind != EntryKind.DIRECTORY, entry.name))
            return entries
        except OSError as exc:
            raise _map_os_error(exc, path.as_posix()) from exc

    async def inspect_upload_entry(self, path: PathRef) -> FileEntry:
        """Inspect without following links; reject devices, sockets and FIFOs.

        Ordinary pane listings retain their historical FileEntry projection.
        Upload planning needs to distinguish those special entries before any
        payload opens or destination mutations.
        """
        self._resolve_leaf(path)

        def inspect() -> FileEntry:
            etag = None
            if _WINDOWS:
                value, etag = _windows_lstat(self._root, path)
            else:
                value = _rooted_lstat(self._root or Path("/"), path)
            mode = value.st_mode
            if not (stat.S_ISREG(mode) or stat.S_ISDIR(mode) or stat.S_ISLNK(mode)) and not (
                getattr(value, "st_file_attributes", 0) & _WINDOWS_FILE_ATTRIBUTE_REPARSE_POINT
            ):
                raise UnsupportedSourceError(f"not a regular file or directory: {path.as_posix()}")
            return _entry_from_stat(path.name, value, etag=etag)

        try:
            return await anyio.to_thread.run_sync(inspect)
        except OSError as exc:
            raise _map_os_error(exc, path.as_posix()) from exc

    async def stat(self, path: PathRef) -> FileEntry:
        if self._root is None and _WINDOWS and path.is_root:
            return FileEntry(name="", kind=EntryKind.DIRECTORY, size=None, modified=None)
        host = self._resolve_leaf(path)
        try:
            if _WINDOWS:
                value, etag = await anyio.to_thread.run_sync(
                    _windows_lstat,
                    self._root,
                    path,
                )
                return _entry_from_stat(
                    path.name if not path.is_root else "",
                    value,
                    etag=etag,
                )
            if self._root is not None:
                value = await anyio.to_thread.run_sync(_rooted_lstat, self._root, path)
                return _entry_from_stat(path.name if not path.is_root else "", value)
            return await _stat_entry(host)
        except FileNotFoundError as exc:
            raise NotFoundError(host.as_posix()) from exc
        except PermissionError as exc:
            raise PermissionDeniedError(host.as_posix()) from exc
        except OSError as exc:
            raise _map_os_error(exc, host.as_posix()) from exc

    # ------------------------------------------------------------------
    # Mutating paths
    # ------------------------------------------------------------------

    async def mkdir(self, path: PathRef) -> None:
        if self._root is None and _WINDOWS and path.is_root:
            return
        if _WINDOWS:
            try:
                await anyio.to_thread.run_sync(_windows_mkdir, self._root, path)
                return
            except FileExistsError as exc:
                raise ConflictError(path.as_posix()) from exc
            except PermissionError as exc:
                raise PermissionDeniedError(path.as_posix()) from exc
            except OSError as exc:
                raise _map_os_error(exc, path.as_posix()) from exc
        if self._root is not None:
            try:
                await anyio.to_thread.run_sync(_rooted_mkdir, self._root, path)
                return
            except FileExistsError as exc:
                raise ConflictError(path.as_posix()) from exc
            except PermissionError as exc:
                raise PermissionDeniedError(path.as_posix()) from exc
            except OSError as exc:
                raise _map_os_error(exc, path.as_posix()) from exc
        host = self._resolve(path)
        try:
            await host.mkdir(parents=True, exist_ok=True)
        except FileExistsError as exc:
            # exist_ok=True suppresses dir-already-exists, but a file at
            # the same name still raises.
            raise ConflictError(host.as_posix()) from exc
        except PermissionError as exc:
            raise PermissionDeniedError(host.as_posix()) from exc
        except OSError as exc:
            raise _map_os_error(exc, host.as_posix()) from exc

    async def claim_directory(self, path: PathRef, *, private: bool = True) -> str:
        if path.is_root:
            raise ConflictError(path.as_posix())
        if _WINDOWS:
            # Windows has no POSIX mode: each claim inherits the parent folder's permissions.
            try:
                return await anyio.to_thread.run_sync(
                    _windows_claim_directory,
                    self._root,
                    path,
                )
            except FileExistsError as exc:
                raise ConflictError(path.as_posix()) from exc
            except FileNotFoundError as exc:
                raise NotFoundError(path.parent().as_posix()) from exc
            except PermissionError as exc:
                raise PermissionDeniedError(path.as_posix()) from exc
            except OSError as exc:
                raise _map_os_error(exc, path.as_posix()) from exc
        if self._root is not None:
            try:
                return await anyio.to_thread.run_sync(
                    _rooted_claim_directory,
                    self._root,
                    path,
                    private,
                )
            except FileExistsError as exc:
                raise ConflictError(path.as_posix()) from exc
            except FileNotFoundError as exc:
                raise NotFoundError(path.parent().as_posix()) from exc
            except PermissionError as exc:
                raise PermissionDeniedError(path.as_posix()) from exc
            except OSError as exc:
                raise _map_os_error(exc, path.as_posix()) from exc
        host = self._resolve_leaf(path)
        try:
            return await anyio.to_thread.run_sync(
                _unrooted_claim_directory,
                host.as_posix(),
                private,
            )
        except FileExistsError as exc:
            raise ConflictError(host.as_posix()) from exc
        except FileNotFoundError as exc:
            raise NotFoundError(host.parent.as_posix()) from exc
        except PermissionError as exc:
            raise PermissionDeniedError(host.as_posix()) from exc
        except OSError as exc:
            raise _map_os_error(exc, host.as_posix()) from exc

    async def delete(self, path: PathRef, *, expected_etag: str | None = None) -> None:
        """Drain an admitted filesystem mutation before reporting cancellation."""
        deleting = asyncio.create_task(self._delete(path, expected_etag=expected_etag))
        cancellation: asyncio.CancelledError | None = None
        while True:
            try:
                await asyncio.shield(deleting)
                break
            except asyncio.CancelledError as exc:
                if deleting.cancelled():
                    raise
                cancellation = exc
            except BaseException as exc:
                if cancellation is not None:
                    cancellation.add_note(f"local deletion failed: {type(exc).__name__}: {exc}")
                    raise cancellation from exc
                raise
        if cancellation is not None:
            raise cancellation

    async def _delete(self, path: PathRef, *, expected_etag: str | None = None) -> None:
        if path.is_root:
            raise ProviderError("cannot delete the local filesystem provider root")
        if _WINDOWS:
            try:
                await anyio.to_thread.run_sync(
                    _windows_delete,
                    self._root,
                    path,
                    expected_etag,
                )
                return
            except FileNotFoundError as exc:
                raise NotFoundError(path.as_posix()) from exc
            except FileExistsError as exc:  # pragma: no cover - UUID collision
                raise ConflictError(path.as_posix()) from exc
            except PermissionError as exc:
                raise PermissionDeniedError(path.as_posix()) from exc
            except OSError as exc:
                raise _map_os_error(exc, path.as_posix()) from exc
        if self._root is not None:
            try:
                await anyio.to_thread.run_sync(
                    _rooted_delete,
                    self._root,
                    path,
                    expected_etag,
                )
                return
            except FileNotFoundError as exc:
                raise NotFoundError(path.as_posix()) from exc
            except FileExistsError as exc:  # pragma: no cover - UUID collision
                raise ConflictError(path.as_posix()) from exc
            except PermissionError as exc:
                raise PermissionDeniedError(path.as_posix()) from exc
            except OSError as exc:
                raise _map_os_error(exc, path.as_posix()) from exc
        host = self._resolve_leaf(path)
        try:
            host_stat = await host.lstat()
        except FileNotFoundError as exc:
            raise NotFoundError(host.as_posix()) from exc
        except PermissionError as exc:
            raise PermissionDeniedError(host.as_posix()) from exc
        except OSError as exc:
            # ELOOP / ENAMETOOLONG / EIO / etc. were leaking unmapped
            # through the lstat probe, violating the FileSystemProvider
            # error-taxonomy contract. The second try-block below
            # already had this catch; add the same here.
            raise _map_os_error(exc, host.as_posix()) from exc

        claimed_original: AnyioPath | None = None
        if expected_etag is not None:
            if not _local_revision_matches(_local_etag(host_stat), expected_etag):
                raise ConflictError(f"source changed: {host.as_posix()}")
            original = host
            claimed_original = original
            quarantine = AnyioPath(Path(host.as_posix()).with_name(operation_name("delete")))
            try:
                await anyio.to_thread.run_sync(
                    partial(_rename_no_replace, fresh_destination=True),
                    original.as_posix(),
                    quarantine.as_posix(),
                )
            except FileNotFoundError as exc:
                raise NotFoundError(original.as_posix()) from exc
            except FileExistsError as exc:  # pragma: no cover - UUID collision
                raise ConflictError(quarantine.as_posix()) from exc
            except OSError as exc:
                raise _map_os_error(exc, original.as_posix()) from exc
            host = quarantine

        try:
            # The inner block restores the quarantine claim before the outer
            # handlers map the failure, so the error taxonomy is unchanged and
            # a failed delete no longer leaves the caller's entry renamed to a
            # hidden `.aws-tui-delete-<uuid>` with nothing to put it
            # back. The rooted sibling `_rooted_delete_empty_directory` already
            # does this; reachable in production through `CrossFsMove`, whose
            # source delete passes `expected_etag`.
            try:
                if claimed_original is not None:
                    quarantined_stat = await host.lstat()
                    if _local_stable_identity(quarantined_stat) != _local_stable_identity(
                        host_stat
                    ):
                        raise ConflictError(f"source changed: {claimed_original.as_posix()}")
                    host_stat = quarantined_stat
                if stat.S_ISDIR(host_stat.st_mode) and not stat.S_ISLNK(host_stat.st_mode):
                    await anyio.to_thread.run_sync(_require_removable_tree, str(host))
                    await anyio.to_thread.run_sync(shutil.rmtree, str(host))
                else:
                    await host.unlink()
            except BaseException:
                if claimed_original is not None:
                    try:
                        await anyio.to_thread.run_sync(
                            _rename_no_replace,
                            host.as_posix(),
                            claimed_original.as_posix(),
                        )
                    except (OSError, ProviderError) as restore_exc:
                        raise ProviderError(
                            "delete failed and the original could not be restored "
                            f"from {host.as_posix()}: {restore_exc}"
                        ) from restore_exc
                raise
        except FileNotFoundError as exc:
            raise NotFoundError(host.as_posix()) from exc
        except PermissionError as exc:
            raise PermissionDeniedError(host.as_posix()) from exc
        except OSError as exc:
            raise _map_os_error(exc, host.as_posix()) from exc

    async def delete_empty_directory(
        self, path: PathRef, *, expected_etag: str | None = None
    ) -> None:
        if path.is_root:
            raise ProviderError("cannot delete the local filesystem provider root")
        identity = (
            expected_etag
            if expected_etag is None or expected_etag.startswith(_STAGE_IDENTITY_PREFIX)
            else _local_stage_identity_token(expected_etag)
        )
        if _WINDOWS:
            try:
                await anyio.to_thread.run_sync(
                    _windows_delete_empty_directory,
                    self._root,
                    path,
                    identity,
                )
                return
            except FileNotFoundError as exc:
                raise NotFoundError(path.as_posix()) from exc
            except PermissionError as exc:
                raise PermissionDeniedError(path.as_posix()) from exc
            except OSError as exc:
                if exc.errno == errno.ENOTEMPTY:
                    raise ConflictError(f"directory is not empty: {path.as_posix()}") from exc
                raise _map_os_error(exc, path.as_posix()) from exc
        if self._root is not None:
            try:
                await anyio.to_thread.run_sync(
                    _rooted_delete_empty_directory,
                    self._root,
                    path,
                    identity,
                )
                return
            except FileNotFoundError as exc:
                raise NotFoundError(path.as_posix()) from exc
            except PermissionError as exc:
                raise PermissionDeniedError(path.as_posix()) from exc
            except OSError as exc:
                if exc.errno == errno.ENOTEMPTY:
                    raise ConflictError(f"directory is not empty: {path.as_posix()}") from exc
                raise _map_os_error(exc, path.as_posix()) from exc
        host = self._resolve_leaf(path)
        quarantine = Path(host.as_posix()).with_name(operation_name("rmdir"))
        try:
            await anyio.to_thread.run_sync(
                _claim_and_remove_empty_directory,
                host.as_posix(),
                str(quarantine),
                identity,
            )
        except FileNotFoundError as exc:
            raise NotFoundError(host.as_posix()) from exc
        except PermissionError as exc:
            raise PermissionDeniedError(host.as_posix()) from exc
        except OSError as exc:
            if exc.errno == errno.ENOTEMPTY:
                raise ConflictError(f"directory is not empty: {host.as_posix()}") from exc
            raise _map_os_error(exc, host.as_posix()) from exc

    async def rename(self, src: PathRef, dst: PathRef) -> None:
        if src.is_root or dst.is_root:
            raise ProviderError("cannot rename the local filesystem provider root")
        if _WINDOWS:
            try:
                await anyio.to_thread.run_sync(_windows_rename, self._root, src, dst)
                return
            except FileExistsError as exc:
                raise ConflictError(dst.as_posix()) from exc
            except FileNotFoundError as exc:
                raise NotFoundError(src.as_posix()) from exc
            except PermissionError as exc:
                raise PermissionDeniedError(src.as_posix()) from exc
            except OSError as exc:
                raise _map_os_error(exc, src.as_posix()) from exc
        if self._root is not None:
            try:
                await anyio.to_thread.run_sync(_rooted_rename, self._root, src, dst)
                return
            except FileExistsError as exc:
                raise ConflictError(dst.as_posix()) from exc
            except FileNotFoundError as exc:
                raise NotFoundError(src.as_posix()) from exc
            except PermissionError as exc:
                raise PermissionDeniedError(src.as_posix()) from exc
            except OSError as exc:
                raise _map_os_error(exc, src.as_posix()) from exc
        host_src = self._resolve_leaf(src)
        host_dst = self._resolve_leaf(dst)
        try:
            await anyio.to_thread.run_sync(
                _rename_no_replace,
                host_src.as_posix(),
                host_dst.as_posix(),
            )
        except FileExistsError as exc:
            raise ConflictError(host_dst.as_posix()) from exc
        except FileNotFoundError as exc:
            raise NotFoundError(host_src.as_posix()) from exc
        except PermissionError as exc:
            raise PermissionDeniedError(host_src.as_posix()) from exc
        except OSError as exc:
            raise _map_os_error(exc, host_src.as_posix()) from exc

    def supports_atomic_publish(self, kind: EntryKind) -> bool:
        return kind != EntryKind.DIRECTORY or _supports_atomic_directory_publish(
            descriptor_relative=self._root is not None
        )

    async def capture_stage_revision(self, path: PathRef) -> str:
        revision = (await self.stat(path)).etag
        if revision is None:
            raise ProviderError(f"local stage has no revision: {path.as_posix()}")
        return revision

    async def capture_directory_revision(self, path: PathRef, revision: str) -> str:
        observed = await self.stat(path)
        expected = (
            revision
            if revision.startswith(_STAGE_IDENTITY_PREFIX)
            else _local_stage_identity_token(revision)
        )
        if (
            observed.kind != EntryKind.DIRECTORY
            or observed.etag is None
            or not _local_revision_matches(observed.etag, expected)
        ):
            raise ConflictError(f"stage changed: {path.as_posix()}")
        return observed.etag

    async def atomic_publish_no_replace(
        self,
        staged: PathRef,
        destination: PathRef,
        *,
        expected_source_revision: str,
    ) -> str:
        if staged.is_root or destination.is_root:
            raise ProviderError("cannot rename the local filesystem provider root")
        try:
            async with self._stage_publish_lock:
                if _WINDOWS:
                    return await anyio.to_thread.run_sync(
                        _windows_atomic_publish_no_replace,
                        self._root,
                        staged,
                        destination,
                        expected_source_revision,
                    )
                if self._root is not None:
                    return await anyio.to_thread.run_sync(
                        _rooted_atomic_publish_no_replace,
                        self._root,
                        staged,
                        destination,
                        expected_source_revision,
                    )
                host_staged = self._resolve_leaf(staged)
                host_destination = self._resolve_leaf(destination)
                return await anyio.to_thread.run_sync(
                    _unrooted_atomic_publish_no_replace,
                    host_staged.as_posix(),
                    host_destination.as_posix(),
                    expected_source_revision,
                )
        except FileExistsError as exc:
            raise ConflictError(destination.as_posix()) from exc
        except FileNotFoundError as exc:
            raise NotFoundError(staged.as_posix()) from exc
        except PermissionError as exc:
            raise PermissionDeniedError(staged.as_posix()) from exc
        except OSError as exc:
            raise _map_os_error(exc, staged.as_posix()) from exc

    async def atomic_publish_directory_no_replace(
        self,
        staged: PathRef,
        destination: PathRef,
        *,
        expected_manifest: tuple[StageManifestEntry, ...],
    ) -> str:
        if staged.is_root or destination.is_root:
            raise ProviderError("cannot rename the local filesystem provider root")
        try:
            async with self._stage_publish_lock:
                if _WINDOWS:
                    return await anyio.to_thread.run_sync(
                        _windows_atomic_publish_directory_no_replace,
                        self._root,
                        staged,
                        destination,
                        expected_manifest,
                    )
                if self._root is not None:
                    return await anyio.to_thread.run_sync(
                        _rooted_atomic_publish_directory_no_replace,
                        self._root,
                        staged,
                        destination,
                        expected_manifest,
                    )
                host_staged = self._resolve_leaf(staged)
                host_destination = self._resolve_leaf(destination)
                return await anyio.to_thread.run_sync(
                    _unrooted_atomic_publish_directory_no_replace,
                    host_staged.as_posix(),
                    host_destination.as_posix(),
                    expected_manifest,
                )
        except FileExistsError as exc:
            raise ConflictError(destination.as_posix()) from exc
        except FileNotFoundError as exc:
            raise NotFoundError(staged.as_posix()) from exc
        except PermissionError as exc:
            raise PermissionDeniedError(staged.as_posix()) from exc
        except OSError as exc:
            raise _map_os_error(exc, staged.as_posix()) from exc

    async def preflight_move_revision(self, path: PathRef, revision: str | None) -> None:
        if revision is None:
            raise ProviderError(f"move source has no revision: {path.as_posix()}")
        observed = await self.stat(path)
        if observed.etag != revision:
            raise ConflictError(f"source changed: {path.as_posix()}")

    # ------------------------------------------------------------------
    # Streaming I/O
    # ------------------------------------------------------------------

    async def open_preview(self, path: PathRef, *, budget: PreviewBudget) -> _LocalPreviewSession:
        host = self._resolve_leaf(path)
        budget.charge_request(kind=PreviewRequestKind.OPEN)
        claim = _FdClaim()
        try:
            if _WINDOWS:
                opener = partial(_windows_open, self._root, path, os.O_RDONLY)

                def current() -> os.stat_result:
                    return _windows_lstat(self._root, path)[0]
            elif self._root is not None:
                # Regular files ignore O_NONBLOCK. A FIFO must not strand an
                # uncancellable opener before the regular-file check can run.
                opener = partial(_rooted_open, self._root, path, os.O_RDONLY | os.O_NONBLOCK)
                current = partial(_rooted_lstat, self._root, path)
            else:
                opener = partial(_open_nofollow, host.as_posix(), os.O_RDONLY | os.O_NONBLOCK)
                current = partial(os.lstat, host.as_posix())

            snapshots: list[ReadSnapshot] = []

            def open_snapshot() -> int:
                # Deposit into _FdClaim only after all descriptor work ends;
                # cancellation may abandon a deposited descriptor immediately.
                fd = opener()
                try:
                    observed = os.fstat(fd)
                    if not stat.S_ISREG(observed.st_mode):
                        raise UnsupportedSourceError(f"not a regular file: {host.as_posix()}")
                    snapshots.append(ReadSnapshot(observed.st_size, _local_etag(observed)))
                    return fd
                except BaseException:
                    os.close(fd)
                    raise

            fd = await anyio.to_thread.run_sync(claim.open_with, open_snapshot)
            snapshot = snapshots[0]
            budget.check()
            session = _LocalPreviewSession(fd, snapshot, budget, current, host.as_posix())
            claim.release()
            return session
        except OSError as exc:
            if exc.errno == errno.EISDIR:
                raise UnsupportedSourceError(f"not a regular file: {host.as_posix()}") from exc
            if exc.errno == errno.ELOOP:
                raise UnsupportedSourceError(f"refusing symlink: {host.as_posix()}") from exc
            raise _map_os_error(exc, host.as_posix()) from exc
        finally:
            claim.abandon()

    async def read_upload_stream(
        self, path: PathRef, *, expected: FileEntry, chunk_size: int = _DEFAULT_CHUNK_SIZE
    ) -> AsyncIterator[bytes]:
        """Read only the reviewed regular-file revision, validating through EOF.

        This is a provider revision check, not a cryptographic filesystem
        snapshot. The uploader must consume final EOF before publication.
        """
        if (
            expected.kind != EntryKind.FILE
            or type(expected.size) is not int
            or expected.size < 0
            or not isinstance(expected.etag, str)
            or not expected.etag
        ):
            raise UploadSourceChangedError("Upload source has no reviewed regular-file revision")
        if type(chunk_size) is not int or not 0 < chunk_size <= _DEFAULT_CHUNK_SIZE:
            raise UploadSourceChangedError("Upload source chunk size must be between 1 and 8 MiB")
        try:
            return await self.read_stream(path, chunk_size=chunk_size, _expected_upload=expected)
        except ProviderError as exc:
            raise UploadSourceChangedError(f"Upload source changed: {path.as_posix()}") from exc

    async def read_stream(
        self,
        path: PathRef,
        *,
        chunk_size: int = _DEFAULT_CHUNK_SIZE,
        _expected_upload: FileEntry | None = None,
    ) -> AsyncIterator[bytes]:
        host = self._resolve_leaf(path)

        async def _iterate() -> AsyncIterator[bytes]:
            # See ``_FdClaim``: a raw task cancellation unwinds this frame
            # before the worker thread returns, so the descriptor has to be
            # owned by an object both sides can reach, not by ``fd`` alone.
            claim = _FdClaim()
            fd: int | None = None
            try:
                if _WINDOWS:
                    opener = partial(_windows_open, self._root, path, os.O_RDONLY)
                elif self._root is not None or _expected_upload is not None:
                    opener = partial(
                        _rooted_open, self._root or Path("/"), path, os.O_RDONLY | os.O_NONBLOCK
                    )
                else:
                    opener = partial(_open_nofollow, host.as_posix(), os.O_RDONLY | os.O_NONBLOCK)
                fd = await anyio.to_thread.run_sync(claim.open_with, opener)
                opened = os.fstat(fd)
                if not stat.S_ISREG(opened.st_mode):
                    raise UnsupportedSourceError(f"not a regular file: {host.as_posix()}")
                async with _owned_async_file(claim, fd, "rb") as fh:
                    transferred = 0

                    async def validate_upload() -> None:
                        if _expected_upload is None:
                            return

                        async def validate() -> None:
                            revision = await anyio.to_thread.run_sync(
                                _open_file_revision, fd, host.as_posix()
                            )
                            if (
                                revision != _expected_upload.etag
                                or await self.inspect_upload_entry(path) != _expected_upload
                            ):
                                raise UploadSourceChangedError(
                                    f"Upload source changed: {path.as_posix()}"
                                )

                        validation = asyncio.create_task(validate())
                        try:
                            await asyncio.shield(validation)
                        except asyncio.CancelledError:
                            # Raw Textual/asyncio cancellation can abandon an
                            # anyio worker. Drain before closing its descriptor.
                            while not validation.done():
                                with suppress(Exception, asyncio.CancelledError):
                                    await asyncio.shield(validation)
                            if not validation.cancelled():
                                validation.exception()
                            raise

                    await validate_upload()
                    while True:
                        chunk = await fh.read(chunk_size)
                        await validate_upload()
                        transferred += len(chunk)
                        if _expected_upload is not None:
                            expected_size = _expected_upload.size
                            if (
                                expected_size is None
                                or transferred > expected_size
                                or (not chunk and transferred != expected_size)
                            ):
                                raise UploadSourceChangedError(
                                    f"Upload source size changed: {path.as_posix()}"
                                )
                        if not chunk:
                            return
                        yield chunk
            except ProviderError as exc:
                if _expected_upload is not None and not isinstance(exc, UploadSourceChangedError):
                    raise UploadSourceChangedError(
                        f"Upload source changed: {path.as_posix()}"
                    ) from exc
                raise
            except FileNotFoundError as exc:
                if _expected_upload is not None:
                    raise UploadSourceChangedError(
                        f"Upload source changed: {path.as_posix()}"
                    ) from exc
                raise NotFoundError(host.as_posix()) from exc
            except PermissionError as exc:
                raise PermissionDeniedError(host.as_posix()) from exc
            except OSError as exc:
                if _expected_upload is not None:
                    raise UploadSourceChangedError(
                        f"Upload source changed: {path.as_posix()}"
                    ) from exc
                if exc.errno == errno.ELOOP:
                    raise UnsupportedSourceError(f"refusing symlink: {host.as_posix()}") from exc
                raise _map_os_error(exc, host.as_posix()) from exc
            finally:
                claim.abandon()

        return _iterate()

    async def write_stream(
        self,
        path: PathRef,
        source: AsyncIterator[bytes],
        *,
        total_size: int | None = None,
        progress: ProgressCallback | None = None,
        overwrite: bool = True,
        stage_claim: Callable[[str], None] | None = None,
        file_mode: int | None = None,
    ) -> None:
        host = self._resolve_leaf(path)
        flags = os.O_WRONLY | os.O_CREAT | (os.O_TRUNC if overwrite else os.O_EXCL)
        # The mode is given at creation, and the umask reduces it. Never set it by a later chmod.
        create_mode = 0o666 if file_mode is None else file_mode & 0o777
        # The claim owns a late opener result until a file object takes it.
        claim = _FdClaim()
        try:
            if _WINDOWS:
                opener = partial(_windows_open, self._root, path, flags)
            elif self._root is not None:
                opener = partial(_rooted_open, self._root, path, flags, create_mode)
            else:
                opener = partial(_open_nofollow, host.as_posix(), flags, mode=create_mode)
            if stage_claim is None:
                fd = await anyio.to_thread.run_sync(claim.open_with, opener)
            else:
                fd = await _open_claimed_stage(claim, opener, stage_claim, str(host))
            async with _owned_async_file(claim, fd, "wb") as fh:
                bytes_written = 0
                async for chunk in source:
                    await fh.write(chunk)
                    bytes_written += len(chunk)
                    if progress is not None:
                        progress(
                            TransferProgress(
                                bytes_transferred=bytes_written,
                                bytes_total=total_size,
                            )
                        )
                # The data must reach the drive before anything can treat the write as done:
                # a move deletes its source, and an overwrite its backup, right after. The
                # publish then flushes the drive's cache once (``F_FULLFSYNC`` on macOS) for
                # all of its files; doing that per file made a 200-file copy 4x slower.
                await fh.flush()
                await _run_drained(_fsync_file, fd)
                if stage_claim is not None:
                    stage_claim(_open_file_revision(fd, str(host)))
        except FileExistsError as exc:
            raise ConflictError(host.as_posix()) from exc
        except FileNotFoundError as exc:
            raise NotFoundError(host.as_posix()) from exc
        except IsADirectoryError as exc:
            raise ConflictError(f"is a directory: {host.as_posix()}") from exc
        except PermissionError as exc:
            raise PermissionDeniedError(host.as_posix()) from exc
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise ConflictError(f"refusing symlink: {host.as_posix()}") from exc
            raise _map_os_error(exc, host.as_posix()) from exc
        finally:
            claim.abandon()

    async def posix_file_mode(self, path: PathRef) -> int | None:
        """Return the entry's permission bits masked to ``0o777``, or None on Windows.

        ``lstat`` is used: a symlink reports its own mode, and the copy then refuses it.
        """
        if _WINDOWS:
            return None
        host = self._resolve_leaf(path)
        try:
            if self._root is not None:
                value = await anyio.to_thread.run_sync(_rooted_lstat, self._root, path)
            else:
                value = await anyio.to_thread.run_sync(os.lstat, host.as_posix())
        except OSError as exc:
            raise _map_os_error(exc, host.as_posix()) from exc
        return stat.S_IMODE(value.st_mode) & 0o777


# ---------------------------------------------------------------------------
# Internals
# ---------------------------------------------------------------------------


def _fsync_file(fd: int) -> None:
    """Hand a written file's data to the drive (see ``write_stream``)."""
    os.fsync(fd)


async def _run_drained(function: Callable[[int], None], fd: int) -> None:
    """Run blocking descriptor work on a worker thread and never abandon it.

    A cancelled caller closes the descriptor next, so wait for the worker to finish with
    it first. Cancellation stays primary over a failure of the drained work.
    """
    work = asyncio.ensure_future(anyio.to_thread.run_sync(function, fd))
    try:
        await asyncio.shield(work)
    except asyncio.CancelledError:
        while not work.done():
            with suppress(Exception, asyncio.CancelledError):
                await asyncio.shield(work)
        if not work.cancelled():
            work.exception()
        raise


def _open_file_revision(fd: int, path: str) -> str:
    if _WINDOWS:
        import importlib

        msvcrt = importlib.import_module("msvcrt")
        return _windows_api().revision(msvcrt.get_osfhandle(fd), path)
    return _local_etag(os.fstat(fd))


async def _open_claimed_stage(
    claim: _FdClaim, opener: Callable[[], int], receipt: Callable[[str], None], path: str
) -> int:
    """Drain the ownership-producing opener before transfer cancellation cleanup."""

    def owned_opener() -> int:
        fd = opener()
        try:
            receipt(_local_stage_identity_token(_open_file_revision(fd, path)))
        except BaseException:
            os.close(fd)
            raise
        return fd

    opened = asyncio.create_task(anyio.to_thread.run_sync(claim.open_with, owned_opener))
    cancellation: asyncio.CancelledError | None = None
    while True:
        try:
            fd = await asyncio.shield(opened)
            break
        except asyncio.CancelledError as exc:
            if opened.cancelled():
                raise
            cancellation = exc
        except BaseException as exc:
            if cancellation is not None:
                raise cancellation from exc
            raise
    if cancellation is not None:
        raise cancellation
    return fd


def _windows_path_ref(path: PathRef) -> PureWindowsPath:
    if path.is_root:
        raise ProviderError("the Windows drive list is a virtual filesystem root")
    drive, *rest = path.segments
    if len(drive) != 2 or not drive[0].isalpha() or drive[1] != ":":
        raise ProviderError("an unrooted Windows local path must start with a drive such as C:")
    return PureWindowsPath(f"{drive}\\", *rest)


def _windows_drive_entries() -> list[FileEntry]:
    list_drives = getattr(os, "listdrives", None)
    drives = (
        list_drives()
        if callable(list_drives)
        else [f"{letter}:\\" for letter in ascii_uppercase if Path(f"{letter}:\\").exists()]
    )
    return [
        FileEntry(
            name=drive.rstrip("\\/"),
            kind=EntryKind.DIRECTORY,
            size=None,
            modified=None,
        )
        for drive in drives
    ]


_WINDOWS_FILE_ATTRIBUTE_DIRECTORY = 0x00000010
_WINDOWS_FILE_ATTRIBUTE_REPARSE_POINT = 0x00000400
_WINDOWS_FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
_WINDOWS_FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
_WINDOWS_FILE_LIST_DIRECTORY = 0x00000001
_WINDOWS_FILE_READ_ATTRIBUTES = 0x00000080
_WINDOWS_DELETE_ACCESS = 0x00010000
_WINDOWS_GENERIC_READ = 0x80000000
_WINDOWS_GENERIC_WRITE = 0x40000000
_WINDOWS_FILE_SHARE_READ = 0x00000001
_WINDOWS_FILE_SHARE_WRITE = 0x00000002
_WINDOWS_CREATE_NEW = 1
_WINDOWS_OPEN_EXISTING = 3
_WINDOWS_FILE_BASIC_INFO = 0
_WINDOWS_FILE_DISPOSITION_INFO = 4
_WINDOWS_FILE_RENAME_INFORMATION = 10
_WINDOWS_FILE_NAME_OPENED = 0x00000008
_WINDOWS_INVALID_HANDLE = ctypes.c_void_p(-1).value
_WINDOWS_RESERVED_NAMES = {
    "AUX",
    "CON",
    "NUL",
    "PRN",
    *(f"COM{number}" for number in range(1, 10)),
    *(f"LPT{number}" for number in range(1, 10)),
    *(f"COM{number}" for number in "¹²³"),
    *(f"LPT{number}" for number in "¹²³"),
}


class _WindowsFileInformation(ctypes.Structure):
    _fields_ = [
        ("dwFileAttributes", wintypes.DWORD),
        ("ftCreationTime", wintypes.FILETIME),
        ("ftLastAccessTime", wintypes.FILETIME),
        ("ftLastWriteTime", wintypes.FILETIME),
        ("dwVolumeSerialNumber", wintypes.DWORD),
        ("nFileSizeHigh", wintypes.DWORD),
        ("nFileSizeLow", wintypes.DWORD),
        ("nNumberOfLinks", wintypes.DWORD),
        ("nFileIndexHigh", wintypes.DWORD),
        ("nFileIndexLow", wintypes.DWORD),
    ]


class _WindowsBasicInformation(ctypes.Structure):
    _fields_ = [
        ("CreationTime", ctypes.c_longlong),
        ("LastAccessTime", ctypes.c_longlong),
        ("LastWriteTime", ctypes.c_longlong),
        ("ChangeTime", ctypes.c_longlong),
        ("FileAttributes", wintypes.DWORD),
    ]


class _WindowsRenameInformation(ctypes.Structure):
    _fields_ = [
        ("ReplaceIfExists", ctypes.c_ubyte),
        ("RootDirectory", wintypes.HANDLE),
        ("FileNameLength", wintypes.DWORD),
        ("FileName", wintypes.WCHAR * 1),
    ]


class _WindowsDispositionInformation(ctypes.Structure):
    _fields_ = [("DeleteFile", ctypes.c_ubyte)]


class _WindowsIOStatusBlock(ctypes.Structure):
    _fields_ = [
        ("Status", wintypes.LONG),
        ("Information", ctypes.c_size_t),
    ]


def _raise_windows_error_code(code: int, path: str) -> None:
    format_error = cast(Callable[[int], str], ctypes.__dict__["FormatError"])
    message = format_error(code)
    if code in {2, 3}:
        raise FileNotFoundError(errno.ENOENT, message, path)
    if code in {5, 32, 33}:
        raise PermissionError(errno.EACCES, message, path)
    if code in {80, 183}:
        raise FileExistsError(errno.EEXIST, message, path)
    if code == 145:
        raise OSError(errno.ENOTEMPTY, message, path)
    if code == 267:
        raise NotADirectoryError(errno.ENOTDIR, message, path)
    if code == 17:
        raise OSError(errno.EXDEV, message, path)
    raise OSError(errno.EIO, f"WinError {code}: {message}", path)


def _raise_windows_error(path: str) -> None:
    get_last_error = cast(Callable[[], int], ctypes.__dict__["get_last_error"])
    _raise_windows_error_code(get_last_error(), path)


class _WindowsAPI:
    """Typed, minimal wrapper around the Win32 calls LocalFS requires."""

    def __init__(self) -> None:
        dll_factory = getattr(ctypes, "WinDLL", None)
        if dll_factory is None:  # pragma: no cover - guarded by _WINDOWS
            raise ProviderError("Win32 APIs are unavailable on this platform")
        self._dll: Any = dll_factory("kernel32", use_last_error=True)
        self._ntdll: Any = dll_factory("ntdll")
        self._dll.CreateFileW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.LPVOID,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.HANDLE,
        ]
        self._dll.CreateFileW.restype = wintypes.HANDLE
        self._dll.CloseHandle.argtypes = [wintypes.HANDLE]
        self._dll.CloseHandle.restype = wintypes.BOOL
        self._dll.GetFileInformationByHandle.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(_WindowsFileInformation),
        ]
        self._dll.GetFileInformationByHandle.restype = wintypes.BOOL
        self._dll.GetFileInformationByHandleEx.argtypes = [
            wintypes.HANDLE,
            ctypes.c_int,
            wintypes.LPVOID,
            wintypes.DWORD,
        ]
        self._dll.GetFileInformationByHandleEx.restype = wintypes.BOOL
        self._dll.SetFileInformationByHandle.argtypes = [
            wintypes.HANDLE,
            ctypes.c_int,
            wintypes.LPVOID,
            wintypes.DWORD,
        ]
        self._dll.SetFileInformationByHandle.restype = wintypes.BOOL
        self._dll.GetFinalPathNameByHandleW.argtypes = [
            wintypes.HANDLE,
            wintypes.LPWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
        ]
        self._dll.GetFinalPathNameByHandleW.restype = wintypes.DWORD
        self._dll.CreateDirectoryW.argtypes = [wintypes.LPCWSTR, wintypes.LPVOID]
        self._dll.CreateDirectoryW.restype = wintypes.BOOL
        self._ntdll.NtSetInformationFile.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(_WindowsIOStatusBlock),
            wintypes.LPVOID,
            wintypes.ULONG,
            ctypes.c_int,
        ]
        self._ntdll.NtSetInformationFile.restype = wintypes.LONG
        self._ntdll.RtlNtStatusToDosError.argtypes = [wintypes.LONG]
        self._ntdll.RtlNtStatusToDosError.restype = wintypes.ULONG

    def open(self, path: str, *, access: int, disposition: int) -> int:
        share_mode = _WINDOWS_FILE_SHARE_READ
        if access & _WINDOWS_FILE_LIST_DIRECTORY:
            # A handle-relative rename opens its target against the locked
            # directory with write access. Permit that while continuing to
            # withhold delete sharing, which prevents path replacement.
            share_mode |= _WINDOWS_FILE_SHARE_WRITE
        handle = self._dll.CreateFileW(
            path,
            access,
            # Keep the opened entry stable while its path is validated and used.
            # Withholding delete sharing blocks reparse mutation and path replacement.
            share_mode,
            None,
            disposition,
            _WINDOWS_FILE_FLAG_BACKUP_SEMANTICS | _WINDOWS_FILE_FLAG_OPEN_REPARSE_POINT,
            None,
        )
        if handle == _WINDOWS_INVALID_HANDLE:
            _raise_windows_error(path)
        return int(handle)

    def close(self, handle: int) -> None:
        if not self._dll.CloseHandle(handle):  # pragma: no cover - defensive cleanup
            _raise_windows_error("handle")

    def attributes(self, handle: int, path: str) -> int:
        return int(self.file_information(handle, path).dwFileAttributes)

    def file_information(self, handle: int, path: str) -> _WindowsFileInformation:
        information = _WindowsFileInformation()
        if not self._dll.GetFileInformationByHandle(handle, ctypes.byref(information)):
            _raise_windows_error(path)
        return information

    def basic_information(self, handle: int, path: str) -> _WindowsBasicInformation:
        information = _WindowsBasicInformation()
        if not self._dll.GetFileInformationByHandleEx(
            handle,
            _WINDOWS_FILE_BASIC_INFO,
            ctypes.byref(information),
            ctypes.sizeof(information),
        ):
            _raise_windows_error(path)
        return information

    def revision(self, handle: int, path: str) -> str:
        return _windows_revision(
            self.file_information(handle, path),
            self.basic_information(handle, path),
        )

    def final_path(self, handle: int, path: str) -> str:
        def query(flags: int) -> str:
            return self._query_final_path(handle, path, flags)

        return _normalize_windows_final_path(_windows_final_path_with_fallback(query))

    def _query_final_path(self, handle: int, path: str, flags: int) -> str:
        required = int(self._dll.GetFinalPathNameByHandleW(handle, None, 0, flags))
        if required == 0:
            _raise_windows_error(path)
        buffer = ctypes.create_unicode_buffer(required + 1)
        written = int(self._dll.GetFinalPathNameByHandleW(handle, buffer, len(buffer), flags))
        if written == 0 or written >= len(buffer):
            _raise_windows_error(path)
        return buffer.value

    def rename_handle(self, handle: int, parent_handle: int, name: str, path: str) -> None:
        encoded_name = name.encode("utf-16-le")
        name_offset = _WindowsRenameInformation.FileName.offset
        # Windows requires the allocation to include the complete base
        # structure in addition to the variable-length filename payload.
        buffer_size = ctypes.sizeof(_WindowsRenameInformation) + len(encoded_name)
        buffer = ctypes.create_string_buffer(buffer_size)
        information = ctypes.cast(
            buffer,
            ctypes.POINTER(_WindowsRenameInformation),
        ).contents
        information.ReplaceIfExists = 0
        information.RootDirectory = parent_handle
        information.FileNameLength = len(encoded_name)
        ctypes.memmove(ctypes.addressof(buffer) + name_offset, encoded_name, len(encoded_name))
        io_status = _WindowsIOStatusBlock()
        status = int(
            self._ntdll.NtSetInformationFile(
                handle,
                ctypes.byref(io_status),
                buffer,
                buffer_size,
                _WINDOWS_FILE_RENAME_INFORMATION,
            )
        )
        if status < 0:
            code = int(self._ntdll.RtlNtStatusToDosError(status))
            _raise_windows_error_code(code, path)

    def delete_handle(self, handle: int, path: str) -> None:
        information = _WindowsDispositionInformation(DeleteFile=1)
        if not self._dll.SetFileInformationByHandle(
            handle,
            _WINDOWS_FILE_DISPOSITION_INFO,
            ctypes.byref(information),
            ctypes.sizeof(information),
        ):
            _raise_windows_error(path)

    def mkdir(self, path: str) -> None:
        if not self._dll.CreateDirectoryW(path, None):
            _raise_windows_error(path)


_WINDOWS_API: _WindowsAPI | None = None


def _windows_api() -> _WindowsAPI:
    global _WINDOWS_API
    if not _WINDOWS:
        raise ProviderError("Win32 APIs are unavailable on this platform")
    if _WINDOWS_API is None:
        _WINDOWS_API = _WindowsAPI()
    return _WINDOWS_API


def _windows_final_path_with_fallback(query: Callable[[int], str]) -> str:
    try:
        return query(0)
    except PermissionError:
        return query(_WINDOWS_FILE_NAME_OPENED)


def _windows_revision(file_information: Any, basic_information: Any) -> str:
    file_index = int(file_information.nFileIndexHigh) << 32 | int(file_information.nFileIndexLow)
    file_size = int(file_information.nFileSizeHigh) << 32 | int(file_information.nFileSizeLow)
    return ":".join(
        (
            "windows",
            str(file_information.dwVolumeSerialNumber),
            str(file_index),
            str(file_size),
            str(basic_information.LastWriteTime),
            str(basic_information.ChangeTime),
        )
    )


def _normalize_windows_final_path(path: str) -> str:
    if path.startswith("\\\\?\\UNC\\"):
        path = f"\\\\{path[8:]}"
    elif path.startswith("\\\\?\\") or path.startswith("\\??\\"):
        path = path[4:]
    return ntpath.normcase(ntpath.normpath(path))


def _windows_path_is_contained(path: str, root: str) -> bool:
    normalized_path = _normalize_windows_final_path(path)
    normalized_root = _normalize_windows_final_path(root)
    try:
        return ntpath.commonpath((normalized_path, normalized_root)) == normalized_root
    except ValueError:
        return False


def _validate_windows_relative(path: PathRef) -> None:
    for segment in path.segments:
        device_name = segment.split(".", 1)[0].upper()
        if (
            segment in {"", ".", ".."}
            or segment[-1:] in {" ", "."}
            or any(character in '<>:"/\\|?*' or ord(character) < 32 for character in segment)
            or device_name in _WINDOWS_RESERVED_NAMES
        ):
            raise ProviderError(f"path {path.as_posix()!r} contains an unsafe Windows segment")


def _windows_base_and_segments(root: Path | None, path: PathRef) -> tuple[str, tuple[str, ...]]:
    if root is not None:
        _validate_windows_relative(path)
        return str(root), path.segments
    if any(segment in {".", ".."} for segment in path.segments):
        raise ProviderError(f"path {path.as_posix()!r} contains an unsafe dot segment")
    native = _windows_path_ref(path)
    relative = PathRef(tuple(path.segments[1:]))
    _validate_windows_relative(relative)
    return str(PureWindowsPath(native.anchor)), relative.segments


def _windows_reject_reparse(
    attributes: int,
    path: str,
    *,
    error: type[ConflictError] = ConflictError,
) -> None:
    """Refuse a reparse point (symlink, junction, mount point).

    ``error`` selects which refusal this is. Reading a reparse point is a
    permanent *source* refusal -- the Windows analogue of the ``ELOOP`` branch
    in ``read_stream`` -- so the leaf open passes
    :class:`UnsupportedSourceError` there, which stops
    ``CrossFsCopy._copy_file_atomically`` retrying it as though a different
    destination name could help. Every other call site keeps the plain
    :class:`ConflictError`: at the destination, a different name genuinely does
    avoid the reparse point.
    """
    if attributes & _WINDOWS_FILE_ATTRIBUTE_REPARSE_POINT:
        raise error(f"refusing reparse point traversal: {path}")


def _windows_require_directory(attributes: int, path: str) -> None:
    if not attributes & _WINDOWS_FILE_ATTRIBUTE_DIRECTORY:
        raise NotADirectoryError(errno.ENOTDIR, os.strerror(errno.ENOTDIR), path)


def _windows_assert_contained(api: _WindowsAPI, handle: int, path: str, root: str) -> None:
    final_path = api.final_path(handle, path)
    if not _windows_path_is_contained(final_path, root):
        raise ProviderError(f"path {path!r} escapes Windows filesystem root {root}")


@contextmanager
def _windows_locked_walk(
    root: Path | None,
    path: PathRef,
    *,
    include_leaf: bool,
) -> Iterator[tuple[str, int, str]]:
    api = _windows_api()
    base, segments = _windows_base_and_segments(root, path)
    selected = segments if include_leaf else segments[:-1]
    handles: list[int] = []
    current = base
    try:
        base_handle = api.open(
            base,
            access=_WINDOWS_FILE_LIST_DIRECTORY | _WINDOWS_FILE_READ_ATTRIBUTES,
            disposition=_WINDOWS_OPEN_EXISTING,
        )
        handles.append(base_handle)
        base_attributes = api.attributes(base_handle, base)
        _windows_reject_reparse(base_attributes, base)
        _windows_require_directory(base_attributes, base)
        anchor = api.final_path(base_handle, base)
        for segment in selected:
            current = ntpath.join(current, segment)
            handle = api.open(
                current,
                access=_WINDOWS_FILE_LIST_DIRECTORY | _WINDOWS_FILE_READ_ATTRIBUTES,
                disposition=_WINDOWS_OPEN_EXISTING,
            )
            handles.append(handle)
            attributes = api.attributes(handle, current)
            _windows_reject_reparse(attributes, current)
            _windows_require_directory(attributes, current)
            _windows_assert_contained(api, handle, current, anchor)
        yield current, handles[-1], anchor
    finally:
        for handle in reversed(handles):
            api.close(handle)


@contextmanager
def _windows_locked_parent(root: Path | None, path: PathRef) -> Iterator[tuple[str, int, str, str]]:
    if path.is_root:
        raise ProviderError("the provider root has no parent entry")
    with _windows_locked_walk(root, path, include_leaf=False) as (parent, handle, anchor):
        yield parent, handle, path.name, anchor


def _windows_list(root: Path | None, path: PathRef) -> list[tuple[str, os.stat_result, str]]:
    api = _windows_api()
    with _windows_locked_walk(root, path, include_leaf=True) as (directory, _handle, anchor):
        rows: list[tuple[str, os.stat_result, str]] = []
        for child in Path(directory).iterdir():
            child_path = str(child)
            try:
                handle = api.open(
                    child_path,
                    access=_WINDOWS_FILE_READ_ATTRIBUTES,
                    disposition=_WINDOWS_OPEN_EXISTING,
                )
            except FileNotFoundError:
                continue
            try:
                attributes = api.attributes(handle, child_path)
                if not attributes & _WINDOWS_FILE_ATTRIBUTE_REPARSE_POINT:
                    _windows_assert_contained(api, handle, child_path, anchor)
                value = child.lstat()
                revision = api.revision(handle, child_path)
            finally:
                api.close(handle)
            if len(rows) >= _MAX_LISTING_ENTRIES:
                raise ProviderError(
                    f"local directory listing exceeded the listing safety limit "
                    f"of {_MAX_LISTING_ENTRIES} entries"
                )
            rows.append((child.name, value, revision))
        return rows


def _windows_lstat(root: Path | None, path: PathRef) -> tuple[os.stat_result, str]:
    api = _windows_api()
    if path.is_root:
        with _windows_locked_walk(root, path, include_leaf=True) as (host, handle, _anchor):
            return Path(host).lstat(), api.revision(handle, host)
    with _windows_locked_parent(root, path) as (parent, _parent_handle, name, anchor):
        host = ntpath.join(parent, name)
        handle = api.open(
            host,
            access=_WINDOWS_FILE_READ_ATTRIBUTES,
            disposition=_WINDOWS_OPEN_EXISTING,
        )
        try:
            attributes = api.attributes(handle, host)
            if not attributes & _WINDOWS_FILE_ATTRIBUTE_REPARSE_POINT:
                _windows_assert_contained(api, handle, host, anchor)
            return Path(host).lstat(), api.revision(handle, host)
        finally:
            api.close(handle)


def _windows_mkdir(root: Path | None, path: PathRef) -> None:
    api = _windows_api()
    base, segments = _windows_base_and_segments(root, path)
    handles: list[int] = []
    current = base
    try:
        base_handle = api.open(
            base,
            access=_WINDOWS_FILE_LIST_DIRECTORY | _WINDOWS_FILE_READ_ATTRIBUTES,
            disposition=_WINDOWS_OPEN_EXISTING,
        )
        handles.append(base_handle)
        attributes = api.attributes(base_handle, base)
        _windows_reject_reparse(attributes, base)
        _windows_require_directory(attributes, base)
        anchor = api.final_path(base_handle, base)
        for segment in segments:
            current = ntpath.join(current, segment)
            with suppress(FileExistsError):
                api.mkdir(current)
            handle = api.open(
                current,
                access=_WINDOWS_FILE_LIST_DIRECTORY | _WINDOWS_FILE_READ_ATTRIBUTES,
                disposition=_WINDOWS_OPEN_EXISTING,
            )
            handles.append(handle)
            attributes = api.attributes(handle, current)
            _windows_reject_reparse(attributes, current)
            _windows_require_directory(attributes, current)
            _windows_assert_contained(api, handle, current, anchor)
    finally:
        for handle in reversed(handles):
            api.close(handle)


def _windows_claim_directory(root: Path | None, path: PathRef) -> str:
    api = _windows_api()
    with _windows_locked_parent(root, path) as (parent, _parent_handle, name, anchor):
        host = ntpath.join(parent, name)
        api.mkdir(host)
        handle = api.open(
            host,
            access=_WINDOWS_FILE_READ_ATTRIBUTES,
            disposition=_WINDOWS_OPEN_EXISTING,
        )
        try:
            attributes = api.attributes(handle, host)
            _windows_reject_reparse(attributes, host)
            _windows_require_directory(attributes, host)
            _windows_assert_contained(api, handle, host, anchor)
            return api.revision(handle, host)
        finally:
            api.close(handle)


def _windows_open(root: Path | None, path: PathRef, flags: int) -> int:
    api = _windows_api()
    writing = bool(flags & (os.O_WRONLY | os.O_RDWR))
    access = (
        _WINDOWS_GENERIC_WRITE | _WINDOWS_FILE_READ_ATTRIBUTES if writing else _WINDOWS_GENERIC_READ
    )
    with _windows_locked_parent(root, path) as (parent, _parent_handle, name, anchor):
        host = ntpath.join(parent, name)
        if writing and flags & os.O_EXCL:
            handle = api.open(host, access=access, disposition=_WINDOWS_CREATE_NEW)
        elif writing and flags & os.O_CREAT:
            try:
                handle = api.open(host, access=access, disposition=_WINDOWS_OPEN_EXISTING)
            except FileNotFoundError:
                try:
                    handle = api.open(host, access=access, disposition=_WINDOWS_CREATE_NEW)
                except FileExistsError:
                    handle = api.open(host, access=access, disposition=_WINDOWS_OPEN_EXISTING)
        else:
            handle = api.open(host, access=access, disposition=_WINDOWS_OPEN_EXISTING)
        try:
            attributes = api.attributes(handle, host)
            _windows_reject_reparse(
                attributes,
                host,
                error=ConflictError if writing else UnsupportedSourceError,
            )
            if attributes & _WINDOWS_FILE_ATTRIBUTE_DIRECTORY:
                raise IsADirectoryError(errno.EISDIR, os.strerror(errno.EISDIR), host)
            _windows_assert_contained(api, handle, host, anchor)
            import msvcrt

            open_osfhandle = cast(Callable[[int, int], int], msvcrt.__dict__["open_osfhandle"])
            binary_flag = cast(int, os.__dict__.get("O_BINARY", 0))
            descriptor_flags = (os.O_WRONLY if writing else os.O_RDONLY) | binary_flag
            fd = open_osfhandle(handle, descriptor_flags)
            handle = -1
            try:
                if writing and flags & os.O_TRUNC:
                    os.ftruncate(fd, 0)
            except BaseException:
                os.close(fd)
                raise
            return fd
        except BaseException:
            if handle != -1:
                api.close(handle)
            raise


def _windows_restore_claim(handle: int, parent_handle: int, name: str, path: str) -> None:
    try:
        _windows_api().rename_handle(handle, parent_handle, name, path)
    except OSError as restore_exc:
        raise ProviderError(
            "filesystem mutation failed and the claimed entry could not be restored from "
            f"{path}: {restore_exc}"
        ) from restore_exc


def _windows_remove_tree_handle(handle: int, path: str, anchor: str) -> None:
    api = _windows_api()
    attributes = api.attributes(handle, path)
    if not attributes & _WINDOWS_FILE_ATTRIBUTE_REPARSE_POINT:
        _windows_assert_contained(api, handle, path, anchor)
    if (
        attributes & _WINDOWS_FILE_ATTRIBUTE_DIRECTORY
        and not attributes & _WINDOWS_FILE_ATTRIBUTE_REPARSE_POINT
    ):
        for child in Path(path).iterdir():
            child_path = str(child)
            child_handle = api.open(
                child_path,
                access=_WINDOWS_DELETE_ACCESS | _WINDOWS_FILE_READ_ATTRIBUTES,
                disposition=_WINDOWS_OPEN_EXISTING,
            )
            try:
                _windows_remove_tree_handle(child_handle, child_path, anchor)
            finally:
                api.close(child_handle)
    api.delete_handle(handle, path)


def _windows_delete(
    root: Path | None,
    path: PathRef,
    expected_etag: str | None,
) -> None:
    api = _windows_api()
    with _windows_locked_parent(root, path) as (parent, parent_handle, name, anchor):
        host = ntpath.join(parent, name)
        handle = api.open(
            host,
            access=_WINDOWS_DELETE_ACCESS | _WINDOWS_FILE_READ_ATTRIBUTES,
            disposition=_WINDOWS_OPEN_EXISTING,
        )
        try:
            observed_revision = api.revision(handle, host)
            if expected_etag is not None and not _local_revision_matches(
                observed_revision, expected_etag
            ):
                raise ConflictError(f"source changed: {path.as_posix()}")
            attributes = api.attributes(handle, host)
            if not attributes & _WINDOWS_FILE_ATTRIBUTE_REPARSE_POINT:
                _windows_assert_contained(api, handle, host, anchor)
            quarantine_name = operation_name("delete")
            quarantine = ntpath.join(parent, quarantine_name)
            api.rename_handle(handle, parent_handle, quarantine_name, host)
            try:
                _windows_remove_tree_handle(handle, quarantine, anchor)
            except BaseException:
                _windows_restore_claim(handle, parent_handle, name, quarantine)
                raise
        finally:
            api.close(handle)


def _windows_delete_empty_directory(
    root: Path | None, path: PathRef, expected_etag: str | None = None
) -> None:
    api = _windows_api()
    with _windows_locked_parent(root, path) as (parent, parent_handle, name, anchor):
        host = ntpath.join(parent, name)
        handle = api.open(
            host,
            access=_WINDOWS_DELETE_ACCESS | _WINDOWS_FILE_READ_ATTRIBUTES,
            disposition=_WINDOWS_OPEN_EXISTING,
        )
        try:
            attributes = api.attributes(handle, host)
            _windows_reject_reparse(attributes, host)
            _windows_require_directory(attributes, host)
            _windows_assert_contained(api, handle, host, anchor)
            if expected_etag is not None and not _local_revision_matches(
                api.revision(handle, host), expected_etag
            ):
                raise ConflictError(f"source changed: {path.as_posix()}")
            quarantine_name = operation_name("rmdir")
            quarantine = ntpath.join(parent, quarantine_name)
            api.rename_handle(handle, parent_handle, quarantine_name, host)
            try:
                api.delete_handle(handle, quarantine)
            except BaseException:
                _windows_restore_claim(handle, parent_handle, name, quarantine)
                raise
        finally:
            api.close(handle)


def _windows_rename(root: Path | None, src: PathRef, dst: PathRef) -> None:
    api = _windows_api()
    with (
        _windows_locked_parent(root, src) as (
            src_parent,
            _src_parent_handle,
            src_name,
            src_anchor,
        ),
        _windows_locked_parent(root, dst) as (
            _dst_parent,
            dst_parent_handle,
            dst_name,
            _dst_anchor,
        ),
    ):
        src_host = ntpath.join(src_parent, src_name)
        handle = api.open(
            src_host,
            access=_WINDOWS_DELETE_ACCESS | _WINDOWS_FILE_READ_ATTRIBUTES,
            disposition=_WINDOWS_OPEN_EXISTING,
        )
        try:
            attributes = api.attributes(handle, src_host)
            if not attributes & _WINDOWS_FILE_ATTRIBUTE_REPARSE_POINT:
                _windows_assert_contained(api, handle, src_host, src_anchor)
            api.rename_handle(handle, dst_parent_handle, dst_name, src_host)
        finally:
            api.close(handle)


def _windows_kind_from_attributes(attributes: int) -> EntryKind:
    if attributes & _WINDOWS_FILE_ATTRIBUTE_REPARSE_POINT:
        return EntryKind.SYMLINK
    if attributes & _WINDOWS_FILE_ATTRIBUTE_DIRECTORY:
        return EntryKind.DIRECTORY
    return EntryKind.FILE


def _windows_atomic_publish_no_replace(
    root: Path | None,
    src: PathRef,
    dst: PathRef,
    expected_source_revision: str,
) -> str:
    api = _windows_api()
    with (
        _windows_locked_parent(root, src) as (
            src_parent,
            _src_parent_handle,
            src_name,
            src_anchor,
        ),
        _windows_locked_parent(root, dst) as (
            dst_parent,
            dst_parent_handle,
            dst_name,
            _dst_anchor,
        ),
    ):
        src_host = ntpath.join(src_parent, src_name)
        dst_host = ntpath.join(dst_parent, dst_name)
        handle = api.open(
            src_host,
            access=_WINDOWS_DELETE_ACCESS | _WINDOWS_FILE_READ_ATTRIBUTES,
            disposition=_WINDOWS_OPEN_EXISTING,
        )
        try:
            observed_revision = api.revision(handle, src_host)
            if not _local_revision_matches(observed_revision, expected_source_revision):
                raise ConflictError(f"stage changed: {src.as_posix()}")
            attributes = api.attributes(handle, src_host)
            kind = _windows_kind_from_attributes(attributes)
            _validate_atomic_publish_kind(kind, descriptor_relative=True)
            if not attributes & _WINDOWS_FILE_ATTRIBUTE_REPARSE_POINT:
                _windows_assert_contained(api, handle, src_host, src_anchor)
            api.rename_handle(handle, dst_parent_handle, dst_name, src_host)
            return api.revision(handle, dst_host)
        finally:
            api.close(handle)


def _windows_atomic_publish_directory_no_replace(
    root: Path | None,
    src: PathRef,
    dst: PathRef,
    expected_manifest: Sequence[StageManifestEntry],
) -> str:
    api = _windows_api()
    expected_by_path = {entry.relative_path: entry for entry in expected_manifest}
    root_expected = expected_by_path.get(PathRef(()))
    if (
        len(expected_by_path) != len(expected_manifest)
        or root_expected is None
        or root_expected.kind != EntryKind.DIRECTORY
    ):
        raise ConflictError(f"stage manifest changed: {src.as_posix()}")

    with (
        _windows_locked_parent(root, src) as (
            src_parent,
            _src_parent_handle,
            src_name,
            src_anchor,
        ),
        _windows_locked_parent(root, dst) as (
            dst_parent,
            dst_parent_handle,
            dst_name,
            _dst_anchor,
        ),
    ):
        src_host = ntpath.join(src_parent, src_name)
        dst_host = ntpath.join(dst_parent, dst_name)
        root_handle = api.open(
            src_host,
            access=(
                _WINDOWS_DELETE_ACCESS
                | _WINDOWS_FILE_LIST_DIRECTORY
                | _WINDOWS_FILE_READ_ATTRIBUTES
            ),
            disposition=_WINDOWS_OPEN_EXISTING,
        )
        child_handles: list[tuple[int, str, StageManifestEntry]] = []
        seen: set[PathRef] = set()
        try:
            _windows_validate_stage_tree(
                api,
                root_handle,
                src_host,
                PathRef(()),
                src_anchor,
                expected_by_path,
                seen,
                child_handles,
                src,
            )
            if seen != set(expected_by_path):
                raise ConflictError(f"stage manifest changed: {src.as_posix()}")
            for handle, host, expected in child_handles:
                _windows_validate_stage_entry(api, handle, host, expected, src_anchor, src)
            _windows_validate_stage_entry(
                api,
                root_handle,
                src_host,
                root_expected,
                src_anchor,
                src,
            )
            api.rename_handle(root_handle, dst_parent_handle, dst_name, src_host)
            return api.revision(root_handle, dst_host)
        finally:
            for handle, _host, _expected in reversed(child_handles):
                api.close(handle)
            api.close(root_handle)


def _windows_validate_stage_tree(
    api: _WindowsAPI,
    handle: int,
    host: str,
    relative: PathRef,
    anchor: str,
    expected_by_path: dict[PathRef, StageManifestEntry],
    seen: set[PathRef],
    retained_handles: list[tuple[int, str, StageManifestEntry]],
    stage: PathRef,
) -> None:
    expected = expected_by_path.get(relative)
    if expected is None or relative in seen:
        raise ConflictError(f"stage manifest changed: {stage.as_posix()}")
    _windows_validate_stage_entry(api, handle, host, expected, anchor, stage)
    kind = expected.kind
    seen.add(relative)

    if kind != EntryKind.DIRECTORY:
        return
    try:
        children = sorted(Path(host).iterdir(), key=lambda entry: entry.name)
    except (FileNotFoundError, NotADirectoryError, PermissionError) as exc:
        raise ConflictError(f"stage manifest changed: {stage.as_posix()}") from exc
    for child in children:
        child_host = str(child)
        try:
            child_handle = api.open(
                child_host,
                access=_WINDOWS_FILE_READ_ATTRIBUTES,
                disposition=_WINDOWS_OPEN_EXISTING,
            )
        except (FileNotFoundError, PermissionError) as exc:
            raise ConflictError(f"stage manifest changed: {stage.as_posix()}") from exc
        child_expected = expected_by_path.get(relative.join(child.name))
        if child_expected is None:
            api.close(child_handle)
            raise ConflictError(f"stage manifest changed: {stage.as_posix()}")
        retained_handles.append((child_handle, child_host, child_expected))
        _windows_validate_stage_tree(
            api,
            child_handle,
            child_host,
            relative.join(child.name),
            anchor,
            expected_by_path,
            seen,
            retained_handles,
            stage,
        )


def _windows_validate_stage_entry(
    api: _WindowsAPI,
    handle: int,
    host: str,
    expected: StageManifestEntry,
    anchor: str,
    stage: PathRef,
) -> None:
    attributes = api.attributes(handle, host)
    kind = _windows_kind_from_attributes(attributes)
    observed = StageManifestEntry(expected.relative_path, kind, api.revision(handle, host))
    if observed != expected:
        raise ConflictError(f"stage manifest changed: {stage.as_posix()}")
    if kind != EntryKind.SYMLINK:
        _windows_assert_contained(api, handle, host, anchor)


async def _stat_entry(host: AnyioPath) -> FileEntry:
    """Build a FileEntry from a host path (symlink-aware)."""
    lstat = await host.lstat()
    return _entry_from_stat(host.name, lstat)


def _entry_from_stat(
    name: str,
    lstat: os.stat_result,
    *,
    etag: str | None = None,
) -> FileEntry:
    mode = lstat.st_mode
    windows_attributes = getattr(lstat, "st_file_attributes", 0)
    if stat.S_ISLNK(mode) or windows_attributes & _WINDOWS_FILE_ATTRIBUTE_REPARSE_POINT:
        kind = EntryKind.SYMLINK
        size = lstat.st_size
    elif stat.S_ISDIR(mode):
        kind = EntryKind.DIRECTORY
        size = None
    else:
        kind = EntryKind.FILE
        size = lstat.st_size
    return FileEntry(
        name=name,
        kind=kind,
        size=size,
        modified=datetime.fromtimestamp(lstat.st_mtime, tz=UTC),
        etag=etag if etag is not None else _local_etag(lstat),
    )


def _local_etag(value: os.stat_result) -> str:
    """Opaque local revision token used to guard move-source deletion."""
    return ":".join(
        str(part)
        for part in (
            value.st_dev,
            value.st_ino,
            value.st_size,
            value.st_mtime_ns,
            value.st_ctime_ns,
        )
    )


def _local_stage_identity_token(revision: str) -> str:
    parts = revision.split(":")
    if parts[0] == "windows" and len(parts) >= 3:
        identity = ":".join(parts[:3])
    elif len(parts) >= 2:
        identity = ":".join(parts[:2])
    else:  # pragma: no cover - LocalFS creates every revision token itself
        raise ProviderError("invalid local revision token")
    return _STAGE_IDENTITY_PREFIX + identity


def _local_revision_matches(observed: str, expected: str) -> bool:
    if expected.startswith(_STAGE_IDENTITY_PREFIX):
        return _local_stage_identity_token(observed) == expected
    return observed == expected


def _validate_atomic_publish_kind(
    kind: EntryKind,
    *,
    descriptor_relative: bool,
) -> None:
    if kind == EntryKind.DIRECTORY and not _supports_atomic_directory_publish(
        descriptor_relative=descriptor_relative
    ):
        raise ProviderError("this platform lacks atomic no-replace directory publication")


def _validate_publish_source(
    observed: os.stat_result,
    expected_revision: str,
    path: PathRef,
    *,
    descriptor_relative: bool,
) -> None:
    if not _local_revision_matches(_local_etag(observed), expected_revision):
        raise ConflictError(f"stage changed: {path.as_posix()}")
    if stat.S_ISLNK(observed.st_mode):
        kind = EntryKind.SYMLINK
    elif stat.S_ISDIR(observed.st_mode):
        kind = EntryKind.DIRECTORY
    else:
        kind = EntryKind.FILE
    _validate_atomic_publish_kind(kind, descriptor_relative=descriptor_relative)


def _local_stable_identity(value: os.stat_result) -> tuple[int, int, int, int]:
    """Fields that remain stable when the same entry is renamed."""
    return (value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns)


class _LocalPreviewSession:
    """Own a descriptor until serialized worker I/O and close have drained."""

    def __init__(
        self,
        fd: int,
        snapshot: ReadSnapshot,
        budget: PreviewBudget,
        current: Callable[[], os.stat_result],
        filename: str,
    ) -> None:
        self.snapshot = snapshot
        self._fd, self._budget, self._current, self._filename = fd, budget, current, filename
        self._lock = asyncio.Lock()
        self._pending: set[asyncio.Task[Any]] = set()
        self._closed = False
        self._closing: asyncio.Task[None] | None = None

    def _check(self) -> None:
        if self._closed:
            raise ValueError("preview session is closed")
        self._budget.check()

    async def _run(self, kind: PreviewRequestKind, length: int, work: Callable[[], Any]) -> Any:
        self._check()

        async def owned() -> Any:
            async with self._lock:
                self._check()
                self._budget.charge_request(kind=kind, length=length)
                try:
                    result = await anyio.to_thread.run_sync(work)
                except OSError as exc:
                    raise _map_os_error(exc, self._filename) from exc
                self._budget.check()
                return result

        task = asyncio.create_task(owned())
        self._pending.add(task)

        def drained(done: asyncio.Task[Any]) -> None:
            self._pending.discard(done)
            if not done.cancelled():
                done.exception()

        task.add_done_callback(drained)
        return await asyncio.shield(task)

    async def read_range(self, offset: int, length: int) -> bytes:
        self._check()
        if offset < 0 or length < 0 or offset + length > self.snapshot.size:
            raise ValueError("preview range outside snapshot")
        if length == 0:
            return b""

        def read() -> bytes:
            if _local_etag(os.fstat(self._fd)) != self.snapshot.revision:
                raise PreviewSourceChangedError("Preview cancelled: source changed")
            os.lseek(self._fd, offset, os.SEEK_SET)
            data = os.read(self._fd, length)
            if _local_etag(os.fstat(self._fd)) != self.snapshot.revision or len(data) != length:
                raise PreviewSourceChangedError("Preview cancelled: source changed")
            return data

        return cast(bytes, await self._run(PreviewRequestKind.RANGE, length, read))

    async def validate(self) -> None:
        def validate() -> None:
            try:
                current = self._current()
            except FileNotFoundError as exc:
                raise PreviewSourceChangedError("Preview cancelled: source changed") from exc
            if (
                _local_etag(os.fstat(self._fd)) != self.snapshot.revision
                or _local_etag(current) != self.snapshot.revision
            ):
                raise PreviewSourceChangedError("Preview cancelled: source changed")

        await self._run(PreviewRequestKind.VALIDATE, 0, validate)

    async def aclose(self) -> None:
        if self._closing is None:
            self._closed = True

            async def close() -> None:
                if self._pending:
                    await asyncio.gather(*self._pending, return_exceptions=True)
                await anyio.to_thread.run_sync(os.close, self._fd)

            self._closing = asyncio.create_task(close())
        await asyncio.shield(self._closing)


class _FdClaim:
    """Race-free ownership hand-off for a descriptor opened on a worker thread.

    ``anyio.to_thread.run_sync`` defaults to ``abandon_on_cancel=False``, but
    that shield is an *anyio* cancel scope and does not stop the raw
    ``asyncio.Task.cancel()`` a Textual worker issues. Measured ordering on the
    pinned runtime: the awaiting coroutine raises ``CancelledError`` and unwinds
    **before** the worker thread returns, so neither ``fd = await run_sync(...)``
    nor a plain list filled from the thread has the descriptor in hand by the
    time the caller's ``finally`` runs.

    This claim closes the gap from whichever side loses the race. If the caller
    abandons first, the thread closes the descriptor the moment it is produced;
    if the thread deposits first, ``abandon`` closes it. The lock makes the two
    orderings mutually exclusive, so the descriptor is closed exactly once.

    Both exclusive streaming groups -- ``quick-look-preview`` and the transfer
    copy group -- cancel in-flight reads as a matter of course, so without this
    a session leaks one descriptor per interrupted read until it hits
    ``RLIMIT_NOFILE``.
    """

    __slots__ = ("_abandoned", "_fd", "_lock")

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._fd: int | None = None
        self._abandoned = False

    def open_with(self, opener: Callable[[], int]) -> int:
        """Run ``opener`` on the worker thread and take ownership of the result."""
        fd = opener()
        with self._lock:
            if self._abandoned:
                with suppress(OSError):
                    os.close(fd)
                raise _AbandonedOpen
            self._fd = fd
        return fd

    def release(self) -> None:
        """Hand ownership to the caller; ``abandon`` becomes a no-op."""
        with self._lock:
            self._fd = None
            self._abandoned = True

    def abandon(self) -> None:
        """Close the descriptor now, or mark it to be closed on arrival."""
        with self._lock:
            self._abandoned = True
            fd, self._fd = self._fd, None
        if fd is not None:
            with suppress(OSError):
                os.close(fd)


class _AbandonedOpen(Exception):
    """Raised on the worker thread when the caller cancelled before hand-off."""


@asynccontextmanager
async def _owned_async_file(
    claim: _FdClaim, fd: int, mode: Literal["rb", "wb"]
) -> AsyncIterator[AsyncBufferedIOBase]:
    """Transfer a claimed descriptor without an asynchronous ownership gap."""
    # Wrapping an existing descriptor does no path lookup. Transfer ownership
    # before any await, including when the executor has no available worker.
    file = os.fdopen(fd, mode, closefd=True)
    claim.release()
    try:
        yield wrap(file)
    finally:
        # Close may wait for an in-flight read/write or flush buffered bytes.
        # Keep it off the loop and drain it through repeated cancellation.
        close = asyncio.get_running_loop().run_in_executor(None, file.close)
        cancelled = False
        while not close.done():
            try:
                await asyncio.shield(close)
            except asyncio.CancelledError:
                cancelled = True
        close.result()
        if cancelled:
            raise asyncio.CancelledError


def _supports_secure_dir_fd() -> bool:
    required = {os.open, os.stat, os.unlink, os.rename, os.mkdir, os.rmdir}
    return (
        os.name != "nt"
        and hasattr(os, "O_NOFOLLOW")
        and hasattr(os, "O_DIRECTORY")
        and required.issubset(os.supports_dir_fd)
        and os.listdir in os.supports_fd
    )


def _require_secure_dir_fd() -> None:
    if not _supports_secure_dir_fd():
        raise ProviderError(
            "rooted LocalFS requires secure relative filesystem operations on this platform"
        )


def _validate_relative(path: PathRef) -> None:
    # A backslash separates path components only on Windows; on POSIX it is an ordinary name
    # character, so refusing it here broke uploads and listings of such names.
    separators = ("/", "\\") if _WINDOWS else ("/",)
    if any(
        segment in {"", ".", ".."} or any(sep in segment for sep in separators)
        for segment in path.segments
    ):
        raise ProviderError(f"path {path.as_posix()!r} contains an unsafe segment")


def _open_nofollow(path: str, flags: int, *, dir_fd: int | None = None, mode: int = 0o666) -> int:
    nofollow = getattr(os, "O_NOFOLLOW", None)
    if nofollow is None:
        raise ProviderError("this platform does not support secure no-follow file opens")
    if dir_fd is not None and os.open not in os.supports_dir_fd:
        raise ProviderError("this platform does not support secure relative filesystem operations")
    return os.open(path, flags | nofollow, mode, dir_fd=dir_fd)


def _open_root(root: Path) -> int:
    _require_secure_dir_fd()
    return _open_nofollow(str(root), os.O_RDONLY | _O_DIRECTORY)


@contextmanager
def _rooted_parent(root: Path, path: PathRef) -> Iterator[tuple[int, str]]:
    _require_secure_dir_fd()
    _validate_relative(path)
    if path.is_root:
        raise ProviderError("the provider root has no parent entry")
    current = _open_root(root)
    try:
        for segment in path.segments[:-1]:
            following = _open_nofollow(
                segment,
                os.O_RDONLY | _O_DIRECTORY,
                dir_fd=current,
            )
            os.close(current)
            current = following
        yield current, path.name
    finally:
        os.close(current)


def _open_rooted_directory(root: Path, path: PathRef) -> int:
    _require_secure_dir_fd()
    _validate_relative(path)
    current = _open_root(root)
    try:
        for segment in path.segments:
            following = _open_nofollow(
                segment,
                os.O_RDONLY | _O_DIRECTORY,
                dir_fd=current,
            )
            os.close(current)
            current = following
        return current
    except BaseException:
        os.close(current)
        raise


def _rooted_open(root: Path, path: PathRef, flags: int, mode: int = 0o666) -> int:
    with _rooted_parent(root, path) as (parent_fd, name):
        return _open_nofollow(name, flags, dir_fd=parent_fd, mode=mode)


def _rooted_lstat(root: Path, path: PathRef) -> os.stat_result:
    if path.is_root:
        fd = _open_root(root)
        try:
            return os.fstat(fd)
        finally:
            os.close(fd)
    with _rooted_parent(root, path) as (parent_fd, name):
        return os.stat(name, dir_fd=parent_fd, follow_symlinks=False)


def _rooted_list(root: Path, path: PathRef) -> list[tuple[str, os.stat_result]]:
    directory_fd = _open_rooted_directory(root, path)
    try:
        rows: list[tuple[str, os.stat_result]] = []
        with os.scandir(directory_fd) as children:
            for child in children:
                try:
                    value = child.stat(follow_symlinks=False)
                except FileNotFoundError:
                    continue
                if len(rows) >= _MAX_LISTING_ENTRIES:
                    raise ProviderError(
                        f"local directory listing exceeded the listing safety limit "
                        f"of {_MAX_LISTING_ENTRIES} entries"
                    )
                rows.append((child.name, value))
        return rows
    finally:
        os.close(directory_fd)


def _rooted_mkdir(root: Path, path: PathRef) -> None:
    _require_secure_dir_fd()
    _validate_relative(path)
    current = _open_root(root)
    try:
        for segment in path.segments:
            with suppress(FileExistsError):
                os.mkdir(segment, dir_fd=current)
            following = _open_nofollow(
                segment,
                os.O_RDONLY | _O_DIRECTORY,
                dir_fd=current,
            )
            os.close(current)
            current = following
    finally:
        os.close(current)


def _claim_mode(private: bool) -> int:
    # The umask reduces 0o777, as for mkdir. The mode is set at creation, never by a later
    # chmod: the ownership revision includes st_ctime_ns.
    return 0o700 if private else 0o777


def _rooted_claim_directory(root: Path, path: PathRef, private: bool = True) -> str:
    with _rooted_parent(root, path) as (parent_fd, name):
        os.mkdir(name, mode=_claim_mode(private), dir_fd=parent_fd)
        created = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        return _local_etag(created)


# A file system without a no-replace rename (NFS, 9p as in WSL2 /mnt/c, ecryptfs, FUSE without
# rename2) or an old kernel answers renameat2/renamex_np with one of these at run time.
_NO_REPLACE_RENAME_UNSUPPORTED = frozenset(
    {errno.EINVAL, errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS}
)


def _no_replace_folder_rename_unsupported(dst: str) -> ProviderError:
    return ProviderError(
        f"this file system cannot rename a folder without the risk of replacing one: {dst}"
    )


def _link_and_unlink_at(src_fd: int, src: str, dst_fd: int, dst: str) -> None:
    # A hard link refuses an existing destination, so a file still never replaces one.
    os.link(
        src,
        dst,
        src_dir_fd=src_fd,
        dst_dir_fd=dst_fd,
        follow_symlinks=False,
    )
    os.unlink(src, dir_fd=src_fd)


def _rename_folder_to_fresh_name(
    src: str, dst: str, *, src_fd: int | None = None, dst_fd: int | None = None
) -> None:
    # Only for a claim: a fresh random operation name cannot name an existing user folder,
    # so this plain rename cannot replace one. A name that exists anyway is refused.
    try:
        os.stat(dst, dir_fd=dst_fd, follow_symlinks=False)
    except FileNotFoundError:
        os.rename(src, dst, src_dir_fd=src_fd, dst_dir_fd=dst_fd)
        return
    raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), dst)


def _rename_no_replace_at(
    src_fd: int, src: str, dst_fd: int, dst: str, *, fresh_destination: bool = False
) -> None:
    """Atomically rename entries relative to already validated directories.

    ``fresh_destination`` marks ``dst`` as a fresh ``operation_name``, so a folder can still
    be claimed where the file system has no no-replace rename.
    """
    libc = ctypes.CDLL(None, use_errno=True)
    src_bytes = os.fsencode(src)
    dst_bytes = os.fsencode(dst)
    if hasattr(libc, "renameatx_np"):
        result = libc.renameatx_np(
            src_fd,
            src_bytes,
            dst_fd,
            dst_bytes,
            0x00000004,
        )  # RENAME_EXCL
    elif hasattr(libc, "renameat2"):
        result = libc.renameat2(
            src_fd,
            src_bytes,
            dst_fd,
            dst_bytes,
            0x1,
        )  # RENAME_NOREPLACE
    else:
        source = os.stat(src, dir_fd=src_fd, follow_symlinks=False)
        if not stat.S_ISDIR(source.st_mode):
            _link_and_unlink_at(src_fd, src, dst_fd, dst)
        elif fresh_destination:
            _rename_folder_to_fresh_name(src, dst, src_fd=src_fd, dst_fd=dst_fd)
        else:
            raise ProviderError("this platform lacks atomic no-replace directory rename support")
        return
    if result != 0:
        code = ctypes.get_errno()
        if code not in _NO_REPLACE_RENAME_UNSUPPORTED:
            raise OSError(code, os.strerror(code), dst)
        source = os.stat(src, dir_fd=src_fd, follow_symlinks=False)
        if not stat.S_ISDIR(source.st_mode):
            _link_and_unlink_at(src_fd, src, dst_fd, dst)
        elif fresh_destination:
            _rename_folder_to_fresh_name(src, dst, src_fd=src_fd, dst_fd=dst_fd)
        else:
            raise _no_replace_folder_rename_unsupported(dst) from OSError(
                code, os.strerror(code), dst
            )


def _require_removable_tree_at(parent_fd: int, name: str, value: os.stat_result) -> None:
    """Refuse a recursive delete before removing anything if a directory cannot be emptied."""
    if _WINDOWS or not stat.S_ISDIR(value.st_mode) or stat.S_ISLNK(value.st_mode):
        return
    if not os.access(name, os.W_OK | os.X_OK, dir_fd=parent_fd, follow_symlinks=False):
        raise PermissionError(errno.EACCES, "directory is not writable and searchable", name)
    directory_fd = _open_nofollow(
        name,
        os.O_RDONLY | _O_DIRECTORY,
        dir_fd=parent_fd,
    )
    try:
        for child in os.listdir(directory_fd):  # noqa: PTH208 - descriptor-relative API
            child_stat = os.stat(child, dir_fd=directory_fd, follow_symlinks=False)
            _require_removable_tree_at(directory_fd, child, child_stat)
    finally:
        os.close(directory_fd)


def _require_removable_tree(root: str) -> None:
    """Unrooted counterpart of ``_require_removable_tree_at`` for ``shutil.rmtree``."""
    if _WINDOWS:
        return

    def unreadable(error: OSError) -> None:
        raise error

    for dirpath, _dirnames, _filenames in os.walk(root, onerror=unreadable):
        if not os.access(dirpath, os.W_OK | os.X_OK):
            raise PermissionError(errno.EACCES, "directory is not writable and searchable", dirpath)


def _remove_tree_at(parent_fd: int, name: str, value: os.stat_result) -> None:
    if not stat.S_ISDIR(value.st_mode) or stat.S_ISLNK(value.st_mode):
        os.unlink(name, dir_fd=parent_fd)
        return
    directory_fd = _open_nofollow(
        name,
        os.O_RDONLY | _O_DIRECTORY,
        dir_fd=parent_fd,
    )
    try:
        for child in os.listdir(directory_fd):  # noqa: PTH208 - descriptor-relative API
            child_stat = os.stat(child, dir_fd=directory_fd, follow_symlinks=False)
            _remove_tree_at(directory_fd, child, child_stat)
    finally:
        os.close(directory_fd)
    os.rmdir(name, dir_fd=parent_fd)


def _restore_claim(parent_fd: int, quarantine: str, original: str) -> None:
    try:
        _rename_no_replace_at(parent_fd, quarantine, parent_fd, original)
    except (OSError, ProviderError) as restore_exc:
        raise ProviderError(
            "filesystem mutation failed and the claimed entry could not be restored from "
            f"{quarantine}: {restore_exc}"
        ) from restore_exc


def _rooted_delete(
    root: Path,
    path: PathRef,
    expected_etag: str | None,
) -> None:
    with _rooted_parent(root, path) as (parent_fd, name):
        observed = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        if expected_etag is not None and not _local_revision_matches(
            _local_etag(observed), expected_etag
        ):
            raise ConflictError(f"source changed: {path.as_posix()}")
        quarantine = operation_name("delete")
        _rename_no_replace_at(parent_fd, name, parent_fd, quarantine, fresh_destination=True)
        try:
            claimed = os.stat(quarantine, dir_fd=parent_fd, follow_symlinks=False)
            if _local_stable_identity(claimed) != _local_stable_identity(observed):
                raise ConflictError(f"source changed: {path.as_posix()}")
            _require_removable_tree_at(parent_fd, quarantine, claimed)
            _remove_tree_at(parent_fd, quarantine, claimed)
        except BaseException:
            _restore_claim(parent_fd, quarantine, name)
            raise


def _rooted_delete_empty_directory(
    root: Path, path: PathRef, expected_etag: str | None = None
) -> None:
    with _rooted_parent(root, path) as (parent_fd, name):
        observed = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        if expected_etag is not None and not _local_revision_matches(
            _local_etag(observed), expected_etag
        ):
            raise ConflictError(f"source changed: {path.as_posix()}")
        _require_claimable_empty_directory_at(parent_fd, name, observed)
        quarantine = operation_name("rmdir")
        _rename_no_replace_at(parent_fd, name, parent_fd, quarantine, fresh_destination=True)
        try:
            claimed = os.stat(quarantine, dir_fd=parent_fd, follow_symlinks=False)
            if _local_stable_identity(claimed) != _local_stable_identity(observed):
                raise ConflictError(f"source changed: {path.as_posix()}")
            os.rmdir(quarantine, dir_fd=parent_fd)
        except BaseException:
            _restore_claim(parent_fd, quarantine, name)
            raise


def _rooted_rename(root: Path, src: PathRef, dst: PathRef) -> None:
    with (
        _rooted_parent(root, src) as (src_fd, src_name),
        _rooted_parent(root, dst) as (dst_fd, dst_name),
    ):
        _rename_no_replace_at(src_fd, src_name, dst_fd, dst_name)


def _rooted_atomic_publish_no_replace(
    root: Path,
    src: PathRef,
    dst: PathRef,
    expected_source_revision: str,
) -> str:
    with (
        _rooted_parent(root, src) as (src_fd, src_name),
        _rooted_parent(root, dst) as (dst_fd, dst_name),
    ):
        observed = os.stat(src_name, dir_fd=src_fd, follow_symlinks=False)
        _validate_publish_source(
            observed,
            expected_source_revision,
            src,
            descriptor_relative=True,
        )
        _rename_no_replace_at(src_fd, src_name, dst_fd, dst_name)
        fsync_directory_descriptor(dst_fd)
        published = os.stat(dst_name, dir_fd=dst_fd, follow_symlinks=False)
        return _local_etag(published)


def _kind_from_stat(value: os.stat_result) -> EntryKind:
    if stat.S_ISLNK(value.st_mode):
        return EntryKind.SYMLINK
    if stat.S_ISDIR(value.st_mode):
        return EntryKind.DIRECTORY
    return EntryKind.FILE


def _rooted_stage_manifest(
    parent_fd: int,
    name: str,
    relative: PathRef | None = None,
) -> tuple[StageManifestEntry, ...]:
    relative = PathRef(()) if relative is None else relative
    observed = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    kind = _kind_from_stat(observed)
    result = [StageManifestEntry(relative, kind, _local_etag(observed))]
    if kind != EntryKind.DIRECTORY:
        return tuple(result)
    directory_fd = _open_nofollow(
        name,
        os.O_RDONLY | _O_DIRECTORY,
        dir_fd=parent_fd,
    )
    try:
        for child in sorted(os.listdir(directory_fd)):  # noqa: PTH208
            result.extend(
                _rooted_stage_manifest(
                    directory_fd,
                    child,
                    relative.join(child),
                )
            )
    finally:
        os.close(directory_fd)
    return tuple(result)


def _unrooted_stage_manifest(
    path: Path,
    relative: PathRef | None = None,
) -> tuple[StageManifestEntry, ...]:
    relative = PathRef(()) if relative is None else relative
    observed = path.lstat()
    kind = _kind_from_stat(observed)
    result = [StageManifestEntry(relative, kind, _local_etag(observed))]
    if kind == EntryKind.DIRECTORY:
        for child in sorted(path.iterdir(), key=lambda item: item.name):
            result.extend(_unrooted_stage_manifest(child, relative.join(child.name)))
    return tuple(result)


def _validate_stage_manifest(
    observed: tuple[StageManifestEntry, ...],
    expected: tuple[StageManifestEntry, ...],
    path: PathRef,
) -> None:
    if set(observed) != set(expected):
        raise ProviderError(f"stage manifest changed: {path.as_posix()}")


def _rooted_atomic_publish_directory_no_replace(
    root: Path,
    src: PathRef,
    dst: PathRef,
    expected_manifest: tuple[StageManifestEntry, ...],
) -> str:
    with (
        _rooted_parent(root, src) as (src_fd, src_name),
        _rooted_parent(root, dst) as (dst_fd, dst_name),
    ):
        # POSIX has no revision-conditioned rename. CrossFs places this entry in
        # an exclusive 0700 container; this synchronous descriptor operation
        # validates that private tree and performs the atomic no-replace rename.
        observed = _rooted_stage_manifest(src_fd, src_name)
        _validate_stage_manifest(observed, expected_manifest, src)
        _rooted_sync_stage_directories(src_fd, src_name)
        _rename_no_replace_at(src_fd, src_name, dst_fd, dst_name)
        fsync_directory_descriptor(dst_fd)
        published = os.stat(dst_name, dir_fd=dst_fd, follow_symlinks=False)
        return _local_etag(published)


def _rooted_sync_stage_directories(parent_fd: int, name: str) -> None:
    """Flush every folder of a staged tree, so the entries of its files survive a crash.

    The files themselves were flushed when they were written.
    """
    directory_fd = _open_nofollow(name, os.O_RDONLY | _O_DIRECTORY, dir_fd=parent_fd)
    try:
        for child in os.listdir(directory_fd):  # noqa: PTH208 - descriptor-relative API
            if stat.S_ISDIR(os.stat(child, dir_fd=directory_fd, follow_symlinks=False).st_mode):
                _rooted_sync_stage_directories(directory_fd, child)
        # The publish's full flush of the destination folder makes this durable.
        fsync_directory_descriptor(directory_fd, full=False)
    finally:
        os.close(directory_fd)


def _sync_parent_directory(path: str) -> None:
    """Flush the folder that holds ``path`` after a rename into it; best effort."""
    try:
        parent_fd = os.open(Path(path).parent, os.O_RDONLY | _O_DIRECTORY)
    except OSError:
        return
    try:
        fsync_directory_descriptor(parent_fd)
    finally:
        os.close(parent_fd)


def _unrooted_sync_stage_directories(path: Path) -> None:
    """Unrooted counterpart of ``_rooted_sync_stage_directories``."""
    for child in path.iterdir():
        if child.is_dir() and not child.is_symlink():
            _unrooted_sync_stage_directories(child)
    try:
        directory_fd = os.open(path, os.O_RDONLY | _O_DIRECTORY)
    except OSError:
        return
    try:
        fsync_directory_descriptor(directory_fd, full=False)
    finally:
        os.close(directory_fd)


def _unrooted_claim_directory(path: str, private: bool = True) -> str:
    host = Path(path)
    host.mkdir(mode=_claim_mode(private))
    created = host.lstat()
    return _local_etag(created)


def _unrooted_atomic_publish_no_replace(
    src: str,
    dst: str,
    expected_source_revision: str,
) -> str:
    observed = os.lstat(src)
    _validate_publish_source(
        observed,
        expected_source_revision,
        PathRef.from_posix(src),
        descriptor_relative=False,
    )
    _rename_no_replace(src, dst)
    _sync_parent_directory(dst)
    return _local_etag(os.lstat(dst))


def _unrooted_atomic_publish_directory_no_replace(
    src: str,
    dst: str,
    expected_manifest: tuple[StageManifestEntry, ...],
) -> str:
    source = Path(src)
    observed = _unrooted_stage_manifest(source)
    _validate_stage_manifest(observed, expected_manifest, PathRef.from_posix(src))
    _unrooted_sync_stage_directories(source)
    _rename_no_replace(src, dst)
    _sync_parent_directory(dst)
    return _local_etag(os.lstat(dst))


def _rename_no_replace(src: str, dst: str, *, fresh_destination: bool = False) -> None:
    """Atomically rename without replacing an existing destination.

    ``fresh_destination`` marks ``dst`` as a fresh ``operation_name``, so a folder can still
    be claimed where the file system has no no-replace rename.
    """
    if os.name == "nt":
        Path(src).rename(dst)
        return

    libc = ctypes.CDLL(None, use_errno=True)
    src_bytes = os.fsencode(src)
    dst_bytes = os.fsencode(dst)
    if hasattr(libc, "renamex_np"):
        result = libc.renamex_np(src_bytes, dst_bytes, 0x00000004)  # RENAME_EXCL
    elif hasattr(libc, "renameat2"):
        result = libc.renameat2(-100, src_bytes, -100, dst_bytes, 0x1)  # RENAME_NOREPLACE
    else:
        # File fallback remains atomic through link creation. Directory
        # support requires a platform rename-with-flags primitive.
        if not Path(src).is_dir():
            os.link(src, dst, follow_symlinks=False)
            Path(src).unlink()
            return
        if os.path.lexists(dst):
            raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), dst)
        Path(src).rename(dst)
        return
    if result != 0:
        code = ctypes.get_errno()
        if code not in _NO_REPLACE_RENAME_UNSUPPORTED:
            raise OSError(code, os.strerror(code), dst)
        if stat.S_ISDIR(os.lstat(src).st_mode):
            if fresh_destination:
                _rename_folder_to_fresh_name(src, dst)
                return
            raise _no_replace_folder_rename_unsupported(dst) from OSError(
                code, os.strerror(code), dst
            )
        # A hard link refuses an existing destination, so a file still never replaces one.
        os.link(src, dst, follow_symlinks=False)
        Path(src).unlink()


def restore_overwrite_backup(
    backup: Path, destination: Path
) -> Literal["restored", "kept", "gone", "refused"]:
    """Move an interrupted overwrite's backup back to its destination; never replace. POSIX.

    ``kept`` means the destination exists, so nothing moved. ``refused`` means the backup is
    not a regular file or folder.
    """
    try:
        observed = os.lstat(backup)
    except FileNotFoundError:
        return "gone"
    if not (stat.S_ISREG(observed.st_mode) or stat.S_ISDIR(observed.st_mode)):
        return "refused"
    if os.path.lexists(destination):
        return "kept"
    try:
        _rename_no_replace(str(backup), str(destination))
    except FileExistsError:
        return "kept"
    except FileNotFoundError:
        return "gone"
    _sync_parent_directory(str(destination))
    return "restored"


def _supports_atomic_directory_publish(*, descriptor_relative: bool) -> bool:
    if _WINDOWS:
        return True
    libc = ctypes.CDLL(None)
    if descriptor_relative:
        return hasattr(libc, "renameatx_np") or hasattr(libc, "renameat2")
    return hasattr(libc, "renamex_np") or hasattr(libc, "renameat2")


def _require_claimable_empty_directory(src: str) -> None:
    """Refuse what ``rmdir`` would refuse, while the folder still has its own name.

    On a file system without a no-replace rename, a claim that then fails cannot be restored by
    name, so the folder would stay hidden. ``rmdir`` needs an empty folder, and write and search
    access to its parent. Anything else (a symlink, a file) keeps the existing path.
    """
    if not stat.S_ISDIR(os.lstat(src).st_mode):
        return
    with os.scandir(src) as entries:
        if next(entries, None) is not None:
            raise OSError(errno.ENOTEMPTY, os.strerror(errno.ENOTEMPTY), src)
    if not os.access(Path(src).parent, os.W_OK | os.X_OK):
        raise PermissionError(errno.EACCES, "parent directory is not writable and searchable", src)


def _require_claimable_empty_directory_at(parent_fd: int, name: str, value: os.stat_result) -> None:
    """Descriptor-relative counterpart of ``_require_claimable_empty_directory``."""
    if not stat.S_ISDIR(value.st_mode):
        return
    directory_fd = _open_nofollow(name, os.O_RDONLY | _O_DIRECTORY, dir_fd=parent_fd)
    try:
        with os.scandir(directory_fd) as entries:
            if next(entries, None) is not None:
                raise OSError(errno.ENOTEMPTY, os.strerror(errno.ENOTEMPTY), name)
    finally:
        os.close(directory_fd)
    if not os.access(".", os.W_OK | os.X_OK, dir_fd=parent_fd):
        raise PermissionError(errno.EACCES, "parent directory is not writable and searchable", name)


def _claim_and_remove_empty_directory(
    src: str, quarantine: str, expected_etag: str | None = None
) -> None:
    """Atomically claim ``src`` and remove it only when it is empty.

    ``quarantine`` must be a fresh ``operation_name``. The checks that ``rmdir`` would fail on
    run before the claim, so a refused folder keeps its name.
    """
    _require_claimable_empty_directory(src)
    _rename_no_replace(src, quarantine, fresh_destination=True)
    try:
        if expected_etag is not None and not _local_revision_matches(
            _local_etag(os.lstat(quarantine)), expected_etag
        ):
            raise ConflictError(f"source changed: {src}")
        Path(quarantine).rmdir()
    except BaseException as exc:
        try:
            _rename_no_replace(quarantine, src)
        except (OSError, ProviderError) as restore_exc:
            raise ProviderError(
                "empty-directory deletion failed and the claimed directory could not be "
                f"restored from {quarantine}: {restore_exc}"
            ) from restore_exc
        raise exc


def _map_os_error(exc: OSError, target: str) -> ProviderError:
    """Fallback mapping for OSErrors not caught more specifically."""
    if exc.errno in {errno.ENOENT}:
        return NotFoundError(target)
    if exc.errno in {errno.EACCES, errno.EPERM}:
        return PermissionDeniedError(target)
    if exc.errno in {errno.EEXIST, errno.ENOTEMPTY, errno.EISDIR, errno.ENOTDIR}:
        return ConflictError(target)
    return ProviderError(f"{os.strerror(exc.errno or 0)}: {target}")


__all__ = ["LocalFS", "restore_overwrite_backup"]
