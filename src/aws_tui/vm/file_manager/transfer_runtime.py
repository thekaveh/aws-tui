"""Owned disk work and the shared cancellable transfer execution path."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable
from functools import partial
from typing import Any, TypeVar

from vmx import Message, MessageHub, PropertyChangedMessage

from aws_tui.domain.cross_fs import (
    BeforeBackup,
    BeforePublication,
    ConflictResolution,
    FileProgressTransform,
    OverwriteBackup,
)
from aws_tui.domain.filesystem import (
    ConflictError,
    NotFoundError,
    PathRef,
    PermissionDeniedError,
    ProviderError,
    TransferProgress,
)
from aws_tui.domain.transfer_history import FailureReason, HistoryStatus, TransferHistoryDescriptor
from aws_tui.domain.transfer_journal import TransferJournal
from aws_tui.vm._observable import send_value_free
from aws_tui.vm.messages import (
    TransferCancelRequestedMessage,
    TransferProgressMessage,
    TransferState,
)

T = TypeVar("T")


class HistoryWriteError(ProviderError):
    """Fixed safe refusal before a transfer mutation."""


# Labels of recent transfers, kept after release so a late progress message keeps its direction.
_MAX_REMEMBERED_LABELS = 512


class _DiskCancelled(asyncio.CancelledError):
    def __init__(self, value: object) -> None:
        super().__init__()
        self.value = value


class OwnedDiskOperations:
    def __init__(self, on_failure: Callable[[], None] | None = None) -> None:
        self.tasks: set[asyncio.Task[Any]] = set()
        self._on_failure = on_failure

    async def call(self, function: Callable[..., T], *args: Any, **kwargs: Any) -> T:
        return await self._run(partial(function, *args, **kwargs), report=True)

    async def call_unreported(self, function: Callable[..., T], *args: Any, **kwargs: Any) -> T:
        """Run like :meth:`call`, but a failure after a cancellation is not reported.

        For calls that save no transfer record: history reads, overwrite restores, endpoint
        lookups and a history clear. A clear reports its own failure only when it was not
        cancelled; a cancelled clear that then fails leaves the records in place, and the
        next reload shows them.
        """
        return await self._run(partial(function, *args, **kwargs), report=False)

    async def _run(self, work: Callable[[], T], *, report: bool) -> T:
        task = asyncio.create_task(asyncio.to_thread(work))
        self.tasks.add(task)
        cancelled = False
        try:
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    cancelled = True
                except Exception:
                    break
            if cancelled:
                if task.cancelled() or task.exception() is not None:
                    # The owner was cancelled and the disk call then failed. The cancellation is
                    # what the caller sees, but a lost record is still reported to the user first.
                    if report and not task.cancelled() and self._on_failure is not None:
                        self._on_failure()
                    raise asyncio.CancelledError
                raise _DiskCancelled(task.result())
            return task.result()
        finally:
            self.tasks.discard(task)

    async def drain(self) -> None:
        while self.tasks:
            for task in tuple(self.tasks):
                with contextlib.suppress(Exception, asyncio.CancelledError):
                    await asyncio.shield(task)
                if task.done():
                    self.tasks.discard(task)


def failure_reason(error: BaseException) -> FailureReason:
    if isinstance(error, HistoryWriteError):
        return "persistence_error"
    if isinstance(error, PermissionDeniedError):
        return "permission_denied"
    if isinstance(error, NotFoundError):
        return "not_found"
    if isinstance(error, ConflictError):
        return "conflict"
    return "provider_error"


class TransferRuntime:
    """Shared journal ownership independent of immediately cancelled UI rows."""

    def __init__(self, journal: TransferJournal, hub: MessageHub[Message]) -> None:
        self.journal = journal
        self.hub = hub
        self.disk = OwnedDiskOperations(on_failure=self._feedback)
        self.mutation_lock = asyncio.Lock()
        self.cancel_events: dict[str, asyncio.Event] = {}
        self.owned_ids: set[str] = set()
        self._descriptors: set[str] = set()
        self._finished_ids: set[str] = set()
        self._running_ids: set[str] = set()
        self._totals: dict[str, tuple[int, int | None]] = {}
        self._destination_uris: dict[str, str] = {}
        self._labels: dict[str, tuple[str, str]] = {}
        self._observed_ids: set[str] = set()
        self._queued_cleanup: dict[str, asyncio.Task[None]] = {}
        self._owners: dict[str, asyncio.Task[Any]] = {}
        self._begin_tasks: set[asyncio.Task[Any]] = set()
        self.error_text: str | None = None
        self._subscription = hub.messages.subscribe(self._on_message)

    @property
    def begins_pending(self) -> bool:
        return bool(self._begin_tasks)

    def _on_message(self, message: Message) -> None:
        if isinstance(message, TransferCancelRequestedMessage):
            event = self.cancel_events.get(message.transfer_id)
            if event is not None:
                event.set()
                tid = message.transfer_id
                if tid not in self._running_ids and tid not in self._queued_cleanup:
                    total = self._totals.get(tid, (0, None))[1]
                    task = asyncio.create_task(self.finish(tid, "cancelled", 0, total))
                    self._queued_cleanup[tid] = task

    def _feedback(self) -> None:
        self.error_text = "Transfer history could not be saved."
        send_value_free(
            self.hub, PropertyChangedMessage.create(self, "transfer_history", "error_text")
        )

    def clear_save_warning(self) -> None:
        """End the save warning after a Clear removed every record it may concern.

        A later successful write saves another record, and a reload skips damaged
        metadata, so neither proves that the record the warning was about exists.
        """
        if self.error_text is None:
            return
        self.error_text = None
        send_value_free(
            self.hub, PropertyChangedMessage.create(self, "transfer_history", "error_text")
        )

    async def begin(
        self,
        *,
        source_uri: str,
        destination_uri: str,
        bytes_total: int | None,
        descriptor: TransferHistoryDescriptor | None = None,
    ) -> str:
        owner = asyncio.current_task()
        assert owner is not None
        self._begin_tasks.add(owner)
        try:
            async with self.mutation_lock:
                return await self._begin_owned(
                    owner,
                    source_uri=source_uri,
                    destination_uri=destination_uri,
                    bytes_total=bytes_total,
                    descriptor=descriptor,
                )
        finally:
            self._begin_tasks.discard(owner)

    async def _begin_owned(
        self,
        owner: asyncio.Task[Any],
        *,
        source_uri: str,
        destination_uri: str,
        bytes_total: int | None,
        descriptor: TransferHistoryDescriptor | None,
    ) -> str:
        cancelled = False
        try:
            try:
                tid = await self.disk.call(
                    self.journal.begin,
                    source_uri=source_uri,
                    destination_uri=destination_uri,
                    bytes_total=bytes_total,
                    descriptor=descriptor,
                )
            except _DiskCancelled as exc:
                tid = str(exc.value)
                cancelled = True
            except Exception:
                self._feedback()
                raise HistoryWriteError("Transfer history could not be saved.") from None
            self.owned_ids.add(tid)
            self._owners[tid] = owner
            self.cancel_events[tid] = asyncio.Event()
            self._totals[tid] = (0, bytes_total)
            self._destination_uris[tid] = destination_uri
            self._labels[tid] = (source_uri, destination_uri)
            # Evict the oldest label whose transfer has been released. A live transfer keeps its
            # direction, however many labels were remembered after it.
            while len(self._labels) > _MAX_REMEMBERED_LABELS:
                released = next(
                    (key for key in self._labels if key not in self.cancel_events), None
                )
                if released is None:
                    break
                del self._labels[released]
            if descriptor is not None:
                self._descriptors.add(tid)
            if cancelled:
                try:
                    await self.finish(tid, "cancelled", 0, bytes_total)
                finally:
                    self.release(tid)
                raise asyncio.CancelledError
            return tid
        finally:
            self._begin_tasks.discard(owner)

    async def claim_running(self, tid: str) -> None:
        """Let a receipt-aware owner finalize an externally executed transfer.

        Cancellation still sets the shared event. Once claimed, queued cleanup
        must not decide the final outcome before publication receipts drain.
        """
        if tid not in self.owned_ids or tid not in self.cancel_events:
            raise RuntimeError("Transfer execution has no owned journal entry")
        self._running_ids.add(tid)
        cleanup = self._queued_cleanup.get(tid)
        if cleanup is not None:
            await asyncio.shield(cleanup)

    def release(self, tid: str) -> None:
        self.owned_ids.discard(tid)
        self._descriptors.discard(tid)
        self._finished_ids.discard(tid)
        self._running_ids.discard(tid)
        self._totals.pop(tid, None)
        self._destination_uris.pop(tid, None)
        self._observed_ids.discard(tid)
        self._queued_cleanup.pop(tid, None)
        self._owners.pop(tid, None)
        self.cancel_events.pop(tid, None)

    async def finish(
        self,
        tid: str,
        status: HistoryStatus,
        done: int,
        total: int | None,
        reason: FailureReason | None = None,
    ) -> None:
        if tid in self._finished_ids:
            return
        try:
            if tid in self._descriptors:
                await self.disk.call(
                    self.journal.mark_terminal,
                    tid,
                    status=status,
                    bytes_done=done,
                    bytes_total=total,
                    failure_reason=reason,
                )
            elif status == "completed":
                await self.disk.call(self.journal.mark_finished, tid)
            else:
                await self.disk.call(self.journal.mark_aborted, tid)
            self._finished_ids.add(tid)
        except _DiskCancelled:
            self._finished_ids.add(tid)
            raise
        except Exception:
            self._feedback()

    def progress(
        self,
        tid: str,
        state: TransferState,
        done: int,
        total: int | None,
        source: str = "",
        destination: str = "",
    ) -> None:
        if not source and not destination and tid in self._labels:
            # Terminal and late messages carry no labels; the transfer's own labels keep its direction.
            source, destination = self._labels[tid]
        self.hub.send(
            TransferProgressMessage(
                transfer_id=tid,
                bytes_transferred=done,
                bytes_total=total,
                state=state,
                source_label=source,
                destination_label=destination,
            )
        )

    async def complete(self, tid: str, done: int, total: int | None) -> None:
        # Provider outcome remains truthful even if saving its history fails.
        observed = self._totals.get(tid)
        if observed is not None and tid in self._observed_ids:
            done, total = observed
        self.progress(tid, TransferState.COMPLETED, done, total)
        await self.finish(tid, "completed", done, total)

    def copy_hooks(
        self,
        tid: str,
        source_path: PathRef,
        *,
        directory: bool,
    ) -> tuple[BeforePublication, FileProgressTransform]:
        """Bind only the operation root and aggregate logical per-file bytes."""
        requested_uri = self._destination_uris[tid]
        current_uri = requested_uri
        observed_files: dict[PathRef, int] = {}

        async def before_publication(source: PathRef, destination: PathRef) -> None:
            nonlocal current_uri
            if source != source_path or tid not in self._descriptors:
                return
            effective_uri = destination.as_posix()
            for prefix in ("s3://", "local://", "file://"):
                if requested_uri.startswith(prefix):
                    separator = "/" if requested_uri[len(prefix) :].startswith("/") else ""
                    effective_uri = prefix + separator + effective_uri.lstrip("/")
                    break
            if effective_uri == current_uri:
                return
            try:
                await self.disk.call(
                    self.journal.mark_destination, tid, destination_uri=effective_uri
                )
            except _DiskCancelled:
                current_uri = effective_uri
                raise
            except Exception:
                self._feedback()
                raise HistoryWriteError("Transfer history could not be saved.") from None
            current_uri = effective_uri

        def file_progress(source: PathRef, value: TransferProgress) -> TransferProgress:
            if not directory:
                return value
            observed_files[source] = max(observed_files.get(source, 0), value.bytes_transferred)
            return TransferProgress(sum(observed_files.values()), None)

        return before_publication, file_progress

    def backup_hook(self, tid: str) -> BeforeBackup:
        """Durably journal an overwrite's backup before the original is moved aside.

        A later start reads it to put the original back if this process dies before the
        overwrite ends. A failed record refuses the overwrite.
        """

        async def before_backup(backup: OverwriteBackup) -> None:
            try:
                await self.disk.call(
                    self.journal.mark_backup,
                    tid,
                    destination=str(backup.destination),
                    backup=str(backup.backup),
                    stage=None if backup.stage is None else str(backup.stage),
                )
            except _DiskCancelled:
                raise
            except Exception:
                self._feedback()
                raise HistoryWriteError("Transfer history could not be saved.") from None

        return before_backup

    async def run_one(
        self,
        *,
        operation: Any,
        src_path: Any,
        dst_path: Any,
        on_conflict: ConflictResolution,
        transfer_id: str,
        bytes_total: int | None,
    ) -> bool:
        tid = transfer_id
        event = self.cancel_events.get(tid)
        if event is None:
            raise RuntimeError("cancel event missing for transfer")
        self._running_ids.add(tid)
        cleanup = self._queued_cleanup.get(tid)
        if cleanup is not None:
            await asyncio.shield(cleanup)
        done, total = 0, bytes_total

        async def terminal(status: HistoryStatus, reason: FailureReason | None = None) -> None:
            self.progress(tid, TransferState(status), done, total)
            await self.finish(tid, status, done, total, reason)

        if event.is_set():
            await terminal("cancelled")
            return False
        if tid in self._descriptors:
            try:
                await self.disk.call(self.journal.mark_attempted, tid)
            except asyncio.CancelledError:
                await terminal("cancelled")
                raise
            except Exception:
                self._feedback()
                await terminal("failed", "persistence_error")
                raise HistoryWriteError("Transfer history could not be saved.") from None
        if event.is_set():
            await terminal("cancelled")
            return False

        def progress(value: TransferProgress) -> None:
            nonlocal done, total
            done, total = value.bytes_transferred, value.bytes_total
            self._totals[tid] = (done, total)
            self._observed_ids.add(tid)
            # Providers may finish reporting while owned cancellation drains.
            # Keep final byte totals without reviving a cancelled/evicted row.
            if not event.is_set():
                self.progress(tid, TransferState.RUNNING, done, total)

        copy_task = asyncio.create_task(
            operation(src_path, dst_path, progress=progress, on_conflict=on_conflict)
        )
        cancel_task = asyncio.create_task(event.wait())

        async def settled() -> bool:
            if copy_task.cancelled():
                await terminal("cancelled")
                return False
            error = copy_task.exception()
            if error is not None:
                await terminal("failed", failure_reason(error))
                raise error
            if copy_task.result() is False:
                await terminal("skipped")
                return False
            return True

        try:
            try:
                await asyncio.wait({copy_task, cancel_task}, return_when=asyncio.FIRST_COMPLETED)
            except BaseException:
                if copy_task.done():
                    if await settled():
                        await self.complete(tid, done, total)
                    raise
                copy_task.cancel()
                while not copy_task.done():
                    with contextlib.suppress(Exception, asyncio.CancelledError):
                        await asyncio.shield(copy_task)
                await terminal("cancelled")
                raise
            if copy_task.done():
                return await settled()
            copy_task.cancel()
            cancelled = False
            while not copy_task.done():
                try:
                    await asyncio.shield(copy_task)
                except asyncio.CancelledError:
                    if asyncio.current_task().cancelling():  # type: ignore[union-attr]
                        cancelled = True
                except Exception:
                    pass
            published = (
                not copy_task.cancelled()
                and copy_task.exception() is None
                and copy_task.result() is True
            )
            if published:
                # The copy reached its destination before the cancel took effect. The live row
                # stays cancelled, as the evicted-row contract requires, but history must record
                # the copy that happened.
                self.progress(tid, TransferState.CANCELLED, done, total)
                await self.finish(tid, "completed", done, total)
            else:
                await terminal("cancelled")
            if cancelled:
                raise asyncio.CancelledError
            return False
        finally:
            cancel_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await cancel_task

    async def settle_batch(
        self,
        entries: list[tuple[str, int | None]],
        consumed: set[str],
        *,
        interrupted: bool = False,
    ) -> None:
        """Drain all queued terminal writes despite repeated worker cancellation.

        An entry the batch never reached is recorded as cancelled. With
        ``interrupted``, a failure stopped the batch, not the user, so the
        record gives ``interrupted`` as the reason.
        """
        reason: FailureReason | None = "interrupted" if interrupted else None

        async def settle() -> None:
            for tid, total in entries:
                try:
                    cleanup = self._queued_cleanup.get(tid)
                    if cleanup is not None:
                        await cleanup
                    if tid not in consumed:
                        await self.finish(tid, "cancelled", 0, total, reason)
                        self.progress(tid, TransferState.CANCELLED, 0, total)
                finally:
                    self.release(tid)

        task = asyncio.create_task(settle())
        cancelled = False
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                cancelled = True
        task.result()
        if cancelled:
            raise asyncio.CancelledError

    async def shutdown(self) -> None:
        current = asyncio.current_task()
        owners = set(self._owners.values()) | self._begin_tasks
        for event in self.cancel_events.values():
            event.set()
        for owner in owners:
            if owner is not current:
                owner.cancel()
        for owner in owners:
            if owner is current:
                continue
            while not owner.done():
                with contextlib.suppress(Exception, asyncio.CancelledError):
                    await asyncio.shield(owner)
        for task in tuple(self._queued_cleanup.values()):
            with contextlib.suppress(Exception, asyncio.CancelledError):
                await asyncio.shield(task)
        await self.disk.drain()

    def dispose(self) -> None:
        self._subscription.dispose()
