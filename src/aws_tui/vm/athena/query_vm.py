from __future__ import annotations

import asyncio
import hashlib
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from typing import Any, Final
from uuid import uuid4

import anyio
from vmx import (
    AsyncRelayCommand,
    Dispatcher,
    Message,
    MessageHub,
)

from aws_tui.domain.athena_runner import AthenaQueryRunner
from aws_tui.domain.filesystem import (
    PermissionDeniedError,
    ProviderError,
    ValidationError,
)
from aws_tui.domain.query import (
    AthenaQueryError,
    QueryContext,
    QueryExecutionDetail,
    QueryExecutionRef,
    QueryState,
    QueryStatistics,
)
from aws_tui.domain.sql_policy import QueryRejectedError, ReadOnlySqlPolicy
from aws_tui.infra.athena_draft_store import SqlDraft
from aws_tui.vm._component import IsolatedComponentVM
from aws_tui.vm.athena._domain_validation import (
    optional_exact_string,
    valid_athena_query_error,
    valid_query_context,
    valid_query_execution_ref,
    valid_query_statistics,
)
from aws_tui.vm.athena._errors import map_provider_error, map_unexpected_error
from aws_tui.vm.athena.drafts_vm import (
    SHUTDOWN_SECONDS,
    AthenaDraftSession,
    AthenaDraftSessionSnapshot,
    DraftState,
    valid_draft_session_snapshot,
)
from aws_tui.vm.athena.results_vm import AthenaResultsSnapshot, AthenaResultsVM
from aws_tui.vm.file_manager.pane_vm import PaneState
from aws_tui.vm.service_diagnostics import report_unexpected_service_error

_logger = logging.getLogger(__name__)

_QUERY_ERROR = "Athena query request failed"
_CONTEXT_ERROR = "Athena returned a query outside the active context"
#: Cap on refs awaiting a ``StopQueryExecution``. The map is drained by
#: iterating all of it, and that drain runs on every cancel, every context
#: change and on shutdown -- under the lifecycle, page and content-host
#: locks. Unbounded, an IAM role without ``athena:StopQueryExecution``
#: turned the Nth cancel into N sequential failing round trips with all
#: navigation frozen behind them.
_MAX_PENDING_CLEANUP_REFS: Final[int] = 32

_SNAPSHOT_ERROR = "Athena query snapshot is invalid"
_TERMINAL_QUERY_STATES = frozenset(
    {
        QueryState.SUCCEEDED,
        QueryState.FAILED,
        QueryState.CANCELLED,
    }
)
_EMPTY_STATISTICS = QueryStatistics(None, None, None, None, None, False)

Sleep = Callable[[float], Awaitable[None]]


class _QueryContextMismatchError(Exception):
    pass


@dataclass(frozen=True, slots=True)
class AthenaEditorSnapshot:
    context: QueryContext = field(repr=False)
    sql: str = field(repr=False)
    draft: AthenaDraftSessionSnapshot | None = field(repr=False)
    recovery_guard: bool = field(repr=False)


@dataclass(frozen=True, slots=True)
class AthenaQuerySnapshot:
    context: QueryContext = field(repr=False)
    sql: str = field(repr=False)
    validation_error: str | None = field(repr=False)
    execution_ref: QueryExecutionRef | None = field(repr=False)
    state: QueryState | None = field(repr=False)
    statistics: QueryStatistics = field(repr=False)
    query_error: AthenaQueryError | None = field(repr=False)
    state_reason: str | None = field(repr=False)
    output_location: str | None = field(repr=False)
    engine_version: str | None = field(repr=False)
    pane_state: PaneState = field(repr=False)
    error_text: str | None = field(repr=False)
    results: AthenaResultsSnapshot = field(repr=False)
    draft: AthenaDraftSessionSnapshot | None = field(default=None, repr=False)
    draft_recovery_guard: bool = field(default=False, repr=False)


class AthenaQueryVM(IsolatedComponentVM):
    def __init__(
        self,
        *,
        client: Any,
        policy: ReadOnlySqlPolicy,
        runner: AthenaQueryRunner | None = None,
        context: QueryContext,
        hub: MessageHub[Message],
        dispatcher: Dispatcher,
        sleep: Sleep = anyio.sleep,
        draft_session: AthenaDraftSession | None = None,
        validate_draft_execution: Callable[[QueryContext], Awaitable[bool]] | None = None,
        drafts_enabled: Callable[[], bool] | None = None,
        execution_context_available: Callable[[], bool] | None = None,
        reuse_unavailable_reason: Callable[[], str | None] | None = None,
    ) -> None:
        super().__init__(name="athena.query", hub=hub, dispatcher=dispatcher)
        self._draft_session = draft_session
        self._draft_recovery_guard = False
        self._draft_recovery_guard_revision = 0
        self._validate_draft_execution = validate_draft_execution
        self._drafts_enabled = drafts_enabled or (lambda: False)
        self._execution_context_available = execution_context_available or (lambda: True)
        self._reuse_unavailable_reason = reuse_unavailable_reason or (lambda: None)
        self._reuse_enabled = False
        self._reuse_max_age_minutes = 60
        self._snapshot_reuse_options_changed = False
        self._request_intent_key: str | None = None
        self._request_intent_token: str | None = None
        self._last_execution_available = self._execution_context_available()
        self._client = client
        self._runner = runner or AthenaQueryRunner(
            client,
            policy,
            sleep=sleep,
        )
        self._context = context
        self._hub: MessageHub[Message] = hub
        self._shutdown_started = False
        self._input_admission_closed = False
        self._shutdown_complete = False
        self._lifecycle_transition = False
        self._transition_lock = asyncio.Lock()
        self._results = AthenaResultsVM(
            client=client,
            context=context,
            hub=hub,
            dispatcher=dispatcher,
        )
        self._generation = 0
        self._execution_task: asyncio.Task[None] | None = None
        self._submission_task: asyncio.Task[QueryExecutionRef] | None = None
        self._submission_finalizers: set[asyncio.Task[None]] = set()
        self._pending_cleanup_refs: dict[str, QueryExecutionRef] = {}
        self._owns_active_query = False
        self._busy = False
        self._is_submitting = False
        self._is_context_resolving = False
        self._sql = ""
        self._editor_revision = 0
        self._validation_error: str | None = None
        self._execution_ref: QueryExecutionRef | None = None
        self._state: QueryState | None = None
        self._statistics = _EMPTY_STATISTICS
        self._query_error: AthenaQueryError | None = None
        self._state_reason: str | None = None
        self._output_location: str | None = None
        self._engine_version: str | None = None
        self._pane_state = PaneState.EMPTY
        self._error_text: str | None = None
        self._execute_command: AsyncRelayCommand = (
            AsyncRelayCommand.builder()
            .predicate(self._can_execute)
            .triggers(self.on_property_changed)
            .task(self._run_execution)
            .build()
        )
        self._cancel_command: AsyncRelayCommand = (
            AsyncRelayCommand.builder()
            .predicate(self._can_interrupt)
            .triggers(self.on_property_changed)
            .task(self._cancel_active)
            .build()
        )

        self._draft_subscription = (
            draft_session.on_property_changed.subscribe(self._draft_changed)
            if draft_session is not None
            else None
        )

    def _draft_changed(self, _property_name: str) -> None:
        self._publish("draft_state", "draft_error_text", "draft_execution_blocked")

    @property
    def draft_state(self) -> DraftState:
        return self._draft_session.state if self._draft_session is not None else "off"

    @property
    def draft_error_text(self) -> str | None:
        return self._draft_session.error_text if self._draft_session is not None else None

    @property
    def draft_recovery_guard(self) -> bool:
        return self._draft_recovery_guard

    @property
    def draft_recovery_guard_revision(self) -> int:
        """Changes on every guard change, so a caller can tell a later one apart."""
        return self._draft_recovery_guard_revision

    def set_draft_recovery_guard(self, blocked: bool) -> None:
        self._draft_recovery_guard = blocked
        self._draft_recovery_guard_revision += 1
        self._publish("draft_execution_blocked")

    @property
    def draft_execution_blocked(self) -> bool:
        session = self._draft_session
        if not self._drafts_enabled():
            return False
        return self._draft_recovery_guard or (
            session is not None
            and bool(self._sql.strip())
            and (
                session.state == "context_required"
                or (session.bound_context is not None and session.bound_context != self._context)
            )
        )

    def install_draft_sql(self, record: SqlDraft) -> None:
        # Caller owns the lifecycle guard; recovery acknowledges SQL without an edit/save.
        if (
            self._is_disposed()
            or self._shutdown_started
            or self._input_admission_closed
            or self._draft_session is None
            or record.context != self._context.cache_key
        ):
            raise ValueError("Draft context is unavailable")
        self._sql = record.sql
        self._editor_revision += 1
        self._validation_error = None
        self._draft_session.recovered(record)
        self._publish("sql")
        self._publish("validation_error")
        self._publish("draft_state")

    def stage_table_document(self, sql: str) -> None:
        """Publish accepted table SQL without saving it under an unresolved origin."""
        if (
            self._is_disposed()
            or self._shutdown_started
            or self._input_admission_closed
            or self._snapshot_export_is_busy()
        ):
            return
        self._editor_revision += int(sql != self._sql)
        self._sql = sql
        self._validation_error = None
        if self._draft_session is not None:
            self._draft_session.replace_document(sql, self._context, pending=True)
        self._publish("sql")
        self._publish("validation_error")

    def bind_table_document(
        self, *, expected_sql: str, expected_context: QueryContext, expected_editor_revision: int
    ) -> bool:
        """Bind an accepted, resolved table document; ordinary edits keep their origin."""

        def current() -> bool:
            task = asyncio.current_task()
            return (
                not self._is_disposed()
                and not self._shutdown_started
                and not self._input_admission_closed
                and not self._snapshot_export_is_busy()
                and not (task is not None and task.cancelling())
                and self._sql == expected_sql
                and self._context == expected_context
                and self._editor_revision == expected_editor_revision
            )

        if not current():
            return False
        if self._draft_session is not None:
            self._draft_session.replace_document(expected_sql, expected_context)
        return current()

    @property
    def context(self) -> QueryContext:
        return self._context

    @property
    def reuse_enabled(self) -> bool:
        return self._reuse_enabled

    @property
    def reuse_max_age_minutes(self) -> int:
        return self._reuse_max_age_minutes

    @property
    def reuse_unavailable_reason(self) -> str | None:
        return self._reuse_unavailable_reason()

    def set_reuse_options(self, *, enabled: bool, max_age_minutes: int) -> None:
        if self._is_disposed() or self._shutdown_started or self._input_admission_closed:
            raise ValidationError("Query options are unavailable")
        if type(enabled) is not bool:
            raise ValidationError("Result reuse must be enabled or disabled")
        if type(max_age_minutes) is not int or not 0 <= max_age_minutes <= 10080:
            raise ValidationError("Reuse age must be an integer from 0 through 10080 minutes")
        reason = self.reuse_unavailable_reason
        if enabled and reason is not None:
            raise ValidationError(reason)
        if (enabled, max_age_minutes) == (self._reuse_enabled, self._reuse_max_age_minutes):
            return
        self._reuse_enabled = enabled
        self._reuse_max_age_minutes = max_age_minutes
        self._forget_request_intent()
        self._publish("reuse_options")

    def _forget_request_intent(self) -> None:
        self._request_intent_key = None
        self._request_intent_token = None

    def _reset_reuse_options(self, *, notify: bool = True) -> bool:
        changed = self._reuse_enabled or self._reuse_max_age_minutes != 60
        self._reuse_enabled = False
        self._reuse_max_age_minutes = 60
        self._forget_request_intent()
        if changed and notify:
            self._publish("reuse_options")
        return changed

    @property
    def runner(self) -> AthenaQueryRunner:
        return self._runner

    @property
    def sql(self) -> str:
        return self._sql

    @property
    def validation_error(self) -> str | None:
        return self._validation_error

    @property
    def execution_ref(self) -> QueryExecutionRef | None:
        return self._execution_ref

    @property
    def state(self) -> QueryState | None:
        return self._state

    @property
    def statistics(self) -> QueryStatistics:
        return self._statistics

    @property
    def query_error(self) -> AthenaQueryError | None:
        return self._query_error

    @property
    def state_reason(self) -> str | None:
        return self._state_reason

    @property
    def output_location(self) -> str | None:
        return self._output_location

    @property
    def engine_version(self) -> str | None:
        return self._engine_version

    @property
    def pane_state(self) -> PaneState:
        return self._pane_state

    @property
    def error_text(self) -> str | None:
        return self._error_text

    @property
    def is_submitting(self) -> bool:
        return self._is_submitting

    @property
    def is_executing(self) -> bool:
        return self._busy

    @property
    def is_context_resolving(self) -> bool:
        return self._is_context_resolving

    @property
    def owns_active_query(self) -> bool:
        return self._owns_active_query

    @property
    def results(self) -> AthenaResultsVM:
        return self._results

    @property
    def execute_command(self) -> AsyncRelayCommand:
        return self._execute_command

    @property
    def cancel_command(self) -> AsyncRelayCommand:
        return self._cancel_command

    def _on_construct(self) -> None:
        super()._on_construct()
        self._complete_lifecycle_hook_after(
            self._transition_children((self._results,), construct=True)
        )

    def _on_destruct(self) -> None:
        super()._on_destruct()
        self._complete_lifecycle_hook_after(
            self._transition_children((self._results,), construct=False)
        )

    @property
    def editor_revision(self) -> int:
        """Monotonic ownership token for edits and installed editor snapshots."""
        return self._editor_revision

    def set_sql(self, sql: str) -> None:
        if (
            self._is_disposed()
            or self._shutdown_started
            or self._input_admission_closed
            or sql == self._sql
        ):
            return
        self._sql = sql
        self._editor_revision += 1
        self._validation_error = None
        if self._draft_session is not None:
            self._draft_session.edited(sql, self._context)
        self._publish("sql")
        self._publish("validation_error")

    def close_input_admission(self) -> None:
        """Close editor intake synchronously before outgoing shutdown can yield."""
        self._input_admission_closed = True

    def begin_context_resolution(self) -> None:
        if (
            self._is_disposed()
            or self._shutdown_started
            or self._input_admission_closed
            or self._is_context_resolving
        ):
            return
        self._is_context_resolving = True
        self._publish("is_context_resolving")

    def end_context_resolution(self) -> None:
        if not self._is_context_resolving:
            return
        self._is_context_resolving = False
        self._publish("is_context_resolving")

    def export_snapshot(self) -> AthenaQuerySnapshot:
        if self._is_disposed() or self._shutdown_started or self._input_admission_closed:
            raise ValueError("Athena query is unavailable")
        if self._snapshot_export_is_busy():
            raise ValueError("Athena query is busy")
        snapshot = AthenaQuerySnapshot(
            context=self._context,
            sql=self._sql,
            validation_error=self._validation_error,
            execution_ref=self._execution_ref,
            state=self._state,
            statistics=self._statistics,
            query_error=self._query_error,
            state_reason=self._state_reason,
            output_location=self._output_location,
            engine_version=self._engine_version,
            pane_state=self._pane_state,
            error_text=self._error_text,
            results=self._results.export_snapshot(),
            draft=self._draft_session.export_snapshot() if self._draft_session else None,
            draft_recovery_guard=self._draft_recovery_guard,
        )
        if not self.snapshot_is_valid(snapshot, self._context):
            raise ValueError(_SNAPSHOT_ERROR)
        return snapshot

    def export_editor_snapshot(self) -> AthenaEditorSnapshot:
        if (
            self._is_disposed()
            or self._shutdown_started
            or self._input_admission_closed
            or self._snapshot_export_is_busy()
        ):
            raise ValueError("Athena editor is unavailable")
        return AthenaEditorSnapshot(
            self._context,
            self._sql,
            self._draft_session.export_snapshot() if self._draft_session else None,
            self._draft_recovery_guard,
        )

    def install_editor_snapshot(
        self, snapshot: AthenaEditorSnapshot, *, notify: bool = True
    ) -> None:
        if (
            self._is_disposed()
            or self._shutdown_started
            or self._input_admission_closed
            or self._snapshot_export_is_busy()
            or not _valid_editor_snapshot(snapshot)
            or snapshot.context.connection_name != self._context.connection_name
            or snapshot.context.region != self._context.region
        ):
            raise ValueError("Athena editor provenance is unavailable")
        self._install_editor(snapshot)
        if notify:
            self._publish("sql")
            self._draft_changed("")

    def _install_editor(self, snapshot: AthenaEditorSnapshot) -> None:
        if not self.can_restore_draft_provenance(snapshot.draft):
            raise ValueError("Athena editor provenance is unavailable")
        if self._draft_session is not None and snapshot.draft is not None:
            self._draft_session.install_snapshot(snapshot.draft, context=self._context)
        self._sql = snapshot.sql
        self._editor_revision += 1
        self._draft_recovery_guard = snapshot.recovery_guard or self._draft_recovery_guard
        self._draft_recovery_guard_revision += 1

    def can_restore_draft_provenance(self, draft: AthenaDraftSessionSnapshot | None) -> bool:
        return (self._draft_session is None) == (draft is None) and (
            self._draft_session is None or self._draft_session.is_available
        )

    async def restore_snapshot(self, snapshot: AthenaQuerySnapshot) -> None:
        prepared = _prepare_query_snapshot(snapshot, self._context)
        del snapshot
        if self._is_disposed() or self._shutdown_started or self._input_admission_closed:
            raise ValueError("Athena query is unavailable")
        if prepared is None:
            raise ValueError(_SNAPSHOT_ERROR)
        if prepared.context != self._context:
            raise ValueError("Athena query snapshot does not match the active context")
        if not self.can_restore_draft_provenance(prepared.draft):
            raise ValueError("Athena editor provenance is unavailable")
        generation = self._generation
        async with self.snapshot_restore_guard(generation):
            self._install_snapshot(prepared)
            self._notify_snapshot_restored()

    @property
    def snapshot_generation(self) -> int:
        return self._generation

    @asynccontextmanager
    async def snapshot_restore_guard(self, expected_generation: int) -> AsyncIterator[None]:
        async with self._transition_lock:
            if (
                self._is_disposed()
                or self._shutdown_started
                or self._input_admission_closed
                or expected_generation != self._generation
                or self._snapshot_export_is_busy()
            ):
                raise ValueError("Athena snapshot restore is unavailable")
            yield

    def _install_snapshot(self, snapshot: AthenaQuerySnapshot) -> None:
        prepared = _prepare_query_snapshot(snapshot, snapshot.context)
        if prepared is None:
            raise ValueError(_SNAPSHOT_ERROR)
        if not self.can_restore_draft_provenance(prepared.draft):
            raise ValueError("Athena editor provenance is unavailable")
        self._context = prepared.context
        self._snapshot_reuse_options_changed = self._reset_reuse_options(notify=False)
        self._results._install_snapshot(prepared.results, context=prepared.context)
        self._generation += 1
        self._install_editor(
            AthenaEditorSnapshot(
                prepared.context, prepared.sql, prepared.draft, prepared.draft_recovery_guard
            )
        )
        self._validation_error = prepared.validation_error
        self._execution_ref = prepared.execution_ref
        self._state = prepared.state
        self._statistics = prepared.statistics
        self._query_error = prepared.query_error
        self._state_reason = prepared.state_reason
        self._output_location = prepared.output_location
        self._engine_version = prepared.engine_version
        self._pane_state = prepared.pane_state
        self._error_text = prepared.error_text
        self._owns_active_query = False
        self._busy = False
        self._is_submitting = False

    def _notify_snapshot_restored(self) -> None:
        reuse_changed = self._snapshot_reuse_options_changed
        self._snapshot_reuse_options_changed = False
        self._results._notify_snapshot_restored()
        self._publish("sql")
        self._publish("validation_error")
        self._notify_execution()
        self._publish("is_executing")
        if reuse_changed:
            self._publish("reuse_options")
        if self._draft_session is not None or self._draft_recovery_guard:
            self._draft_changed("")

    @staticmethod
    def snapshot_is_valid(
        snapshot: object,
        expected_context: QueryContext,
    ) -> bool:
        return _prepare_query_snapshot(snapshot, expected_context) is not None

    @staticmethod
    def _snapshot_structure_is_valid(
        snapshot: AthenaQuerySnapshot,
        expected_context: QueryContext,
    ) -> bool:
        # Results opened from the History view belong to a different execution
        # than anything this query VM ran -- ``AthenaPageVM.results`` *is*
        # ``AthenaPageVM.query.results`` -- so they must not be judged against
        # ``execution_ref``. Without this, viewing history results once made
        # every later ``export_snapshot`` raise, and ``app.py`` turned that into
        # a permanent "finish the active Athena operation before switching
        # services" refusal of the Athena->Glue handoff.
        history_results = snapshot.results.from_history
        if (
            not valid_query_context(expected_context)
            or not valid_query_context(snapshot.context)
            or snapshot.context != expected_context
            or type(snapshot.sql) is not str
            or not optional_exact_string(snapshot.validation_error)
            or not optional_exact_string(snapshot.state_reason)
            or not optional_exact_string(snapshot.output_location)
            or not optional_exact_string(snapshot.engine_version)
            or not optional_exact_string(snapshot.error_text)
            or type(snapshot.pane_state) is not PaneState
            or not valid_query_statistics(snapshot.statistics)
            or not valid_athena_query_error(snapshot.query_error)
            or not AthenaResultsVM.snapshot_is_valid(snapshot.results)
            or type(snapshot.draft_recovery_guard) is not bool
            or (
                snapshot.draft is not None
                and not valid_draft_session_snapshot(snapshot.draft, sql=snapshot.sql)
            )
        ):
            return False
        if snapshot.execution_ref is not None and (
            not valid_query_execution_ref(snapshot.execution_ref)
            or not AthenaQueryVM._ref_matches_context(
                snapshot.execution_ref,
                snapshot.context,
            )
        ):
            return False
        if snapshot.state is not None and type(snapshot.state) is not QueryState:
            return False
        if snapshot.state in {QueryState.QUEUED, QueryState.RUNNING}:
            return False
        if snapshot.execution_ref is None:
            # A submission interrupted before ``start_query`` returned an id is
            # legitimately CANCELLED with no ref. Any other state without a ref
            # is incoherent.
            if snapshot.state not in (None, QueryState.CANCELLED):
                return False
            if (
                snapshot.statistics != _EMPTY_STATISTICS
                or snapshot.query_error is not None
                or snapshot.state_reason is not None
                or snapshot.output_location is not None
                or snapshot.engine_version is not None
                or (snapshot.results.execution_id is not None and not history_results)
            ):
                return False
            if snapshot.pane_state is PaneState.LOADING:
                return False
            if snapshot.pane_state in {
                PaneState.AUTH_REQUIRED,
                PaneState.FORBIDDEN,
                PaneState.UNREACHABLE,
                PaneState.ERROR,
            }:
                return snapshot.error_text is not None and bool(snapshot.error_text)
            return snapshot.error_text is None
        if snapshot.state not in _TERMINAL_QUERY_STATES:
            return False
        if snapshot.pane_state is not PaneState.IDLE or snapshot.error_text is not None:
            cancelled_with_reported_stop_failure = (
                snapshot.state is QueryState.CANCELLED
                and bool(snapshot.error_text)
                and snapshot.pane_state
                in {
                    PaneState.AUTH_REQUIRED,
                    PaneState.FORBIDDEN,
                    PaneState.UNREACHABLE,
                    PaneState.ERROR,
                }
            )
            if not cancelled_with_reported_stop_failure:
                return False
            return snapshot.query_error is None and (
                snapshot.results.execution_id is None or history_results
            )
        if snapshot.state is QueryState.SUCCEEDED:
            return snapshot.query_error is None and (
                history_results
                or snapshot.results.execution_id == snapshot.execution_ref.execution_id
            )
        if snapshot.results.execution_id is not None and not history_results:
            return False
        return not (snapshot.state is QueryState.CANCELLED and snapshot.query_error is not None)

    def _snapshot_export_is_busy(self) -> bool:
        return (
            self._lifecycle_transition
            or self._busy
            or self._is_submitting
            or self._owns_active_query
            or (self._execution_task is not None and not self._execution_task.done())
            or (self._submission_task is not None and not self._submission_task.done())
        )

    async def set_context(self, context: QueryContext) -> None:
        if (
            self._is_disposed()
            or self._shutdown_started
            or self._input_admission_closed
            or context == self._context
        ):
            return
        async with self._transition_lock:
            if (
                self._is_disposed()
                or self._shutdown_started
                or self._input_admission_closed
                or context == self._context
            ):
                return
            self._lifecycle_transition = True
            self._generation += 1
            if self._owns_active_query and self._execution_ref is not None:
                self._retain_cleanup(self._execution_ref)
            self._owns_active_query = False
            self._context = context
            self._reset_reuse_options()
            if self._draft_session is not None:
                self._draft_session.context_changed(context)
            self._results.set_context(context)
            self._reset_execution_state()
            self._publish("context")
            self._execute_command.cancel()
            cancelled = False
            cleanup = asyncio.create_task(
                self._finish_context_transition(),
                name="athena-context-transition-cleanup",
            )
            try:
                while not cleanup.done():
                    try:
                        await asyncio.shield(cleanup)
                    except asyncio.CancelledError:
                        cancelled = True
                cleanup.result()
            finally:
                self._lifecycle_transition = False
                self._publish("is_executing")
            if cancelled:
                raise asyncio.CancelledError

    async def execute(self) -> None:
        if (
            not self._execute_command.can_execute()
            and not self._is_disposed()
            and not self._shutdown_started
            and not self._input_admission_closed
            and not self._busy
            and bool(self._sql.strip())
        ):
            try:
                self._validate()
            except QueryRejectedError as exc:
                self._validation_error = str(exc)
                self._publish("validation_error")
            return
        await self._execute_command.execute_async()

    async def cancel(self) -> None:
        if self._cancel_command.can_execute():
            await self._cancel_command.execute_async()

    async def shutdown(self) -> None:
        async with self._transition_lock:
            if self._shutdown_complete:
                return
            self._shutdown_started = True
            self._lifecycle_transition = True
            self._generation += 1
            self._results.clear()
            ref = self._execution_ref
            if self._owns_active_query and ref is not None:
                self._retain_cleanup(ref)
            self._owns_active_query = False
            self._publish("owns_active_query")
            self._execute_command.cancel()
            await self._drain_execution_task()
            await self._drain_submission_finalizers()
            await self._stop_pending_cleanup(report_error=True)
            await self._results.shutdown()
            self._is_submitting = False
            if self._draft_session is not None:
                await self._draft_session.flush(
                    deadline=asyncio.get_running_loop().time() + SHUTDOWN_SECONDS
                )
            self._shutdown_complete = True
            self._publish("is_executing")
            self._publish("is_submitting")

    def _on_dispose(self) -> None:
        self._generation += 1
        if self._draft_subscription is not None:
            self._draft_subscription.dispose()
        if self._draft_session is not None:
            self._draft_session.detach()
        self._cancel_command.dispose()
        self._execute_command.dispose()
        self._results.dispose()

    async def _draft_preflight(self, generation: int) -> bool:
        if not self._drafts_enabled():
            return True
        session = self._draft_session
        if (
            session is None
            or self.draft_execution_blocked
            or self._validate_draft_execution is None
        ):
            return False
        captured_context = self._context
        captured_editor_revision = session.editor_revision
        try:
            allowed = await self._validate_draft_execution(captured_context)
        except Exception:
            return False
        return (
            allowed
            and self._drafts_enabled()
            and generation == self._generation
            and not self._is_disposed()
            and not self._shutdown_started
            and not self._input_admission_closed
            and captured_context == self._context
            and captured_editor_revision == session.editor_revision
            and not self.draft_execution_blocked
        )

    async def _run_execution(self) -> None:
        if self._is_disposed() or self._shutdown_started or self._input_admission_closed:
            return
        task = asyncio.current_task()
        if task is None:
            return
        self._execution_task = task
        self._set_busy(True)
        generation = self._generation + 1
        self._generation = generation
        try:
            if not await self._draft_preflight(generation):
                if generation == self._generation:
                    self._validation_error = "Draft context is unavailable or changed."
                    self._publish("validation_error")
                return
            try:
                normalized_sql = self._validate()
            except QueryRejectedError as exc:
                if generation == self._generation:
                    self._validation_error = str(exc)
                    self._publish("validation_error")
                return
            submission_context = self._context
            reuse_age = self._reuse_max_age_minutes if self._reuse_enabled else None
            intent_key = hashlib.sha256(
                repr(
                    (submission_context.cache_key, normalized_sql, self._editor_revision, reuse_age)
                ).encode()
            ).hexdigest()
            if self._request_intent_key != intent_key or self._request_intent_token is None:
                self._request_intent_key = intent_key
                self._request_intent_token = _request_token(submission_context)
            request_token = self._request_intent_token
            if not await self._retire_owned_query_before_run(generation):
                return
            self._reset_execution_state()
            self._validation_error = None
            self._is_submitting = True
            self._pane_state = PaneState.LOADING
            self._publish("validation_error")
            self._publish("is_submitting")
            self._publish("pane_state")

            async def submit_current_query() -> QueryExecutionRef:
                # Context/shutdown can acquire the retirement lock before this
                # scheduled task runs. Fence the actual provider dispatch too.
                if not self._execution_request_is_current(generation):
                    raise asyncio.CancelledError
                if reuse_age is not None:
                    reason = self.reuse_unavailable_reason
                    if reason is not None:
                        raise ValidationError(reason)
                    return await self._runner.start(
                        normalized_sql,
                        submission_context,
                        request_token=request_token,
                        result_reuse_max_age_minutes=reuse_age,
                    )
                return await self._runner.start(
                    normalized_sql,
                    submission_context,
                    request_token=request_token,
                )

            submission_task = asyncio.create_task(submit_current_query())
            self._submission_task = submission_task
            try:
                ref = await asyncio.shield(submission_task)
            except asyncio.CancelledError:
                finalizer = asyncio.create_task(
                    self._finalize_cancelled_submission(submission_task)
                )
                self._submission_finalizers.add(finalizer)
                finalizer.add_done_callback(self._submission_finalizers.discard)
                await asyncio.shield(finalizer)
                current = asyncio.current_task()
                if current is None or current.cancelling() == 0:
                    # The gate retired the submission; this caller was not cancelled, so
                    # the cancellation is not propagated and the pane must not stay LOADING.
                    if generation == self._generation and self._pane_state is PaneState.LOADING:
                        self._pane_state = PaneState.EMPTY
                        self._publish("pane_state")
                    return
                raise
            except ProviderError as exc:
                if generation == self._generation:
                    self._apply_provider_error(exc)
                return
            except Exception as exc:
                if generation == self._generation:
                    self._apply_unexpected_error("start_query", exc)
                return
            finally:
                if generation == self._generation:
                    self._is_submitting = False
                    self._publish("is_submitting")
                if self._submission_task is submission_task:
                    self._submission_task = None
            if generation != self._generation or self._is_disposed():
                await self._stop_stale_submission(ref)
                return
            if self._request_intent_token == request_token:
                self._forget_request_intent()
            if not self._ref_matches_context(ref, self._context):
                await self._reject_out_of_context(ref, generation)
                return
            self._execution_ref = ref
            self._owns_active_query = True
            self._state = QueryState.QUEUED
            self._pane_state = PaneState.IDLE
            self._notify_execution()
            try:
                await self._poll(ref, generation)
            except asyncio.CancelledError:
                raise
            except _QueryContextMismatchError:
                if generation == self._generation:
                    await self._reject_out_of_context(ref, generation)
            except ProviderError as exc:
                if generation == self._generation:
                    self._apply_provider_error(exc)
            except Exception as exc:
                if generation == self._generation:
                    self._apply_unexpected_error("get_query_execution", exc)
        finally:
            if self._execution_task is task:
                self._execution_task = None
            self._set_busy(False)

    def _execution_request_is_current(self, generation: int) -> bool:
        return (
            generation == self._generation
            # Stop may be waiting for the retirement lock, and a provider may
            # suppress task cancellation while completing its Stop request.
            and not self._cancel_command.is_executing
            and self._execution_task is not None
            and not self._execution_task.cancelling()
            and not self._is_disposed()
            and not self._shutdown_started
            and not self._input_admission_closed
            and not self._lifecycle_transition
            and not self._is_context_resolving
            and not self.draft_execution_blocked
            and self._execution_context_available()
        )

    async def _retire_owned_query_before_run(self, generation: int) -> bool:
        # A failed status read does not settle the remote execution. Serialize
        # replacement with Stop/context/shutdown rather than resetting its ID.
        async with self._transition_lock:
            if not self._execution_request_is_current(generation):
                return False
            ref = self._execution_ref
            if self._owns_active_query and ref is not None:
                if not await self._try_stop(ref):
                    return False
                self._owns_active_query = False
                self._state = QueryState.CANCELLED
                self._notify_execution()
            # VMx schedules command cancellation onto the loop. Let an observer's
            # cancellation of this rerun arrive before submitting its replacement.
            await asyncio.sleep(0)
            return self._execution_request_is_current(generation)

    def refresh_execution_availability(self) -> None:
        reason = self.reuse_unavailable_reason
        if self._reuse_enabled and reason is not None:
            self._reuse_enabled = False
            self._forget_request_intent()
            self._publish("reuse_options")
        available = self._execution_context_available()
        if available != self._last_execution_available:
            self._last_execution_available = available
            self._publish("execution_context_available")

    def _validate(self) -> str:
        if not self._execution_context_available():
            raise QueryRejectedError("Select an available enabled workgroup before running a query")
        try:
            return self._runner.validate(self._sql, self._context)
        except ProviderError as exc:
            raise QueryRejectedError(str(exc)) from None

    async def _poll(self, ref: QueryExecutionRef, generation: int) -> None:
        delay = 0.25
        while generation == self._generation and not self._is_disposed():
            detail = await self._runner.detail(ref, self._context)
            if generation != self._generation or self._is_disposed():
                return
            if not self._detail_matches_context(detail, ref):
                raise _QueryContextMismatchError
            self._apply_detail(detail)
            if detail.summary.state in _TERMINAL_QUERY_STATES:
                self._owns_active_query = False
                self._publish("owns_active_query")
                if detail.summary.state is QueryState.SUCCEEDED:
                    await self._results.load(ref.execution_id)
                    if generation != self._generation or self._is_disposed():
                        return
                return
            await self._runner.pause(delay)
            if generation != self._generation or self._is_disposed():
                return
            delay = min(delay * 2, 5.0)

    async def _cancel_active(self) -> None:
        async with self._transition_lock:
            if not self._can_interrupt():
                return
            ref = self._execution_ref
            if self._owns_active_query and ref is not None:

                def finished() -> bool:
                    # The poll takes no lock, so it can apply the final detail
                    # while the stop request is in flight.
                    return (
                        self._execution_ref == ref
                        and not self._owns_active_query
                        and self._state in _TERMINAL_QUERY_STATES
                    )

                stopped = await self._try_stop(ref, settled=finished)
                if finished():
                    # That final detail cleared any earlier stop error. The
                    # finished query keeps its state and its results.
                    return
                if not stopped:
                    return
                if self._error_text is not None:
                    # This stop landed, so the text of an earlier failed stop or
                    # failed status read is stale. A RUNNING tick may have
                    # returned the pane to IDLE already; a quick retry finds it
                    # still in the error state. A held cleanup stop that fails
                    # below reports a fresh error.
                    self._error_text = None
                    if self._pane_state in {
                        PaneState.AUTH_REQUIRED,
                        PaneState.FORBIDDEN,
                        PaneState.UNREACHABLE,
                        PaneState.ERROR,
                    }:
                        self._pane_state = PaneState.IDLE
                    self._publish("pane_state", "error_text")
            self._forget_request_intent()
            self._lifecycle_transition = True
            self._generation += 1
            self._owns_active_query = False
            self._state = QueryState.CANCELLED
            self._is_submitting = False
            self._results.clear()
            if ref is None:
                # Nothing was ever started, so there is no poll to settle the
                # pane. Leaving it LOADING showed an indefinite spinner for a
                # finished operation and made the snapshot unexportable.
                self._pane_state = PaneState.EMPTY
                self._publish("pane_state")
            self._publish("owns_active_query")
            self._publish("state")
            self._publish("is_submitting")
            self._execute_command.cancel()
            cleanup = asyncio.create_task(
                self._finish_cancel_transition(), name="athena-cancel-transition-cleanup"
            )
            cancelled = False
            try:
                while not cleanup.done():
                    try:
                        await asyncio.shield(cleanup)
                    except asyncio.CancelledError:
                        cancelled = True
                cleanup.result()
            finally:
                self._lifecycle_transition = False
                self._publish("is_executing")
            if cancelled:
                raise asyncio.CancelledError

    async def _try_stop(
        self,
        ref: QueryExecutionRef,
        *,
        report_error: bool = True,
        settled: Callable[[], bool] | None = None,
    ) -> bool:
        stopped, _retryable = await self._stop_outcome(
            ref, report_error=report_error, settled=settled
        )
        return stopped

    async def _stop_outcome(
        self,
        ref: QueryExecutionRef,
        *,
        report_error: bool = True,
        settled: Callable[[], bool] | None = None,
    ) -> tuple[bool, bool]:
        """Attempt the stop; report ``(stopped, worth_retrying)``.

        A failure is not reported when ``settled()`` is true: the query ended
        while the request was in flight, so there was nothing left to stop.

        Only a *permission* denial is permanent. The role either has
        ``athena:StopQueryExecution`` or it does not, and retrying it on every
        later drain multiplies the failures.

        An auth failure is NOT permanent, and treating it as one was a bug:
        ``AwsSession.client`` builds a fresh session per call, so an expired SSO
        token is re-read after the user runs ``aws sso login`` in another
        terminal -- design spec §7.4.4 "Flow 4 -- SSO token expires mid-session"
        describes exactly that recovery within one session. Dropping the ref
        there abandoned the stop permanently, leaving the query scanning, and
        billing, with nothing left to cancel it.
        """

        def reportable() -> bool:
            return report_error and (settled is None or not settled())

        try:
            await self._runner.stop(ref)
        except PermissionDeniedError as exc:
            if reportable():
                self._apply_provider_error(exc)
            return False, False
        except ProviderError as exc:
            if reportable():
                self._apply_provider_error(exc)
            return False, True
        except Exception as exc:
            if reportable():
                self._apply_unexpected_error("stop_query_execution", exc)
            return False, True
        return True, True

    async def _finalize_cancelled_submission(
        self,
        task: asyncio.Task[QueryExecutionRef],
    ) -> None:
        try:
            ref = await task
        except asyncio.CancelledError:
            return
        except Exception:
            return
        await self._stop_stale_submission(ref)

    async def _stop_stale_submission(self, ref: QueryExecutionRef) -> None:
        self._retain_cleanup(ref)
        if self._lifecycle_transition and not self._is_disposed():
            return
        await self._stop_retained_ref(ref, report_error=False)

    def _retain_cleanup(self, ref: QueryExecutionRef) -> None:
        self._pending_cleanup_refs[ref.execution_id] = ref
        while len(self._pending_cleanup_refs) > _MAX_PENDING_CLEANUP_REFS:
            # Oldest first: a ref this stale has already been retried on every
            # intervening cancel. Dropping it abandons a server-side stop, which
            # is strictly better than freezing navigation on a growing fan-out.
            abandoned = self._pending_cleanup_refs.pop(next(iter(self._pending_cleanup_refs)))
            _logger.warning(
                "athena query cleanup abandoned",
                extra={"execution_id": abandoned.execution_id, "cleanup_reason": "capacity"},
            )

    async def _stop_retained_ref(
        self,
        ref: QueryExecutionRef,
        *,
        report_error: bool,
    ) -> bool:
        stopped, retryable = await self._stop_outcome(ref, report_error=report_error)
        if stopped or not retryable:
            # A denial is permanent for this session's credentials: retrying it
            # on every later cancel only multiplies the failures.
            self._pending_cleanup_refs.pop(ref.execution_id, None)
            if not stopped:
                _logger.warning(
                    "athena query cleanup abandoned",
                    extra={"execution_id": ref.execution_id, "cleanup_reason": "permission_denied"},
                )
        return stopped

    async def _stop_pending_cleanup(self, *, report_error: bool) -> None:
        for ref in tuple(self._pending_cleanup_refs.values()):
            await self._stop_retained_ref(ref, report_error=report_error)

    async def _finish_context_transition(self) -> None:
        await self._drain_execution_task()
        await self._stop_pending_cleanup(report_error=False)

    async def _finish_cancel_transition(self) -> None:
        await self._drain_execution_task()
        await self._stop_pending_cleanup(report_error=True)

    async def _drain_execution_task(self) -> None:
        task = self._execution_task
        if task is not None and task is not asyncio.current_task():
            with suppress(asyncio.CancelledError):
                await task
        # VMx 3.23 runs command delegates in an inner task. The delegate can
        # finish before execute_async() clears command admission state.
        while self._execute_command.is_executing:
            await asyncio.sleep(0)

    async def _drain_submission_finalizers(self) -> None:
        while self._submission_finalizers:
            await asyncio.gather(
                *(asyncio.shield(task) for task in tuple(self._submission_finalizers)),
                return_exceptions=True,
            )

    def _apply_detail(self, detail: QueryExecutionDetail) -> None:
        self._state = detail.summary.state
        self._statistics = detail.statistics
        self._query_error = detail.error
        self._state_reason = detail.state_reason
        self._output_location = detail.output_location
        self._engine_version = detail.engine_version
        self._pane_state = PaneState.IDLE
        # Clear the error with the pane state, but only once the execution has
        # actually settled. A failed ``StopQueryExecution`` sets ``_error_text``
        # while the poll keeps running; when the execution then settled,
        # resetting only ``_pane_state`` left IDLE + a stale error, which
        # ``_snapshot_structure_is_valid`` rejects for every terminal state
        # except the CANCELLED carve-out — a page that refused every service
        # handoff with "finish the active Athena operation" for the rest of the
        # session.
        #
        # The terminal guard is load-bearing. ``_poll`` calls this on EVERY
        # tick, so clearing unconditionally wiped the refusal within one poll
        # interval: a role without ``athena:StopQueryExecution`` pressed Esc,
        # ``_cancel_active`` returned early WITHOUT bumping ``_generation`` (so
        # the poll survives), and the next RUNNING detail erased the message
        # while the query kept scanning and billing. Only a settled detail is
        # authoritative; a mid-flight one says nothing about a failed stop.
        if detail.summary.state in _TERMINAL_QUERY_STATES:
            self._error_text = None
        self._publish(
            "state",
            "statistics",
            "query_error",
            "state_reason",
            "output_location",
            "engine_version",
            "pane_state",
            "error_text",
        )

    async def _reject_out_of_context(
        self,
        ref: QueryExecutionRef,
        generation: int,
    ) -> None:
        self._retain_cleanup(ref)
        stopped = await self._stop_retained_ref(ref, report_error=False)
        if generation != self._generation or self._is_disposed():
            return
        self._apply_context_error(None if stopped else ref)

    def _apply_context_error(self, active_ref: QueryExecutionRef | None) -> None:
        self._owns_active_query = active_ref is not None
        self._execution_ref = active_ref
        self._state = None
        self._statistics = _EMPTY_STATISTICS
        self._query_error = None
        self._state_reason = None
        self._output_location = None
        self._engine_version = None
        self._is_submitting = False
        self._pane_state = PaneState.ERROR
        self._error_text = _CONTEXT_ERROR
        self._notify_execution()

    def _apply_provider_error(self, exc: ProviderError) -> None:
        # ProviderError covers throttling, AccessDenied, malformed SQL and a
        # denied result location — i.e. essentially every real query failure.
        # Only `_apply_unexpected_error` reported anything, so an operator
        # answering "my query failed" found nothing whatsoever in the durable
        # log. Record the execution identity; `LogSink` redacts the message and
        # the SQL never enters the record.
        ref = self._execution_ref
        _logger.warning(
            "athena query failed",
            extra={
                "execution_id": ref.execution_id if ref is not None else None,
                "workgroup": self._context.workgroup,
                "catalog": self._context.catalog,
                "database": self._context.database,
                "error_type": type(exc).__name__,
                "error": str(exc),
            },
        )
        self._pane_state, self._error_text = map_provider_error(
            exc,
            fallback=_QUERY_ERROR,
        )
        self._publish("pane_state")
        self._publish("error_text")

    def _apply_unexpected_error(self, operation: str, exc: BaseException) -> None:
        report_unexpected_service_error(self._hub, service="athena", operation=operation, error=exc)
        self._pane_state, self._error_text = map_unexpected_error(
            fallback=_QUERY_ERROR,
        )
        self._publish("pane_state")
        self._publish("error_text")

    def _reset_execution_state(self) -> None:
        self._execution_ref = None
        self._owns_active_query = False
        self._state = None
        self._statistics = _EMPTY_STATISTICS
        self._query_error = None
        self._state_reason = None
        self._output_location = None
        self._engine_version = None
        self._is_submitting = False
        self._pane_state = PaneState.EMPTY
        self._error_text = None
        self._results.clear()
        self._notify_execution()

    def _notify_execution(self) -> None:
        self._publish(
            "execution_ref",
            "owns_active_query",
            "state",
            "statistics",
            "query_error",
            "state_reason",
            "output_location",
            "engine_version",
            "is_submitting",
            "pane_state",
            "error_text",
        )

    def _set_busy(self, value: bool) -> None:
        if self._busy == value:
            return
        self._busy = value
        self._publish("is_executing")

    def _can_execute(self) -> bool:
        if (
            self._is_disposed()
            or self._shutdown_started
            or self._input_admission_closed
            or self._lifecycle_transition
            or self._is_context_resolving
            or not self._sql.strip()
            or self._busy
            or self.draft_execution_blocked
        ):
            return False
        try:
            self._validate()
        except QueryRejectedError:
            return False
        return True

    def _can_interrupt(self) -> bool:
        return (
            not self._is_disposed()
            and not self._shutdown_started
            and (
                self._is_submitting or (self._owns_active_query and self._execution_ref is not None)
            )
        )

    @staticmethod
    def _ref_matches_context(
        ref: QueryExecutionRef,
        context: QueryContext,
    ) -> bool:
        return (
            ref.connection_name == context.connection_name
            and ref.region == context.region
            and ref.workgroup == context.workgroup
        )

    def _detail_matches_context(
        self,
        detail: QueryExecutionDetail,
        ref: QueryExecutionRef,
    ) -> bool:
        return detail.summary.ref == ref and detail.context.cache_key == self._context.cache_key


def _prepare_query_snapshot(
    value: object,
    expected_context: QueryContext,
) -> AthenaQuerySnapshot | None:
    if type(value) is not AthenaQuerySnapshot:
        return None
    if not AthenaQueryVM._snapshot_structure_is_valid(value, expected_context):
        return None
    return value


def _valid_editor_snapshot(value: object) -> bool:
    return (
        type(value) is AthenaEditorSnapshot
        and valid_query_context(value.context)
        and type(value.sql) is str
        and type(value.recovery_guard) is bool
        and (value.draft is None or valid_draft_session_snapshot(value.draft, sql=value.sql))
    )


def _request_token(context: QueryContext) -> str:
    material = "\0".join((*context.cache_key, uuid4().hex)).encode()
    return hashlib.sha256(material).hexdigest()


__all__ = ["AthenaEditorSnapshot", "AthenaQuerySnapshot", "AthenaQueryVM"]
