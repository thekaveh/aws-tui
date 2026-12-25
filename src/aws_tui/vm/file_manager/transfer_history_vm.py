"""Read-only history and explicit endpoint-bound new-copy recovery."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import Final, Literal

import reactivex as rx
from reactivex.abc import DisposableBase
from vmx import (
    NULL_MESSAGE_HUB,
    AsyncResourceErrorWithValue,
    AsyncResourceLoadingWithValue,
    AsyncResourceReady,
    AsyncResourceRetention,
    AsyncResourceStatus,
    AsyncResourceVM,
    Dispatcher,
    Message,
    MessageHub,
    PropertyChangedMessage,
)

from aws_tui.domain.cross_fs import ConflictResolution, CrossFsCopy
from aws_tui.domain.filesystem import (
    EntryKind,
    FileEntry,
    FileSystemProvider,
    NotFoundError,
    PathRef,
)
from aws_tui.domain.mutation_guard import PROTECTED_MESSAGE, ConnectionProtectedError
from aws_tui.domain.overwrite_recovery import restore_interrupted_overwrites
from aws_tui.domain.transfer_history import (
    FailureReason,
    TransferConnectionIdentity,
    TransferHistoryDescriptor,
    TransferHistoryRecord,
)
from aws_tui.domain.transfer_journal import TransferJournal
from aws_tui.vm._observable import ObserverSafeSubject, send_value_free
from aws_tui.vm.file_manager.transfer_runtime import (
    HistoryWriteError,
    TransferRuntime,
    failure_reason,
)
from aws_tui.vm.messages import TransferState


class RecoveryRefused(Exception):
    """A fixed safe message and stable category; contains no provider details."""

    def __init__(self, reason: FailureReason, message: str) -> None:
        super().__init__(message)
        self.reason = reason


@dataclass(frozen=True, slots=True)
class ResolvedTransferEndpoint:
    provider: FileSystemProvider
    identity: TransferConnectionIdentity


@dataclass(frozen=True, slots=True)
class EndpointInspection:
    record_id: str
    source_uri: str
    destination_uri: str | None
    source: FileEntry | None
    destination: FileEntry | None
    retry_eligible: bool


@dataclass(frozen=True, slots=True)
class RetryPlan:
    record_id: str
    source_connection: TransferConnectionIdentity
    destination_connection: TransferConnectionIdentity
    source_uri: str
    destination_uri: str
    source: FileEntry
    destination: FileEntry | None
    default_conflict: ConflictResolution = ConflictResolution.ERROR


ResolveEndpoint = Callable[[TransferConnectionIdentity], Awaitable[ResolvedTransferEndpoint]]
DecideConflict = Callable[[RetryPlan], Awaitable[ConflictResolution | None]]


def original_path(uri: str) -> PathRef:
    """Parse only the known label prefix. ?, # and % are literal path bytes."""
    for prefix in ("s3://", "local://", "file://"):
        if uri.startswith(prefix):
            uri = uri[len(prefix) :]
            break
    return PathRef.from_posix(uri)


_LOGGER = logging.getLogger(__name__)
_LOAD_STATE: Final[dict[AsyncResourceStatus, Literal["idle", "loading", "ready", "error"]]] = {
    AsyncResourceStatus.IDLE: "idle",
    AsyncResourceStatus.LOADING: "loading",
    AsyncResourceStatus.READY: "ready",
    AsyncResourceStatus.ERROR: "error",
}


class TransferHistoryVM:
    def __init__(
        self,
        journal: TransferJournal,
        resolve_endpoint: ResolveEndpoint,
        hub: MessageHub[Message],
        dispatcher: Dispatcher,
        *,
        runtime: TransferRuntime | None = None,
    ) -> None:
        self._journal, self._resolve_endpoint, self._hub = journal, resolve_endpoint, hub
        self._dispatcher = dispatcher
        self.runtime = runtime or TransferRuntime(journal, hub)
        self.error_text: str | None = None
        self._eligibility: dict[str, EndpointInspection] = {}
        self._closed = False
        self._operations: dict[asyncio.Task[object], int] = {}
        self._metadata_lock = asyncio.Lock()
        self._history: AsyncResourceVM[tuple[TransferHistoryRecord, ...]] = AsyncResourceVM(
            name="transfer_history.records",
            loader=self._read_history,
            hub=NULL_MESSAGE_HUB,
            dispatcher=dispatcher,
            retention=AsyncResourceRetention.RETAIN_PREVIOUS,
        )
        self._history_sub: DisposableBase = self._history.property_changed.subscribe(
            on_next=self._on_history_state
        )
        # Per-VM Observable: views bind here instead of filtering the shared hub.
        self._on_property_changed: ObserverSafeSubject[str] = ObserverSafeSubject[str]()
        self._observable_closed = False

    @property
    def on_property_changed(self) -> rx.Observable[str]:
        """Names of the properties this VM changes: load_state, error_text, records, inspection."""
        return self._on_property_changed

    @contextlib.asynccontextmanager
    async def _owned_operation(self) -> AsyncIterator[None]:
        if self._closed:
            raise RecoveryRefused("cancelled", "Transfer recovery is closed.")
        task = asyncio.current_task()
        assert task is not None
        self._operations[task] = self._operations.get(task, 0) + 1
        try:
            yield
        finally:
            remaining = self._operations[task] - 1
            if remaining:
                self._operations[task] = remaining
            else:
                del self._operations[task]

    async def load(self) -> None:
        if self._closed:
            return
        async with self._owned_operation():
            await self._load()

    async def clear(self) -> None:
        async with self._owned_operation():
            await self._clear()

    async def recheck(self, tid: str) -> EndpointInspection:
        async with self._owned_operation():
            return await self._recheck(tid)

    async def retry(self, tid: str, decide_conflict: DecideConflict) -> str | None:
        async with self._owned_operation():
            return await self._retry(tid, decide_conflict)

    def _notify(self, property_name: str) -> None:
        """Publish on BOTH the shared hub and this VM's own Observable."""
        send_value_free(
            self._hub, PropertyChangedMessage.create(self, "transfer_history", property_name)
        )
        if not self._observable_closed:
            self._on_property_changed.on_next(property_name)

    def _close_observable(self) -> None:
        """Complete the Observable once; a late ``_notify`` then reaches the hub only."""
        if self._observable_closed:
            return
        self._observable_closed = True
        self._on_property_changed.on_completed()
        self._on_property_changed.dispose()

    def _visible(
        self, records: tuple[TransferHistoryRecord, ...]
    ) -> tuple[TransferHistoryRecord, ...]:
        return tuple(
            record
            for record in records
            if record.id not in self.runtime.owned_ids
            and not (self.runtime.begins_pending and record.finished_at is None)
        )

    @property
    def records(self) -> tuple[TransferHistoryRecord, ...]:
        state = self._history.state
        if isinstance(
            state, AsyncResourceReady | AsyncResourceLoadingWithValue | AsyncResourceErrorWithValue
        ):
            return state.value
        return ()

    @property
    def load_state(self) -> Literal["idle", "loading", "ready", "error"]:
        return _LOAD_STATE[self._history.state.status]

    async def _read_history(self) -> tuple[TransferHistoryRecord, ...]:
        owned = frozenset(self.runtime.owned_ids)
        pending = self.runtime.begins_pending
        async with self._metadata_lock:
            await self._restore_interrupted_overwrites()
            records = await self.runtime.disk.call_unreported(self._journal.load_history)
        return tuple(
            record
            for record in self._visible(records)
            if record.id not in owned and not (pending and record.finished_at is None)
        )

    async def _restore_interrupted_overwrites(self) -> None:
        """Put back originals that a killed overwrite left aside; never fails the load."""
        try:
            outcomes = await self.runtime.disk.call_unreported(
                restore_interrupted_overwrites, self._journal
            )
        except Exception:
            _LOGGER.warning("Interrupted overwrites could not be checked.", exc_info=True)
            return
        for outcome in outcomes:
            stage = f"; its stage folder stays at {outcome.stage}" if outcome.stage else ""
            if outcome.outcome == "restored":
                _LOGGER.warning(
                    "Put back %s from %s after an interrupted overwrite%s.",
                    outcome.destination,
                    outcome.backup,
                    stage,
                )
            elif outcome.outcome in {"kept", "failed", "refused"}:
                _LOGGER.warning(
                    "An interrupted overwrite left %s beside %s (%s)%s. %s",
                    outcome.backup,
                    outcome.destination,
                    outcome.outcome,
                    stage,
                    outcome.detail,
                )

    async def _load(self) -> None:
        if self._closed:
            return
        if self._history.state.status is AsyncResourceStatus.IDLE:
            await self._history.load()
        else:
            await self._history.reload()

    def _on_history_state(self, property_name: str) -> None:
        if property_name != "state" or self._closed:
            return
        status = self._history.state.status
        if status is AsyncResourceStatus.LOADING:
            self.error_text = None
            self._notify("load_state")
        elif status is AsyncResourceStatus.READY:
            self._notify("records")
            self._notify("load_state")
        elif status is AsyncResourceStatus.ERROR:
            self.error_text = "Transfer history could not be loaded."
            self._notify("error_text")
            self._notify("load_state")

    async def _clear(self) -> None:
        if self._closed:
            return
        async with self._metadata_lock, self.runtime.mutation_lock:
            excluded = frozenset(self.runtime.owned_ids)
            interrupted_kept = self.runtime.begins_pending
            try:
                await self.runtime.disk.call_unreported(
                    self._journal.clear_history,
                    exclude_ids=excluded,
                    exclude_interrupted=interrupted_kept,
                )
            except Exception:
                self.error_text = "Transfer history could not be cleared."
                self._notify("error_text")
                raise RecoveryRefused("persistence_error", self.error_text) from None
            self._eligibility.clear()
            if not excluded and not interrupted_kept:
                self.runtime.clear_save_warning()
        await self.load()

    def _record(self, tid: str) -> TransferHistoryRecord:
        record = next((record for record in self.records if record.id == tid), None)
        if record is None or tid in self.runtime.owned_ids:
            raise RecoveryRefused("invalid_request", "This transfer is unavailable for recovery.")
        return record

    async def _resolve(self, identity: TransferConnectionIdentity) -> ResolvedTransferEndpoint:
        try:
            endpoint = await self._resolve_endpoint(identity)
            if not isinstance(endpoint, ResolvedTransferEndpoint) or endpoint.identity != identity:
                raise RecoveryRefused(
                    "connection_changed", "The original connection is unavailable or changed."
                )
            return endpoint
        except RecoveryRefused:
            raise
        except Exception:
            raise RecoveryRefused(
                "connection_changed", "The original connection is unavailable or changed."
            ) from None

    async def _stat(
        self, provider: FileSystemProvider, uri: str, *, source: bool
    ) -> FileEntry | None:
        try:
            return await provider.stat(original_path(uri))
        except NotFoundError:
            if not source:
                return None
            raise RecoveryRefused("not_found", "The original source no longer exists.") from None
        except Exception as exc:
            reason = failure_reason(exc)
            message = (
                "The original endpoint could not be read because permission was denied."
                if reason == "permission_denied"
                else "The original endpoint could not be read."
            )
            raise RecoveryRefused(reason, message) from None

    async def _inspect(
        self, record: TransferHistoryRecord
    ) -> tuple[EndpointInspection, ResolvedTransferEndpoint, ResolvedTransferEndpoint | None]:
        source = await self._resolve(record.source_connection)
        destination = (
            await self._resolve(record.destination_connection)
            if record.destination_connection is not None
            else None
        )
        source_entry = await self._stat(source.provider, record.source_uri, source=True)
        destination_entry = (
            await self._stat(destination.provider, record.destination_uri, source=False)
            if destination is not None and record.destination_uri is not None
            else None
        )
        eligible = (
            record.operation == "copy"
            and record.status not in {"completed", "skipped"}
            and (record.publication == "never_attempted" or destination_entry is None)
        )
        return (
            EndpointInspection(
                record.id,
                record.source_uri,
                record.destination_uri,
                source_entry,
                destination_entry,
                eligible,
            ),
            source,
            destination,
        )

    async def _recheck(self, tid: str) -> EndpointInspection:
        record = self._record(tid)
        self._eligibility.pop(tid, None)
        inspection, _, _ = await self._inspect(record)
        if not self._closed:
            self._eligibility[tid] = inspection
            self._notify("inspection")
        return inspection

    async def _retry(self, tid: str, decide_conflict: DecideConflict) -> str | None:
        record = self._record(tid)
        if record.operation != "copy" or record.status in {"completed", "skipped"}:
            raise RecoveryRefused("invalid_request", "Only unfinished copies can be retried.")
        evidence = self._eligibility.get(tid)
        if record.publication != "never_attempted" and (
            evidence is None or not evidence.retry_eligible
        ):
            raise RecoveryRefused(
                "invalid_request",
                "Recheck the original endpoints before retrying this uncertain copy.",
            )
        initial, _, _ = await self._inspect(record)
        if evidence is not None and evidence != initial:
            self._eligibility.pop(tid, None)
            raise RecoveryRefused(
                "conflict", "The original endpoints changed. Recheck before retrying."
            )
        if record.publication != "never_attempted" and initial.destination is not None:
            raise RecoveryRefused(
                "conflict", "The uncertain destination still exists. Retry is unavailable."
            )
        assert record.destination_connection is not None
        assert record.destination_uri is not None
        assert initial.source is not None
        plan = RetryPlan(
            tid,
            record.source_connection,
            record.destination_connection,
            record.source_uri,
            record.destination_uri,
            initial.source,
            initial.destination,
        )
        decision = await decide_conflict(plan)
        if decision is None:
            return None
        if not isinstance(decision, ConflictResolution):
            raise RecoveryRefused("invalid_request", "A fresh conflict decision is required.")
        if self._closed:
            raise RecoveryRefused("cancelled", "Transfer recovery is closed.")
        if self._record(tid) != record:
            raise RecoveryRefused(
                "invalid_request", "This transfer changed while awaiting confirmation."
            )
        current, source, destination = await self._inspect(record)
        if current != initial:
            self._eligibility.pop(tid, None)
            raise RecoveryRefused(
                "conflict", "The original endpoints changed. Recheck before retrying."
            )
        assert destination is not None
        descriptor = TransferHistoryDescriptor(
            "copy",
            record.source_connection,
            record.destination_connection,
            record.source_uri,
            record.destination_uri,
            initial.source.size,
        )
        new_id = None
        try:
            new_id = await self.runtime.begin(
                source_uri=record.source_uri,
                destination_uri=record.destination_uri,
                bytes_total=initial.source.size,
                descriptor=descriptor,
            )
            self.runtime.progress(
                new_id,
                TransferState.PENDING,
                0,
                initial.source.size,
                record.source_uri,
                record.destination_uri,
            )
            before_publication, file_progress = self.runtime.copy_hooks(
                new_id,
                original_path(record.source_uri),
                directory=initial.source.kind is EntryKind.DIRECTORY,
            )
            copier = CrossFsCopy(
                source=source.provider,
                destination=destination.provider,
                before_publication=before_publication,
                file_progress_transform=file_progress,
                before_backup=self.runtime.backup_hook(new_id),
            )
            if await self.runtime.run_one(
                operation=copier.copy,
                src_path=original_path(record.source_uri),
                dst_path=original_path(record.destination_uri),
                on_conflict=decision,
                transfer_id=new_id,
                bytes_total=initial.source.size,
            ):
                await self.runtime.complete(new_id, initial.source.size or 0, initial.source.size)
            self._eligibility.pop(tid, None)
        except Exception as error:
            reason = (
                "persistence_error"
                if isinstance(error, HistoryWriteError)
                else failure_reason(error)
            )
            message = (
                "Transfer history could not be saved."
                if reason == "persistence_error"
                else "The new copy could not be completed."
            )
            if isinstance(error, ConnectionProtectedError):
                message = PROTECTED_MESSAGE
            raise RecoveryRefused(reason, message) from None
        finally:
            if new_id is not None:
                self.runtime.release(new_id)
        await self.load()
        return new_id

    def dispose(self) -> None:
        """Release observers; the app awaits shutdown before normal disposal."""
        self._closed = True
        self._history_sub.dispose()
        self._history.dispose()
        for operation in tuple(self._operations):
            operation.cancel()
        self.runtime.dispose()
        self._close_observable()

    async def shutdown(self) -> None:
        self._closed = True
        self._history_sub.dispose()
        self._history.dispose()
        operations = tuple(self._operations)
        for operation in operations:
            operation.cancel()
        await self.runtime.shutdown()
        for operation in operations:
            while not operation.done():
                with contextlib.suppress(Exception, asyncio.CancelledError):
                    await asyncio.shield(operation)
        self.runtime.dispose()
        self._close_observable()
