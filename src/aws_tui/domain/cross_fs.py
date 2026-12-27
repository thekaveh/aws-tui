"""Cross-provider stream copy/move.

A :class:`CrossFsCopy` reads from any :class:`FileSystemProvider` and
writes to any other (or the same) provider. The two roles are
symmetric: the same code path runs for local↔local, local↔s3, s3↔s3,
and any future pair.

Directory copies merge recursively into matching existing directories under
``ERROR``, ``SKIP`` and ``RENAME``. This includes existing S3 prefixes, with
the policy applied independently to each child. Matching directories recurse;
``SKIP`` does not skip them and ``RENAME`` does not rename them.

Creating an absent directory or replacing a whole tree requires transactional
publication. ``_require_directory_transaction`` checks the atomic publisher,
manifest validation, exclusive claims and directory revision capabilities.
:class:`LocalFS` supports them; :class:`S3FS` does not. An absent nested subtree
(even empty) therefore refuses an S3 merge during preflight, before any child
payload transfers. Metadata reads can still occur. A source directory blocked
by a destination file is skipped under ``SKIP``, conflicts under ``ERROR``,
and requires unsupported new-tree publication under ``RENAME``.

An existing-directory merge is not whole-tree atomic: later failures,
cancellation or races can leave earlier children published. Known ``ERROR``
conflicts and unsupported directory topology are checked before payload starts.
See ``docs/services/s3.md`` §5.

Conflict resolution is configurable per call:

- ``ERROR``: raise :class:`ConflictError` if a destination file exists.
- ``OVERWRITE``: overwrite a file, or replace a directory tree transactionally
  when the destination provider supports that operation.
- ``SKIP``: no-op if a destination file exists.
- ``RENAME``: append ``" (1)"``, ``" (2)"``, ... to a conflicting leaf name
  until a free slot is found.

``OVERWRITE`` replaces the complete destination tree when the provider can do
so atomically; it is not a per-child overwrite merge and is unsupported on S3.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any, Final, Literal, NoReturn

from aws_tui.domain._operation_names import operation_name
from aws_tui.domain.filesystem import (
    AtomicDirectoryPublisher,
    AtomicNoReplacePublisher,
    ConflictError,
    DirectoryRevisionCapturer,
    EntryKind,
    ExclusiveDirectoryClaimer,
    FileEntry,
    FileSystemProvider,
    MoveNamespaceResolver,
    MoveRevisionPreflight,
    NotFoundError,
    PathRef,
    PosixFileModeProvider,
    ProgressCallback,
    ProviderError,
    StageManifestEntry,
    TransferProgress,
    UnsupportedSourceError,
)
from aws_tui.domain.mutation_guard import ensure_mutation_allowed
from aws_tui.domain.task_outcome import report_abandoned_outcome

#: Maximum ``" (N)"`` suffixes the ``RENAME`` conflict resolver will try
#: before giving up. 1000 is plenty for any plausible user-driven copy
#: workflow and bounds the loop in pathological mass-collision cases.
_MAX_RENAME_ATTEMPTS: Final[int] = 1000
_MAX_RECURSIVE_ENTRIES: int = 10_000
_MAX_RECURSION_DEPTH: int = 128


@dataclass(slots=True)
class _TraversalBudget:
    entries: int = 0

    def enter(self, path: PathRef, *, depth: int) -> None:
        if depth > _MAX_RECURSION_DEPTH:
            raise ProviderError(f"recursive depth safety limit exceeded at {path.as_posix()}")
        self.entries += 1
        if self.entries > _MAX_RECURSIVE_ENTRIES:
            raise ProviderError(f"recursive entry safety limit exceeded at {path.as_posix()}")


@dataclass(frozen=True, slots=True)
class _DurableResult:
    cancelled: bool
    error: BaseException | None
    value: object | None = None


@dataclass(frozen=True, slots=True)
class _OwnedStage:
    path: PathRef
    revision: str
    kind: EntryKind
    container: PathRef | None = None
    container_revision: str | None = None
    manifest: tuple[StageManifestEntry, ...] = ()


async def _durably_run(
    operation: Coroutine[Any, Any, object],
) -> _DurableResult:
    """Drain a mutation/cleanup and retain caller cancellation plus failure."""
    task = asyncio.create_task(operation)
    current = asyncio.current_task()
    cancellation_count = current.cancelling() if current is not None else 0
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            current_count = current.cancelling() if current is not None else 0
            if current_count > cancellation_count:
                cancelled = True
                cancellation_count = current_count
        except BaseException:
            # The task finished with its own failure, which is read below. A
            # failure while the task is still pending came from outside it, such
            # as a KeyboardInterrupt, and must not be swallowed. The task is not
            # cancelled, since a mutation may be half applied: it runs on, and its
            # outcome is read when it finishes so no failure goes unretrieved.
            if not task.done():
                task.add_done_callback(report_abandoned_outcome)
                raise
    error: BaseException | None = None
    value: object | None = None
    if task.cancelled():
        error = asyncio.CancelledError()
    else:
        try:
            value = task.result()
        except BaseException as exc:
            error = exc
    return _DurableResult(cancelled=cancelled, error=error, value=value)


def _finish_durable(
    failure: BaseException | None,
    *,
    context: str,
    outcomes: list[_DurableResult],
    ignore_not_found: bool = False,
) -> None:
    """Compose original, cancellation, and drained failures consistently."""
    related = [
        outcome.error
        for outcome in outcomes
        if outcome.error is not None
        and outcome.error is not failure
        and not (ignore_not_found and isinstance(outcome.error, NotFoundError))
    ]
    outcome_cancellation = next(
        (
            outcome.error
            for outcome in outcomes
            if isinstance(outcome.error, asyncio.CancelledError)
        ),
        None,
    )
    cancelled = (
        isinstance(failure, asyncio.CancelledError)
        or outcome_cancellation is not None
        or any(outcome.cancelled for outcome in outcomes)
    )
    if cancelled:
        if isinstance(failure, asyncio.CancelledError):
            cancellation = failure
        elif isinstance(outcome_cancellation, asyncio.CancelledError):
            cancellation = outcome_cancellation
        else:
            cancellation = asyncio.CancelledError()
        related = [error for error in related if error is not cancellation]
        cancellation_details = (
            [failure] if failure is not None and failure is not cancellation else []
        ) + related
        for detail in cancellation_details:
            cancellation.add_note(f"{context}: {type(detail).__name__}: {detail}")
        cause = failure if failure is not None and failure is not cancellation else None
        if cause is None and related:
            cause = related[0]
        if cause is not None:
            raise cancellation from cause
        raise cancellation
    if related:
        reported = ([failure] if failure is not None else []) + related
        error_details = "; ".join(f"{type(error).__name__}: {error}" for error in reported)
        error = ProviderError(f"{context} failed: {error_details}")
        cause = failure or related[0]
        raise error from cause
    if failure is not None:
        raise failure.with_traceback(failure.__traceback__)


def _raise_durable(
    result: _DurableResult,
    *,
    context: str,
) -> NoReturn:
    _finish_durable(result.error, context=context, outcomes=[result])
    raise AssertionError("durable failure expected")


class ConflictResolution(StrEnum):
    ERROR = "error"
    OVERWRITE = "overwrite"
    SKIP = "skip"
    RENAME = "rename"


@dataclass(frozen=True, slots=True)
class OverwriteBackup:
    """Host paths of one overwrite, recorded before the original is moved aside.

    If the process dies before the overwrite ends, the original exists only at ``backup``,
    beside ``destination``, and the new content may be in ``stage``. A later start uses this
    record to put the original back; see ``domain.overwrite_recovery``.
    """

    destination: Path
    backup: Path
    stage: Path | None


BeforePublication = Callable[[PathRef, PathRef], Awaitable[None]]
BeforeBackup = Callable[[OverwriteBackup], Awaitable[None]]
FileProgressTransform = Callable[[PathRef, TransferProgress], TransferProgress]


class CrossFsCopy:
    """Streaming copy between two providers (possibly the same one).

    Optional ``before_publication`` awaits effective intent before staging,
    direct writes, and each conditional publication attempt. A failed hook
    refuses publication and drains any already-owned stage cleanup.
    ``file_progress_transform`` can aggregate logical bytes by source path;
    without it, existing per-file progress behavior is unchanged.
    Optional ``before_backup`` awaits a durable record of each overwrite's host
    paths before the original destination is moved aside; a failed hook refuses
    the overwrite. Providers without host paths keep nothing after a crash and
    are not recorded.
    """

    def __init__(
        self,
        *,
        source: FileSystemProvider,
        destination: FileSystemProvider,
        before_publication: BeforePublication | None = None,
        file_progress_transform: FileProgressTransform | None = None,
        before_backup: BeforeBackup | None = None,
    ) -> None:
        self._source = source
        self._destination = destination
        self._before_publication = before_publication
        self._file_progress_transform = file_progress_transform
        self._before_backup = before_backup

    async def _prepare_publication(
        self,
        source: PathRef,
        destination: PathRef,
        staged: _OwnedStage | None = None,
    ) -> None:
        if self._before_publication is None:
            return
        try:
            await self._before_publication(source, destination)
        except BaseException as error:
            if staged is None:
                raise
            cleanup = await self._cleanup_owned_stage(staged)
            _finish_durable(
                error, context="publication intent", outcomes=[cleanup], ignore_not_found=True
            )

    async def copy(
        self,
        src: PathRef,
        dst: PathRef,
        *,
        progress: ProgressCallback | None = None,
        on_conflict: ConflictResolution = ConflictResolution.ERROR,
    ) -> bool:
        """Copy ``src`` to ``dst``. Recurses if ``src`` is a directory.

        Notes
        -----
        - ``progress`` is forwarded to the destination's ``write_stream``
          for *each* file copied (not aggregated across a recursive
          subtree — that aggregation is the caller's responsibility).
        - ``on_conflict`` is consulted *before* opening the source stream
          so we don't waste bandwidth.
        """
        await ensure_mutation_allowed(self._destination)
        return await self._copy_entry(
            src,
            dst,
            progress=progress,
            on_conflict=on_conflict,
            budget=_TraversalBudget(),
            depth=0,
        )

    async def _copy_entry(
        self,
        src: PathRef,
        dst: PathRef,
        *,
        progress: ProgressCallback | None,
        on_conflict: ConflictResolution,
        budget: _TraversalBudget,
        depth: int,
    ) -> bool:
        budget.enter(src, depth=depth)
        src_entry = await self._source.stat(src)
        self._validate_same_storage_destination(src, dst, src_entry.kind)
        if src_entry.kind == EntryKind.DIRECTORY:
            return await self._copy_directory(
                src,
                dst,
                progress=progress,
                on_conflict=on_conflict,
                budget=budget,
                depth=depth,
            )

        if bool(getattr(self._destination, "atomic_write_replaces", False)):
            return await self._copy_file_atomically(
                src,
                dst,
                src_entry=src_entry,
                progress=progress,
                on_conflict=on_conflict,
            )

        publisher = self._require_publisher(EntryKind.FILE, dst)
        effective_dst = await self._resolve_conflict(dst, on_conflict)
        if effective_dst is None:
            return False
        destination_exists = await self._exists(effective_dst)
        await self._prepare_publication(src, effective_dst)
        staged = await self._write_unique_file_stage(
            publisher,
            src,
            effective_dst,
            total_size=src_entry.size,
            progress=progress,
        )
        return await self._publish_staged(
            src,
            publisher,
            staged,
            effective_dst,
            requested_destination=dst,
            destination_exists=destination_exists,
            on_conflict=on_conflict,
        )

    async def _copy_file_atomically(
        self,
        src: PathRef,
        dst: PathRef,
        *,
        src_entry: FileEntry,
        progress: ProgressCallback | None,
        on_conflict: ConflictResolution,
    ) -> bool:
        for _attempt in range(_MAX_RENAME_ATTEMPTS):
            effective_dst = await self._resolve_conflict(dst, on_conflict)
            if effective_dst is None:
                return False
            await self._prepare_publication(src, effective_dst)
            try:
                await self._copy_file(
                    src,
                    effective_dst,
                    total_size=src_entry.size,
                    progress=progress,
                    overwrite=on_conflict == ConflictResolution.OVERWRITE,
                )
            except UnsupportedSourceError:
                # A source the app refuses to copy (symlink, device node) is
                # permanent: no destination name makes it copyable. Letting it
                # fall into the RENAME arm below burned every rename attempt on
                # it and then reported "no available destination name", hiding
                # the real reason behind a destination-side error.
                raise
            except ConflictError:
                if on_conflict == ConflictResolution.RENAME:
                    continue
                if on_conflict == ConflictResolution.SKIP:
                    return False
                raise
            return True
        raise ConflictError(f"no available destination name for {dst.as_posix()}")

    async def _write_unique_file_stage(
        self,
        publisher: AtomicNoReplacePublisher,
        src: PathRef,
        destination: PathRef,
        *,
        total_size: int | None,
        progress: ProgressCallback | None,
    ) -> _OwnedStage:
        if not isinstance(self._destination, ExclusiveDirectoryClaimer) or not isinstance(
            self._destination, DirectoryRevisionCapturer
        ):
            raise ProviderError(
                "safe file publication requires an exclusive private stage container: "
                f"{destination.as_posix()}"
            )
        claimer = self._destination
        for _attempt in range(_MAX_RENAME_ATTEMPTS):
            container = self._operation_sibling(destination, "stage")
            claimed = await _durably_run(claimer.claim_directory(container))
            if isinstance(claimed.error, ConflictError) and not claimed.cancelled:
                continue
            if claimed.error is not None:
                _raise_durable(claimed, context="file stage container claim")
            if not isinstance(claimed.value, str) or not claimed.value:
                raise ProviderError(
                    f"file stage container has no ownership revision: {container.as_posix()}"
                )
            if claimed.cancelled:
                cleanup = await self._cleanup_empty_claim(container, claimed.value)
                _finish_durable(
                    None,
                    context="file stage container claim",
                    outcomes=[claimed, cleanup],
                    ignore_not_found=True,
                )
            await self._verify_stage_claim(publisher, container, claimed.value)
            staged = container.join("payload")
            claims: list[str] = []
            try:
                await self._copy_file(
                    src,
                    staged,
                    total_size=total_size,
                    progress=progress,
                    overwrite=False,
                    stage_claim=claims.append,
                )
            # No ``except ConflictError`` retry branch here. It assumed the
            # container was still pristine, but ``LocalFS.write_stream`` creates
            # ``container/payload`` before it consumes the source, and the source
            # raises its refusals on the first iteration -- so a ``ConflictError``
            # from the SOURCE (refusing a symlink or a FIFO) arrived with the
            # payload already present. ``_cleanup_empty_claim`` then failed on a
            # non-empty directory, turning a clean "refusing symlink" into
            # "file stage container cleanup failed: stage changed: /.<name>
            # .aws-tui-stage-<hex>" and leaving that directory behind for good.
            # The container name carries a uuid4, so the collision the retry
            # existed for cannot realistically occur.
            except BaseException as exc:
                await self._capture_file_stage(
                    publisher,
                    staged,
                    container=container,
                    container_revision=claimed.value,
                    written_revision=claims[-1] if claims else None,
                    failure=exc,
                )
                raise AssertionError("file stage failure should have been raised") from None
            return await self._capture_file_stage(
                publisher,
                staged,
                container=container,
                container_revision=claimed.value,
                written_revision=claims[-1] if claims else None,
            )
        raise ConflictError(f"no free staging path beside {destination.as_posix()}")

    async def _capture_file_stage(
        self,
        publisher: AtomicNoReplacePublisher,
        staged: PathRef,
        *,
        container: PathRef,
        container_revision: str,
        written_revision: str | None,
        failure: BaseException | None = None,
    ) -> _OwnedStage:
        assert isinstance(self._destination, DirectoryRevisionCapturer)
        verified = await _durably_run(
            self._destination.capture_directory_revision(container, container_revision)
        )
        captured = await _durably_run(publisher.capture_stage_revision(staged))
        if failure is None:
            failure = verified.error or captured.error
            if failure is None and (written_revision is None or captured.value != written_revision):
                failure = ConflictError(f"written stage changed: {staged.as_posix()}")
        owned = _OwnedStage(
            staged,
            written_revision or container_revision,
            EntryKind.FILE,
            container=container,
            container_revision=container_revision,
            manifest=(StageManifestEntry(PathRef(()), EntryKind.FILE, written_revision),)
            if written_revision is not None
            else (),
        )
        if failure is not None or captured.cancelled or verified.cancelled:
            cleanup = await self._cleanup_owned_stage(owned)
            _finish_durable(
                failure,
                context="file stage ownership capture",
                outcomes=[captured, verified, cleanup],
                ignore_not_found=True,
            )
            raise AssertionError("file stage capture should have failed")
        return owned

    async def _copy_file(
        self,
        src: PathRef,
        dst: PathRef,
        *,
        total_size: int | None,
        progress: ProgressCallback | None,
        overwrite: bool,
        stage_claim: Callable[[str], None] | None = None,
    ) -> None:
        ownership: dict[str, Any] = {} if stage_claim is None else {"stage_claim": stage_claim}
        if isinstance(self._source, PosixFileModeProvider) and isinstance(
            self._destination, PosixFileModeProvider
        ):
            # Read before the destination file is created, so a missing source fails first.
            file_mode = await self._source.posix_file_mode(src)
            if file_mode is not None:
                ownership["file_mode"] = file_mode
        stream = await self._source.read_stream(src)
        if progress is not None and self._file_progress_transform is not None:
            original_progress = progress

            def transformed(value: TransferProgress) -> None:
                assert self._file_progress_transform is not None
                original_progress(self._file_progress_transform(src, value))

            progress = transformed
        failure: BaseException | None = None
        try:
            await self._destination.write_stream(
                dst,
                stream,
                total_size=total_size,
                progress=progress,
                overwrite=overwrite,
                **ownership,
            )
        except BaseException as exc:
            failure = exc

        outcomes: list[_DurableResult] = []
        aclose = getattr(stream, "aclose", None)
        if callable(aclose):
            outcomes.append(await _durably_run(aclose()))
        _finish_durable(
            failure,
            context="file stream cleanup",
            outcomes=outcomes,
        )

    async def _publish_staged(
        self,
        source: PathRef,
        publisher: AtomicNoReplacePublisher,
        staged: _OwnedStage,
        destination: PathRef,
        *,
        requested_destination: PathRef,
        destination_exists: bool,
        on_conflict: ConflictResolution,
    ) -> bool:
        try:
            return await self._publish_owned_stage(
                source,
                publisher,
                staged,
                destination,
                requested_destination=requested_destination,
                destination_exists=destination_exists,
                on_conflict=on_conflict,
            )
        except BaseException as failure:
            # Retry inspection can fail or be cancelled before another publish.
            # Keep the stage owned across that entire interval, including
            # overwrite setup. Cleanup only removes matching manifest entries.
            cleanup = await self._cleanup_owned_stage(staged)
            _finish_durable(
                failure,
                context="publication stage cleanup",
                outcomes=[cleanup],
                ignore_not_found=True,
            )
            raise AssertionError("publication failure should have been raised") from None

    async def _publish_owned_stage(
        self,
        source: PathRef,
        publisher: AtomicNoReplacePublisher,
        staged: _OwnedStage,
        destination: PathRef,
        *,
        requested_destination: PathRef,
        destination_exists: bool,
        on_conflict: ConflictResolution,
    ) -> bool:
        current_destination = destination
        current_exists = destination_exists
        for _attempt in range(_MAX_RENAME_ATTEMPTS):
            await self._prepare_publication(source, current_destination, staged)
            if on_conflict == ConflictResolution.OVERWRITE and current_exists:
                await self._commit_overwrite(
                    publisher,
                    staged,
                    current_destination,
                )
                return True

            published = await _durably_run(
                self._atomic_publish(publisher, staged, current_destination)
            )
            if published.error is None:
                container_cleanup = await self._cleanup_published_container(staged)
                _finish_durable(
                    None,
                    context="staged publish",
                    outcomes=[published, container_cleanup],
                    ignore_not_found=True,
                )
                return True
            if isinstance(published.error, ConflictError) and not published.cancelled:
                if not await self._stage_is_owned(publisher, staged):
                    cleanup = await self._cleanup_owned_stage(staged)
                    _finish_durable(
                        ConflictError(f"stage changed: {staged.path.as_posix()}"),
                        context="stage ownership failure",
                        outcomes=[cleanup],
                    )
                if on_conflict == ConflictResolution.RENAME:
                    resolved = await self._resolve_conflict(
                        requested_destination, ConflictResolution.RENAME
                    )
                    assert resolved is not None
                    current_destination = resolved
                    current_exists = False
                    continue
                if on_conflict == ConflictResolution.OVERWRITE:
                    current_exists = True
                    continue
                cleanup = await self._cleanup_owned_stage(staged)
                if on_conflict == ConflictResolution.SKIP:
                    _finish_durable(
                        None,
                        context="file stage cleanup",
                        outcomes=[cleanup],
                        ignore_not_found=True,
                    )
                    return False
                _finish_durable(
                    published.error,
                    context="file stage cleanup",
                    outcomes=[published, cleanup],
                    ignore_not_found=True,
                )
                raise AssertionError("conflict should have been raised")

            cleanup = await self._cleanup_owned_stage(staged)
            _finish_durable(
                published.error,
                context="staged publish",
                outcomes=[published, cleanup],
                ignore_not_found=True,
            )
            raise AssertionError("publish failure should have been raised")

        cleanup = await self._cleanup_owned_stage(staged)
        failure = ConflictError(f"no available destination name for {requested_destination}")
        _finish_durable(
            failure,
            context="file stage cleanup",
            outcomes=[cleanup],
            ignore_not_found=True,
        )
        raise AssertionError("rename exhaustion should have been raised")

    async def _stage_is_owned(
        self,
        publisher: AtomicNoReplacePublisher,
        staged: _OwnedStage,
    ) -> bool:
        if staged.kind == EntryKind.DIRECTORY:
            try:
                await self._verify_stage_manifest(staged)
            except ProviderError:
                return False
            return True
        captured = await _durably_run(publisher.capture_stage_revision(staged.path))
        if captured.error is not None:
            _raise_durable(captured, context="stage ownership verification")
        _finish_durable(None, context="stage ownership verification", outcomes=[captured])
        return captured.value == staged.revision

    async def _atomic_publish(
        self,
        publisher: AtomicNoReplacePublisher,
        staged: _OwnedStage,
        destination: PathRef,
    ) -> str:
        if staged.kind == EntryKind.DIRECTORY:
            if not isinstance(publisher, AtomicDirectoryPublisher):
                raise ProviderError(
                    "transactional directory publication requires manifest validation: "
                    f"{destination.as_posix()}"
                )
            await self._verify_stage_manifest(staged)
            return await publisher.atomic_publish_directory_no_replace(
                staged.path,
                destination,
                expected_manifest=staged.manifest,
            )
        return await publisher.atomic_publish_no_replace(
            staged.path,
            destination,
            expected_source_revision=staged.revision,
        )

    async def _cleanup_owned_stage(self, staged: _OwnedStage) -> _DurableResult:
        return await _durably_run(self._cleanup_stage_manifest(staged))

    async def _cleanup_stage_manifest(self, staged: _OwnedStage) -> None:
        failures: list[BaseException] = []
        entries = sorted(
            staged.manifest,
            key=lambda entry: len(entry.relative_path.segments),
            reverse=True,
        )
        for entry in entries:
            path = self._manifest_path(staged.path, entry.relative_path)
            try:
                if entry.kind == EntryKind.DIRECTORY:
                    await self._destination.delete_empty_directory(
                        path, expected_etag=entry.revision
                    )
                else:
                    await self._destination.delete(path, expected_etag=entry.revision)
            except NotFoundError:
                continue
            except BaseException as exc:
                failures.append(exc)
        if staged.container is not None:
            try:
                await self._destination.delete_empty_directory(
                    staged.container, expected_etag=staged.container_revision
                )
            except NotFoundError:
                pass
            except BaseException as exc:
                failures.append(exc)
        if failures:
            cancellation = next(
                (failure for failure in failures if isinstance(failure, asyncio.CancelledError)),
                None,
            )
            if isinstance(cancellation, asyncio.CancelledError):
                related = [failure for failure in failures if failure is not cancellation]
                for failure in related:
                    cancellation.add_note(
                        f"stage cleanup incomplete: {type(failure).__name__}: {failure}"
                    )
                raise cancellation from (related[0] if related else None)
            details = "; ".join(f"{type(exc).__name__}: {exc}" for exc in failures)
            raise ProviderError(f"stage cleanup incomplete: {details}") from failures[0]

    async def _cleanup_published_container(self, staged: _OwnedStage) -> _DurableResult:
        if staged.container is None:
            return _DurableResult(cancelled=False, error=None)
        return await _durably_run(
            self._destination.delete_empty_directory(
                staged.container, expected_etag=staged.container_revision
            )
        )

    async def _cleanup_empty_claim(self, path: PathRef, revision: str) -> _DurableResult:
        async def cleanup() -> None:
            observed = await self._destination.stat(path)
            if observed.etag != revision:
                raise ConflictError(f"stage changed: {path.as_posix()}")
            await self._destination.delete_empty_directory(path, expected_etag=revision)

        return await _durably_run(cleanup())

    async def _verify_stage_claim(
        self,
        publisher: AtomicNoReplacePublisher,
        path: PathRef,
        revision: str,
    ) -> None:
        captured = await _durably_run(publisher.capture_stage_revision(path))
        if captured.error is None and captured.value == revision and not captured.cancelled:
            return
        failure = captured.error
        if failure is None and captured.value != revision:
            failure = ProviderError(f"stage claim changed before use: {path.as_posix()}")
        cleanup = await self._cleanup_empty_claim(path, revision)
        _finish_durable(
            failure,
            context="stage claim verification",
            outcomes=[captured, cleanup],
            ignore_not_found=True,
        )

    @staticmethod
    def _manifest_path(root: PathRef, relative: PathRef) -> PathRef:
        return PathRef(root.segments + relative.segments)

    async def _verify_stage_manifest(self, staged: _OwnedStage) -> None:
        observed = await self._capture_tree_manifest(staged.path)
        if observed != staged.manifest:
            raise ProviderError(f"stage manifest changed: {staged.path.as_posix()}")

    async def _commit_overwrite(
        self,
        publisher: AtomicNoReplacePublisher,
        staged: _OwnedStage,
        destination: PathRef,
    ) -> None:
        backup: _OwnedStage | None = None
        for _attempt in range(_MAX_RENAME_ATTEMPTS):
            try:
                destination_entry = await self._destination.stat(destination)
            except NotFoundError:
                published = await _durably_run(self._atomic_publish(publisher, staged, destination))
                if published.error is None:
                    container_cleanup = await self._cleanup_published_container(staged)
                    _finish_durable(
                        None,
                        context="overwrite publish",
                        outcomes=[published, container_cleanup],
                        ignore_not_found=True,
                    )
                    return
                if (
                    isinstance(published.error, ConflictError)
                    and not published.cancelled
                    and await self._stage_is_owned(publisher, staged)
                ):
                    continue
                cleanup = await self._cleanup_owned_stage(staged)
                _finish_durable(
                    published.error,
                    context="overwrite publish",
                    outcomes=[published, cleanup],
                    ignore_not_found=True,
                )
                return

            if staged.kind == EntryKind.FILE and destination_entry.kind != EntryKind.FILE:
                # A folder took the target's name after the conflict check.
                cleanup = await self._cleanup_owned_stage(staged)
                _finish_durable(
                    ConflictError(
                        "cannot overwrite non-file destination with a file: "
                        f"{destination.as_posix()}"
                    ),
                    context="overwrite stage cleanup",
                    outcomes=[cleanup],
                    ignore_not_found=True,
                )
                return

            if not publisher.supports_atomic_publish(destination_entry.kind):
                cleanup = await self._cleanup_owned_stage(staged)
                failure = ProviderError(
                    f"atomic overwrite backup is unsupported for {destination.as_posix()}"
                )
                _finish_durable(
                    failure,
                    context="overwrite stage cleanup",
                    outcomes=[cleanup],
                    ignore_not_found=True,
                )
                return
            if destination_entry.etag is None:
                cleanup = await self._cleanup_owned_stage(staged)
                failure = ProviderError(
                    f"overwrite destination has no revision: {destination.as_posix()}"
                )
                _finish_durable(
                    failure,
                    context="overwrite stage cleanup",
                    outcomes=[cleanup],
                    ignore_not_found=True,
                )
                return

            candidate = self._operation_sibling(destination, "backup")
            if destination_entry.kind == EntryKind.DIRECTORY:
                backup_manifest = await self._capture_tree_manifest(destination)
            else:
                backup_manifest = (
                    StageManifestEntry(
                        PathRef(()),
                        destination_entry.kind,
                        destination_entry.etag,
                    ),
                )
            backup_source = _OwnedStage(
                destination,
                destination_entry.etag,
                destination_entry.kind,
                manifest=backup_manifest,
            )
            await self._record_backup(destination, candidate, staged)
            result = await _durably_run(self._atomic_publish(publisher, backup_source, candidate))
            if isinstance(result.error, (ConflictError, NotFoundError)) and not result.cancelled:
                continue
            if result.error is not None:
                cleanup = await self._cleanup_owned_stage(staged)
                _finish_durable(
                    result.error,
                    context="overwrite backup publish",
                    outcomes=[result, cleanup],
                    ignore_not_found=True,
                )
                return
            if not isinstance(result.value, str) or not result.value:
                cleanup = await self._cleanup_owned_stage(staged)
                failure = ProviderError(
                    f"overwrite backup has no ownership revision: {candidate.as_posix()}"
                )
                _finish_durable(
                    failure,
                    context="overwrite backup publish",
                    outcomes=[result, cleanup],
                    ignore_not_found=True,
                )
                return
            backup = _OwnedStage(
                candidate,
                result.value,
                destination_entry.kind,
                manifest=self._replace_manifest_root_revision(
                    backup_manifest,
                    result.value,
                ),
            )
            if result.cancelled:
                restore = await _durably_run(self._atomic_publish(publisher, backup, destination))
                cleanup = await self._cleanup_owned_stage(staged)
                _finish_durable(
                    asyncio.CancelledError(),
                    context="overwrite rollback",
                    outcomes=[result, restore, cleanup],
                    ignore_not_found=True,
                )
                return
            break
        if backup is None:
            cleanup = await self._cleanup_owned_stage(staged)
            failure = ConflictError(f"overwrite target kept changing: {destination.as_posix()}")
            _finish_durable(
                failure,
                context="overwrite stage cleanup",
                outcomes=[cleanup],
                ignore_not_found=True,
            )
            return

        committed = await _durably_run(self._atomic_publish(publisher, staged, destination))
        if committed.error is not None:
            restore = await _durably_run(self._atomic_publish(publisher, backup, destination))
            cleanup = await self._cleanup_owned_stage(staged)
            _finish_durable(
                committed.error,
                context="overwrite failed and rollback was incomplete",
                outcomes=[committed, restore, cleanup],
                ignore_not_found=True,
            )
            return

        cleanup = await self._cleanup_owned_stage(backup)
        container_cleanup = await self._cleanup_published_container(staged)
        _finish_durable(
            None,
            context="overwrite committed but backup cleanup",
            outcomes=[committed, cleanup, container_cleanup],
            ignore_not_found=True,
        )

    async def _record_backup(
        self, destination: PathRef, backup: PathRef, staged: _OwnedStage
    ) -> None:
        """Await the backup record; a failure propagates and the caller drops the stage."""
        if self._before_backup is None:
            return
        destination_host = self._canonical_host_path(self._destination, destination)
        backup_host = self._canonical_host_path(self._destination, backup)
        if destination_host is None or backup_host is None:
            return
        stage_host = (
            None
            if staged.container is None
            else self._canonical_host_path(self._destination, staged.container)
        )
        await self._before_backup(OverwriteBackup(destination_host, backup_host, stage_host))

    @staticmethod
    def _operation_sibling(path: PathRef, purpose: Literal["stage", "backup"]) -> PathRef:
        return path.with_name(operation_name(purpose))

    def _require_publisher(self, kind: EntryKind, destination: PathRef) -> AtomicNoReplacePublisher:
        if not isinstance(self._destination, AtomicNoReplacePublisher) or not (
            self._destination.supports_atomic_publish(kind)
        ):
            label = "directory" if kind == EntryKind.DIRECTORY else "file"
            raise ProviderError(
                f"transactional {label} publication is unsupported by this provider: "
                f"{destination.as_posix()}"
            )
        return self._destination

    def _require_directory_transaction(
        self, destination: PathRef
    ) -> tuple[AtomicNoReplacePublisher, ExclusiveDirectoryClaimer]:
        publisher = self._require_publisher(EntryKind.DIRECTORY, destination)
        if not isinstance(self._destination, AtomicDirectoryPublisher):
            raise ProviderError(
                "transactional directory publication requires manifest validation: "
                f"{destination.as_posix()}"
            )
        if not isinstance(self._destination, ExclusiveDirectoryClaimer) or not isinstance(
            self._destination, DirectoryRevisionCapturer
        ):
            raise ProviderError(
                "transactional directory publication requires exclusive directory claims: "
                f"{destination.as_posix()}"
            )
        return publisher, self._destination

    async def _exists(self, path: PathRef) -> bool:
        try:
            await self._destination.stat(path)
        except NotFoundError:
            return False
        return True

    async def _copy_directory(
        self,
        src: PathRef,
        dst: PathRef,
        *,
        progress: ProgressCallback | None,
        on_conflict: ConflictResolution,
        budget: _TraversalBudget,
        depth: int,
    ) -> bool:
        try:
            destination_entry = await self._destination.stat(dst)
        except NotFoundError:
            destination_entry = None

        if (
            destination_entry is not None
            and destination_entry.kind == EntryKind.DIRECTORY
            and on_conflict != ConflictResolution.OVERWRITE
        ):
            await self._preflight_directory_merge(
                src,
                dst,
                on_conflict,
                budget=_TraversalBudget(),
                depth=0,
            )
            await self._prepare_publication(src, dst)
            copied_all = True
            for child in await self._source.list(src):
                copied = await self._copy_entry(
                    src.join(child.name),
                    dst.join(child.name),
                    progress=progress,
                    on_conflict=on_conflict,
                    budget=budget,
                    depth=depth + 1,
                )
                copied_all = copied_all and copied
            return copied_all

        if destination_entry is not None:
            if on_conflict == ConflictResolution.ERROR:
                raise ConflictError(dst.as_posix())
            if on_conflict == ConflictResolution.SKIP:
                return False
            if on_conflict == ConflictResolution.RENAME:
                effective_dst = await self._resolve_conflict(dst, on_conflict)
                assert effective_dst is not None
                destination_exists = False
            else:
                effective_dst = dst
                destination_exists = True
        else:
            effective_dst = dst
            destination_exists = False

        return await self._copy_directory_transaction(
            src,
            effective_dst,
            requested_destination=dst,
            progress=progress,
            on_conflict=on_conflict,
            destination_exists=destination_exists,
        )

    async def _copy_directory_transaction(
        self,
        src: PathRef,
        destination: PathRef,
        *,
        requested_destination: PathRef,
        progress: ProgressCallback | None,
        on_conflict: ConflictResolution,
        destination_exists: bool,
    ) -> bool:
        publisher, claimer = self._require_directory_transaction(destination)
        await self._prepare_publication(src, destination)

        staged: _OwnedStage | None = None
        for _attempt in range(_MAX_RENAME_ATTEMPTS):
            container = self._operation_sibling(destination, "stage")
            claimed = await _durably_run(claimer.claim_directory(container))
            if isinstance(claimed.error, ConflictError) and not claimed.cancelled:
                continue
            if claimed.error is not None:
                _raise_durable(claimed, context="directory stage claim")
            if not isinstance(claimed.value, str) or not claimed.value:
                raise ProviderError(
                    f"directory claim has no ownership revision: {container.as_posix()}"
                )
            if claimed.cancelled:
                cleanup = await self._cleanup_empty_claim(container, claimed.value)
                _finish_durable(
                    None,
                    context="directory stage claim",
                    outcomes=[claimed, cleanup],
                    ignore_not_found=True,
                )
            await self._verify_stage_claim(publisher, container, claimed.value)
            payload = container.join("payload")
            manifest: list[StageManifestEntry] = []
            try:
                await self._stage_directory_tree(
                    claimer,
                    publisher,
                    src,
                    payload,
                    payload,
                    manifest,
                    progress=progress,
                    budget=_TraversalBudget(),
                    depth=0,
                )
                assert isinstance(self._destination, DirectoryRevisionCapturer)
                await self._destination.capture_directory_revision(container, claimed.value)
            except BaseException as exc:
                partial = _OwnedStage(
                    payload,
                    manifest[0].revision if manifest else claimed.value,
                    EntryKind.DIRECTORY,
                    container=container,
                    container_revision=claimed.value,
                    manifest=tuple(manifest),
                )
                cleanup = await self._cleanup_owned_stage(partial)
                _finish_durable(
                    exc,
                    context="directory stage cleanup",
                    outcomes=[claimed, cleanup],
                    ignore_not_found=True,
                )
                raise AssertionError("directory copy failure should have been raised") from None
            staged = _OwnedStage(
                payload,
                manifest[0].revision,
                EntryKind.DIRECTORY,
                container=container,
                container_revision=claimed.value,
                manifest=tuple(manifest),
            )
            break
        if staged is None:
            raise ConflictError(f"no free directory stage beside {destination.as_posix()}")

        return await self._publish_staged(
            src,
            publisher,
            staged,
            destination,
            requested_destination=requested_destination,
            destination_exists=destination_exists,
            on_conflict=on_conflict,
        )

    async def _preflight_directory_merge(
        self,
        src: PathRef,
        dst: PathRef,
        on_conflict: ConflictResolution,
        *,
        budget: _TraversalBudget,
        depth: int,
    ) -> None:
        budget.enter(src, depth=depth)
        for child in await self._source.list(src):
            source_path = src.join(child.name)
            destination_path = dst.join(child.name)
            source_entry = await self._source.stat(source_path)
            try:
                destination_entry = await self._destination.stat(destination_path)
            except NotFoundError:
                destination_entry = None

            if source_entry.kind != EntryKind.DIRECTORY:
                budget.enter(source_path, depth=depth + 1)
                if not bool(getattr(self._destination, "atomic_write_replaces", False)):
                    self._require_publisher(EntryKind.FILE, destination_path)
                if destination_entry is not None and on_conflict == ConflictResolution.ERROR:
                    raise ConflictError(destination_path.as_posix())
                continue

            if (
                destination_entry is not None
                and destination_entry.kind == EntryKind.DIRECTORY
                and on_conflict != ConflictResolution.OVERWRITE
            ):
                await self._preflight_directory_merge(
                    source_path,
                    destination_path,
                    on_conflict,
                    budget=budget,
                    depth=depth + 1,
                )
                continue
            if destination_entry is not None and on_conflict == ConflictResolution.ERROR:
                raise ConflictError(destination_path.as_posix())
            if destination_entry is not None and on_conflict == ConflictResolution.SKIP:
                continue
            self._require_directory_transaction(destination_path)
            await self._preflight_absent_tree(
                source_path,
                destination_path,
                budget=budget,
                depth=depth + 1,
            )

    async def _preflight_absent_tree(
        self,
        src: PathRef,
        dst: PathRef,
        *,
        budget: _TraversalBudget,
        depth: int,
    ) -> None:
        budget.enter(src, depth=depth)
        self._require_directory_transaction(dst)
        for child in await self._source.list(src):
            source_path = src.join(child.name)
            destination_path = dst.join(child.name)
            source_entry = await self._source.stat(source_path)
            if source_entry.kind == EntryKind.DIRECTORY:
                await self._preflight_absent_tree(
                    source_path,
                    destination_path,
                    budget=budget,
                    depth=depth + 1,
                )
            else:
                budget.enter(source_path, depth=depth + 1)
            if source_entry.kind != EntryKind.DIRECTORY and not bool(
                getattr(self._destination, "atomic_write_replaces", False)
            ):
                self._require_publisher(EntryKind.FILE, destination_path)

    async def _stage_directory_tree(
        self,
        claimer: ExclusiveDirectoryClaimer,
        publisher: AtomicNoReplacePublisher,
        src: PathRef,
        dst: PathRef,
        root: PathRef,
        manifest: list[StageManifestEntry],
        *,
        progress: ProgressCallback | None,
        budget: _TraversalBudget,
        depth: int,
    ) -> None:
        budget.enter(src, depth=depth)
        # Only the stage container stays owner-only; this folder is published as is.
        claimed = await _durably_run(claimer.claim_directory(dst, private=False))
        if claimed.error is not None:
            _raise_durable(claimed, context="directory child claim")
        revision = claimed.value
        if not isinstance(revision, str) or not revision:
            raise ProviderError(f"directory claim has no ownership revision: {dst.as_posix()}")
        relative = PathRef(dst.segments[len(root.segments) :])
        manifest.append(StageManifestEntry(relative, EntryKind.DIRECTORY, revision))
        _finish_durable(None, context="directory child claim", outcomes=[claimed])
        await self._verify_stage_claim(publisher, dst, revision)
        for child in await self._source.list(src):
            source_path = src.join(child.name)
            destination_path = dst.join(child.name)
            source_entry = await self._source.stat(source_path)
            if source_entry.kind == EntryKind.DIRECTORY:
                await self._stage_directory_tree(
                    claimer,
                    publisher,
                    source_path,
                    destination_path,
                    root,
                    manifest,
                    progress=progress,
                    budget=budget,
                    depth=depth + 1,
                )
                continue
            budget.enter(source_path, depth=depth + 1)
            failure: BaseException | None = None
            claims: list[str] = []
            try:
                await self._copy_file(
                    source_path,
                    destination_path,
                    total_size=source_entry.size,
                    progress=progress,
                    overwrite=False,
                    stage_claim=claims.append,
                )
            except BaseException as exc:
                failure = exc
            captured = await _durably_run(publisher.capture_stage_revision(destination_path))
            if claims:
                child_relative = PathRef(destination_path.segments[len(root.segments) :])
                manifest.append(StageManifestEntry(child_relative, source_entry.kind, claims[-1]))
            if failure is None and (not claims or captured.value != claims[-1]):
                failure = ConflictError(f"written stage changed: {destination_path.as_posix()}")
            _finish_durable(
                failure or captured.error,
                context="directory child ownership capture",
                outcomes=[captured],
                ignore_not_found=failure is not None,
            )
        assert isinstance(self._destination, DirectoryRevisionCapturer)
        refreshed = await self._destination.capture_directory_revision(dst, revision)
        for index, entry in enumerate(manifest):
            if entry.relative_path == relative:
                manifest[index] = StageManifestEntry(relative, EntryKind.DIRECTORY, refreshed)
                break

    async def _capture_tree_manifest(
        self,
        root: PathRef,
        path: PathRef | None = None,
        *,
        _budget: _TraversalBudget | None = None,
        _depth: int = 0,
    ) -> tuple[StageManifestEntry, ...]:
        budget = _budget or _TraversalBudget()
        current = root if path is None else path
        budget.enter(current, depth=_depth)
        entry = await self._destination.stat(current)
        if entry.etag is None:
            raise ProviderError(f"stage entry has no revision: {current.as_posix()}")
        relative = PathRef(current.segments[len(root.segments) :])
        manifest = [StageManifestEntry(relative, entry.kind, entry.etag)]
        if entry.kind == EntryKind.DIRECTORY:
            for child in await self._destination.list(current):
                manifest.extend(
                    await self._capture_tree_manifest(
                        root,
                        current.join(child.name),
                        _budget=budget,
                        _depth=_depth + 1,
                    )
                )
        return tuple(manifest)

    @staticmethod
    def _replace_manifest_root_revision(
        manifest: tuple[StageManifestEntry, ...],
        revision: str,
    ) -> tuple[StageManifestEntry, ...]:
        return tuple(
            StageManifestEntry(entry.relative_path, entry.kind, revision)
            if entry.relative_path.is_root
            else entry
            for entry in manifest
        )

    async def _resolve_conflict(
        self,
        dst: PathRef,
        on_conflict: ConflictResolution,
    ) -> PathRef | None:
        """Decide what to do when ``dst`` may already exist.

        Returns the effective destination, or ``None`` to skip.
        """
        try:
            destination_entry = await self._destination.stat(dst)
        except NotFoundError:
            return dst
        # Destination exists.
        if on_conflict == ConflictResolution.ERROR:
            raise ConflictError(dst.as_posix())
        if on_conflict == ConflictResolution.SKIP:
            return None
        if on_conflict == ConflictResolution.OVERWRITE:
            if destination_entry.kind != EntryKind.FILE:
                raise ConflictError(
                    f"cannot overwrite non-file destination with a file: {dst.as_posix()}"
                )
            return dst
        # RENAME: try " (1)", " (2)", ... up to the safety bound.
        for i in range(1, _MAX_RENAME_ATTEMPTS + 1):
            candidate = dst.with_name(self._rename(dst.name, i))
            try:
                await self._destination.stat(candidate)
            except NotFoundError:
                return candidate
        raise ConflictError(f"could not rename to a free slot: {dst.as_posix()}")

    @staticmethod
    def _rename(name: str, idx: int) -> str:
        """Append ``" (idx)"`` to a filename, preserving the extension."""
        if "." in name and not name.startswith("."):
            stem, _, ext = name.rpartition(".")
            return f"{stem} ({idx}).{ext}"
        return f"{name} ({idx})"

    def _same_storage(self) -> bool:
        if self._source is self._destination:
            return True
        source_identity = getattr(self._source, "storage_identity", None)
        destination_identity = getattr(self._destination, "storage_identity", None)
        return source_identity is not None and source_identity == destination_identity

    def _same_storage_path(self, src: PathRef, dst: PathRef) -> bool:
        source = self._canonical_storage_path(self._source, src)
        destination = self._canonical_storage_path(self._destination, dst)
        if source is not None and destination is not None:
            return source == destination
        return src == dst and self._same_storage()

    def _validate_same_storage_destination(
        self,
        src: PathRef,
        dst: PathRef,
        source_kind: EntryKind,
    ) -> None:
        source_host = self._canonical_host_path(self._source, src)
        destination_host = self._canonical_host_path(self._destination, dst)
        if source_host is not None and destination_host is not None:
            if source_host == destination_host:
                raise ConflictError(f"source and destination are the same path: {src.as_posix()}")
            if source_kind == EntryKind.DIRECTORY and destination_host.is_relative_to(source_host):
                raise ConflictError(f"destination is inside source directory: {dst.as_posix()}")
            return
        source = self._canonical_storage_path(self._source, src)
        destination = self._canonical_storage_path(self._destination, dst)
        if source is not None and destination is not None:
            if source[0] != destination[0]:
                return
            src, dst = source[1], destination[1]
        elif not self._same_storage():
            return
        if src == dst:
            raise ConflictError(f"source and destination are the same path: {src.as_posix()}")
        if (
            source_kind == EntryKind.DIRECTORY
            and len(dst.segments) > len(src.segments)
            and dst.segments[: len(src.segments)] == src.segments
        ):
            raise ConflictError(f"destination is inside source directory: {dst.as_posix()}")

    @staticmethod
    def _canonical_storage_path(
        provider: FileSystemProvider, path: PathRef
    ) -> tuple[object, PathRef] | None:
        resolver = getattr(provider, "canonical_storage_path", None)
        if not callable(resolver):
            return None
        resolved = resolver(path)
        if resolved is None:
            return None
        identity, canonical_path = resolved
        if not isinstance(canonical_path, PathRef):
            raise ProviderError("provider returned an invalid canonical storage path")
        return identity, canonical_path

    @staticmethod
    def _canonical_host_path(provider: FileSystemProvider, path: PathRef) -> Path | None:
        resolver = getattr(provider, "canonical_path", None)
        if not callable(resolver):
            return None
        resolved = resolver(path)
        return resolved if isinstance(resolved, Path) else Path(resolved)


class CrossFsMove(CrossFsCopy):
    """Copy + delete source. The source is only deleted after the copy succeeds."""

    def _potentially_shared_move_paths(
        self, src: PathRef, dst: PathRef
    ) -> tuple[PathRef, PathRef] | None:
        source = self._move_location(self._source, src)
        destination = self._move_location(self._destination, dst)
        if source is None or destination is None:
            return None
        source_namespace, source_path = source
        destination_namespace, destination_path = destination
        if (
            source_namespace is not None
            and destination_namespace is not None
            and source_namespace != destination_namespace
        ):
            return None
        return source_path, destination_path

    @staticmethod
    def _move_location(
        provider: FileSystemProvider, path: PathRef
    ) -> tuple[str | None, PathRef] | None:
        if not isinstance(provider, MoveNamespaceResolver):
            return None
        location = provider.canonical_move_path(path)
        if location is None:
            raise ConflictError("move requires a concrete storage location, not a virtual root")
        return location

    async def move(
        self,
        src: PathRef,
        dst: PathRef,
        *,
        progress: ProgressCallback | None = None,
        on_conflict: ConflictResolution = ConflictResolution.ERROR,
    ) -> bool:
        await ensure_mutation_allowed(self._source)
        await ensure_mutation_allowed(self._destination)
        shared_paths = self._potentially_shared_move_paths(src, dst)
        if self._same_storage_path(src, dst) or (
            shared_paths is not None and shared_paths[0] == shared_paths[1]
        ):
            raise ConflictError(f"source and destination are the same path: {src.as_posix()}")
        src_entry = await self._source.stat(src)
        self._validate_same_storage_destination(src, dst, src_entry.kind)
        if shared_paths is not None and src_entry.kind == EntryKind.DIRECTORY:
            source_path, destination_path = shared_paths
            if (
                len(destination_path.segments) > len(source_path.segments)
                and destination_path.segments[: len(source_path.segments)] == source_path.segments
            ):
                raise ConflictError(f"destination is inside source directory: {dst.as_posix()}")
        await self._preflight_move_tree(
            src,
            src_entry,
            budget=_TraversalBudget(),
            depth=0,
        )
        return await self._move_entry(
            src,
            dst,
            progress=progress,
            on_conflict=on_conflict,
            budget=_TraversalBudget(),
            depth=0,
        )

    async def _move_entry(
        self,
        src: PathRef,
        dst: PathRef,
        *,
        progress: ProgressCallback | None,
        on_conflict: ConflictResolution,
        budget: _TraversalBudget,
        depth: int,
    ) -> bool:
        budget.enter(src, depth=depth)
        src_entry = await self._source.stat(src)
        if src_entry.kind != EntryKind.DIRECTORY:
            await self._preflight_move_revision(src, src_entry.etag)
            copied = await self.copy(
                src,
                dst,
                progress=progress,
                on_conflict=on_conflict,
            )
            if copied:
                await self._delete_observed_source(src, src_entry.etag)
            return copied

        try:
            destination_entry = await self._destination.stat(dst)
        except NotFoundError:
            destination_entry = None
        if (
            destination_entry is not None
            and destination_entry.kind == EntryKind.DIRECTORY
            and on_conflict != ConflictResolution.OVERWRITE
        ):
            await self._preflight_directory_merge(
                src,
                dst,
                on_conflict,
                budget=_TraversalBudget(),
                depth=0,
            )
            await self._prepare_publication(src, dst)
            moved_all = True
            for child in await self._source.list(src):
                moved = await self._move_entry(
                    src.join(child.name),
                    dst.join(child.name),
                    progress=progress,
                    on_conflict=on_conflict,
                    budget=budget,
                    depth=depth + 1,
                )
                moved_all = moved_all and moved
            if moved_all:
                await self._delete_observed_directory(src, src_entry.etag)
            return moved_all

        observed_tree = await self._observe_tree(
            src,
            src_entry,
            budget=_TraversalBudget(),
            depth=0,
        )
        copied = await self.copy(src, dst, progress=progress, on_conflict=on_conflict)
        if copied:
            await self._delete_observed_tree(observed_tree)
        return copied

    async def _preflight_move_tree(
        self,
        path: PathRef,
        entry: FileEntry,
        *,
        budget: _TraversalBudget,
        depth: int,
    ) -> None:
        budget.enter(path, depth=depth)
        if entry.kind != EntryKind.DIRECTORY:
            await self._preflight_move_revision(path, entry.etag)
            return
        for child in await self._source.list(path):
            child_path = path.join(child.name)
            child_entry = await self._source.stat(child_path)
            await self._preflight_move_tree(
                child_path,
                child_entry,
                budget=budget,
                depth=depth + 1,
            )

    async def _preflight_move_revision(self, path: PathRef, revision: str | None) -> None:
        if isinstance(self._source, MoveRevisionPreflight):
            await self._source.preflight_move_revision(path, revision)

    async def _observe_tree(
        self,
        path: PathRef,
        entry: FileEntry,
        *,
        budget: _TraversalBudget,
        depth: int,
    ) -> list[tuple[PathRef, FileEntry]]:
        budget.enter(path, depth=depth)
        observed: list[tuple[PathRef, FileEntry]] = []
        for child in await self._source.list(path):
            child_path = path.join(child.name)
            observed_child = await self._source.stat(child_path)
            if observed_child.kind == EntryKind.DIRECTORY:
                observed.extend(
                    await self._observe_tree(
                        child_path,
                        observed_child,
                        budget=budget,
                        depth=depth + 1,
                    )
                )
            else:
                budget.enter(child_path, depth=depth + 1)
                observed.append((child_path, observed_child))
        observed.append((path, entry))
        return observed

    async def _delete_observed_tree(self, observed: list[tuple[PathRef, FileEntry]]) -> None:
        for path, entry in observed:
            if entry.kind == EntryKind.DIRECTORY:
                await self._delete_observed_directory(path, entry.etag)
            else:
                await self._delete_observed_source(path, entry.etag)

    async def _delete_observed_source(self, path: PathRef, etag: str | None) -> None:
        deleted = await _durably_run(
            self._source.delete(path)
            if etag is None
            else self._source.delete(path, expected_etag=etag)
        )
        _finish_durable(deleted.error, context="move source deletion", outcomes=[deleted])

    async def _delete_observed_directory(self, path: PathRef, etag: str | None) -> None:
        # Object-store directory namespaces have no stable entry identity.
        revision = etag if isinstance(self._source, DirectoryRevisionCapturer) else None
        deleted = await _durably_run(
            self._source.delete_empty_directory(path, expected_etag=revision)
        )
        _finish_durable(deleted.error, context="move source directory deletion", outcomes=[deleted])


__all__ = [
    "BeforeBackup",
    "BeforePublication",
    "ConflictResolution",
    "CrossFsCopy",
    "CrossFsMove",
    "FileProgressTransform",
    "OverwriteBackup",
]
