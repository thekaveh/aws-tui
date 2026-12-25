from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from typing import Any, Generic, Literal, TypeAlias, TypeVar, cast

import anyio
from vmx import (
    ConstructionStatus,
    Dispatcher,
    Message,
    MessageHub,
)

from aws_tui.domain.athena import (
    AthenaCatalogSummary,
    AthenaWorkgroupDetail,
    AthenaWorkgroupSummary,
)
from aws_tui.domain.athena_runner import AthenaQueryRunner
from aws_tui.domain.data_catalog import DatabaseSummary, TableRef
from aws_tui.domain.filesystem import ProviderError
from aws_tui.domain.query import QueryContext
from aws_tui.domain.sql_policy import ReadOnlySqlPolicy, select_starter_sql
from aws_tui.infra.athena_draft_store import SqlDraft
from aws_tui.infra.connection_resolver import Connection
from aws_tui.infra.sql_authoring_store import SqlFileStore
from aws_tui.infra.sql_snippet_store import SqlSnippetStore
from aws_tui.vm._component import IsolatedComponentVM
from aws_tui.vm.athena._domain_validation import (
    optional_exact_string,
    optional_non_empty_exact_string,
    valid_athena_catalog_summary,
    valid_athena_workgroup_detail,
    valid_athena_workgroup_summary,
    valid_database_summary,
    valid_query_context,
    valid_table_ref,
)
from aws_tui.vm.athena._errors import map_provider_error, map_unexpected_error
from aws_tui.vm.athena._pager_compat import (
    PagerCollectionLimitError,
    SnapshotTokenPager,
    seed_token_pager,
)
from aws_tui.vm.athena.authoring_vm import AthenaAuthoringVM, AuthoringDocumentSnapshot, Confirm
from aws_tui.vm.athena.completion_vm import AthenaCompletionVM
from aws_tui.vm.athena.draft_recovery import validate_draft_context
from aws_tui.vm.athena.drafts_vm import AthenaDraftsVM
from aws_tui.vm.athena.export_vm import AthenaExportVM
from aws_tui.vm.athena.history_vm import AthenaHistorySnapshot, AthenaHistoryVM
from aws_tui.vm.athena.query_vm import AthenaEditorSnapshot, AthenaQuerySnapshot, AthenaQueryVM
from aws_tui.vm.athena.results_vm import AthenaResultsVM
from aws_tui.vm.athena.saved_vm import AthenaSavedSnapshot, AthenaSavedVM, SavedQueryKind
from aws_tui.vm.athena.tables_vm import AthenaTablesVM
from aws_tui.vm.file_manager.pane_vm import PaneState
from aws_tui.vm.messages import OpenGlueTableRequest, ServiceOperationFailedMessage
from aws_tui.vm.service_diagnostics import report_unexpected_service_error
from aws_tui.vm.service_source_vm import (
    SelectionScope,
    ServiceSelectionStore,
    ServiceSourceContext,
)

AthenaView: TypeAlias = Literal["query", "history", "results", "saved"]
Sleep = Callable[[float], Awaitable[None]]
T = TypeVar("T")

_VIEWS = frozenset({"query", "history", "results", "saved"})
_CONTEXT_LIST_KINDS: tuple[_ContextKind, ...] = (
    "workgroups",
    "catalogs",
    "databases",
)
_CONTEXT_ERROR = "Athena context request failed"
_WORKGROUP_DETAIL_ERROR = "Athena workgroup request failed"
_SOURCE_CONTEXT_ERROR = (
    "Previous query context is unavailable. Select the original context before running this SQL."
)
_DISCOVERY_PAGE_LIMIT = 64
_DISCOVERY_EMPTY_PAGE_LIMIT = 3
_MAX_CONTEXT_ITEMS = 1_000
_RECOVERY_FAILURE_STATES = frozenset(
    {
        PaneState.AUTH_REQUIRED,
        PaneState.FORBIDDEN,
        PaneState.UNREACHABLE,
        PaneState.ERROR,
    }
)


@dataclass(frozen=True, slots=True)
class AthenaPageEditorSnapshot:
    editor: AthenaEditorSnapshot = field(repr=False)
    recovery_error: str | None = field(repr=False)
    context_selection_required: bool = False
    document: AuthoringDocumentSnapshot = field(
        default_factory=AuthoringDocumentSnapshot, repr=False
    )


@dataclass(frozen=True, slots=True)
class AthenaPageSnapshot:
    context: QueryContext = field(repr=False)
    context_state: _SnapshotContextStage = field(repr=False)
    active_view: AthenaView = field(repr=False)
    query: AthenaQuerySnapshot = field(repr=False)
    history_execution_id: str | None = field(repr=False)
    saved_kind: SavedQueryKind | None = field(repr=False)
    saved_query_id: str | None = field(repr=False)
    loaded_views: tuple[AthenaView, ...] = field(repr=False)
    history: AthenaHistorySnapshot = field(repr=False)
    saved: AthenaSavedSnapshot = field(repr=False)
    draft_recovery_error: str | None = field(default=None, repr=False)
    document: AuthoringDocumentSnapshot = field(
        default_factory=AuthoringDocumentSnapshot, repr=False
    )


@dataclass(frozen=True, slots=True)
class _SnapshotContextStage:
    context: QueryContext = field(repr=False)
    workgroups: tuple[AthenaWorkgroupSummary, ...] = field(repr=False)
    workgroups_token: str | None = field(repr=False)
    workgroup_detail: AthenaWorkgroupDetail = field(repr=False)
    catalogs: tuple[AthenaCatalogSummary, ...] = field(repr=False)
    catalogs_token: str | None = field(repr=False)
    databases: tuple[DatabaseSummary, ...] = field(repr=False)
    databases_token: str | None = field(repr=False)
    workgroups_limit_reached: bool = field(default=False, repr=False)
    catalogs_limit_reached: bool = field(default=False, repr=False)
    databases_limit_reached: bool = field(default=False, repr=False)


@dataclass(eq=False)
class _PageWorker(Generic[T]):
    generation: int
    pager: SnapshotTokenPager[T, str] = field(init=False, repr=False)


_ContextKind: TypeAlias = Literal["workgroups", "catalogs", "databases"]


@dataclass(eq=False)
class _ContextList(Generic[T]):
    """State of one context list: its load state, busy flag and current worker."""

    state: PaneState = PaneState.EMPTY
    error_text: str | None = None
    is_loading_more: bool = False
    generation: int = 0
    loading_more_worker: _PageWorker[T] | None = None
    worker: _PageWorker[T] = field(init=False, repr=False)


@dataclass(frozen=True, slots=True)
class _RefreshedChoices(Generic[T]):
    rows: tuple[T, ...]
    # None means bounded/incomplete discovery, not confirmed removal.
    selected_present: bool | None


async def _unverified_source() -> bool:
    return False


async def _decline_sql_replace(_message: str) -> bool:
    return False


class AthenaPageVM(IsolatedComponentVM):
    def __init__(
        self,
        *,
        client: Any,
        policy: ReadOnlySqlPolicy,
        runner: AthenaQueryRunner | None = None,
        connection: Connection,
        hub: MessageHub[Message],
        dispatcher: Dispatcher,
        selection_store: ServiceSelectionStore | None = None,
        sleep: Sleep = anyio.sleep,
        drafts: AthenaDraftsVM | None = None,
        drafts_active: bool = True,
        source_is_current: Callable[[], Awaitable[bool]] | None = None,
        sql_files: SqlFileStore | None = None,
        sql_snippets: SqlSnippetStore | None = None,
    ) -> None:
        super().__init__(name="athena.page", hub=hub, dispatcher=dispatcher)
        self._drafts = drafts
        self._draft_session = drafts.open_session(active=drafts_active) if drafts else None
        self._source_is_current = source_is_current or _unverified_source
        self._draft_restore_running = False
        self._draft_recovery_error: str | None = None
        self._context_selection_required = False
        self._client = client
        self._policy = policy
        self._connection = connection
        self._hub: MessageHub[Message] = hub
        self._source = ServiceSourceContext.from_connection(connection)
        self._selection_scope = SelectionScope(
            "athena",
            connection.name,
            connection.region,
        )
        self._selection_store = selection_store or ServiceSelectionStore()
        self._shutdown_started = False
        self._input_admission_closed = False
        self._shutdown_complete = False
        self._active_view: AthenaView = "query"
        self._loaded_views: set[AthenaView] = set()
        self._lifecycle_generation = 0
        self._context_generation = 0
        self._query_refresh_generation = 0
        self._setup_lock = asyncio.Lock()
        self._shutdown_lock = asyncio.Lock()
        self._page_tasks: set[asyncio.Task[Any]] = set()
        self._context = QueryContext(
            connection.name,
            connection.region,
            "",
            "",
            "",
        )
        self._workgroup_list: _ContextList[AthenaWorkgroupSummary] = _ContextList()
        self._catalog_list: _ContextList[AthenaCatalogSummary] = _ContextList()
        self._database_list: _ContextList[DatabaseSummary] = _ContextList()
        self._workgroup_detail: AthenaWorkgroupDetail | None = None
        self._workgroup_detail_state = PaneState.EMPTY
        self._workgroup_detail_error_text: str | None = None
        self._workgroup_list.worker = self._make_workgroup_worker()
        self._catalog_list.worker = self._make_catalog_worker("")
        self._database_list.worker = self._make_database_worker("", "")
        self.query = AthenaQueryVM(
            client=client,
            policy=policy,
            runner=runner,
            context=self._context,
            hub=hub,
            dispatcher=dispatcher,
            sleep=sleep,
            draft_session=self._draft_session,
            validate_draft_execution=self._validate_draft_execution,
            drafts_enabled=lambda: drafts is not None and drafts.enabled,
            execution_context_available=self._workgroup_allows_execution,
            reuse_unavailable_reason=self._query_reuse_unavailable_reason,
        )
        self.history = AthenaHistoryVM(
            client=client,
            context=self._context,
            hub=hub,
            dispatcher=dispatcher,
        )
        self.saved = AthenaSavedVM(
            client=client,
            workgroup="",
            hub=hub,
            dispatcher=dispatcher,
        )
        self.tables = AthenaTablesVM(
            client=client, context=self._context, hub=hub, dispatcher=dispatcher
        )
        self._selected_table_ref: TableRef | None = None
        self._context_table_selection_revision: int | None = None
        self._context_table_listing_revision: int | None = None
        self._table_query_prime: tuple[TableRef, int | None] | None = None
        self._table_query_prime_token: object | None = None
        self._table_query_prime_sql = ""
        self._context_choice_revision = 0
        self._table_query_prime_choice_revision = 0
        self._table_query_prime_editor_revision = 0
        self._table_query_prime_document_revision = 0
        self._table_query_prime_guard_revision = 0
        self.authoring = AthenaAuthoringVM(
            query=self.query,
            client=client,
            hub=hub,
            dispatcher=dispatcher,
            files=sql_files,
            snippets=sql_snippets,
            context_revision=lambda: self._context_choice_revision,
        )
        self.completion = AthenaCompletionVM(
            client=client,
            query=self.query,
            hub=hub,
            dispatcher=dispatcher,
            context_revision=lambda: (
                self._context_choice_revision
                + self._context_generation
                + self._query_refresh_generation
                + self.tables.metadata_revision
            ),
        )
        self.exports = AthenaExportVM(
            client=client,
            results=self.results,
            context=lambda: self._context,
            hub=hub,
            dispatcher=dispatcher,
            context_revision=lambda: self._context_choice_revision,
            results_view_active=lambda: self._active_view == "results",
        )
        # Owned members, registered in the reverse of the old dispose order: released newest-first.
        self._own(lambda: self.query.dispose())
        self._own(lambda: self.history.dispose())
        self._own(lambda: self.tables.dispose())
        self._own(lambda: self.saved.dispose())
        self._own(lambda: self._database_pager.dispose())
        self._own(lambda: self._catalog_pager.dispose())
        self._own(lambda: self._workgroup_pager.dispose())
        self._own(lambda: self.authoring.dispose())
        self._own(lambda: self.completion.dispose())
        self._own(lambda: self.exports.dispose())

    @property
    def selected_table_ref(self) -> TableRef | None:
        return self._selected_table_ref

    @property
    def context_choice_revision(self) -> int:
        """Count explicit context choices, excluding background discovery."""
        return self._context_choice_revision

    async def select_table(
        self, table_name: str, *, confirm: Confirm | None = None, activate_query: bool = True
    ) -> None:
        if (
            not self._is_alive()
            or self.tables.context != self._context
            or self.tables.state is not PaneState.IDLE
            or self.query.context != self._context
            or self.query.is_executing
            or self.query.is_submitting
            or self.query.is_context_resolving
        ):
            return
        ref = next((row.ref for row in self.tables.items if row.ref.table_name == table_name), None)
        if ref is None:
            return
        revision = self.tables.metadata_revision
        document = self.authoring.ownership_revision
        guard_revision = self.query.draft_recovery_guard_revision

        def still_selected() -> bool:
            return (
                self._is_alive()
                and self.tables.context == self._context
                and self.tables.metadata_revision == revision
                and any(row.ref == ref for row in self.tables.items)
                and self.query.draft_recovery_guard_revision == guard_revision
            )

        sql = select_starter_sql(ref)
        if (
            not await self.authoring.replace_sql(
                sql,
                confirm=confirm or _decline_sql_replace,
                origin="Table query",
                still_selected=still_selected,
            )
            or not still_selected()
            or self.authoring.ownership_revision != document + 1
        ):
            return
        editor_revision = self.query.editor_revision
        if (
            not self.query.bind_table_document(
                expected_sql=sql,
                expected_context=self._context,
                expected_editor_revision=editor_revision,
            )
            or not still_selected()
            or self.authoring.ownership_revision != document + 1
        ):
            return
        self.query.set_draft_recovery_guard(False)
        if self.query.draft_recovery_guard_revision != guard_revision + 1:
            return
        guard_revision += 1
        if (
            not still_selected()
            or self.authoring.ownership_revision != document + 1
            or self.query.editor_revision != editor_revision
        ):
            return
        self._selected_table_ref = ref
        if activate_query:
            self._select_view_state("query")
        self._notify("selected_table_ref")

    @property
    def drafts(self) -> AthenaDraftsVM | None:
        return self._drafts

    @property
    def draft_recovery_error(self) -> str | None:
        return self._draft_recovery_error

    async def _validate_draft_execution(self, context: QueryContext) -> bool:
        return await validate_draft_context(
            context=context,
            client=self._client,
            source_is_current=self._source_is_current,
        )

    async def restore_draft(
        self,
        draft_id: str,
        confirm_replace: Callable[[], Awaitable[bool]],
    ) -> bool:
        drafts, session = self._drafts, self._draft_session
        if (
            drafts is None
            or session is None
            or not drafts.enabled
            or self._draft_restore_running
            or not self._is_alive()
            or self.query.is_executing
            or self.query.is_submitting
            or self.query.is_context_resolving
        ):
            return False
        self._draft_restore_running = True
        prior_guard = self.query.draft_recovery_guard
        prior_error = self._draft_recovery_error
        self.query.set_draft_recovery_guard(True)
        before_guard = self.query.draft_recovery_guard_revision
        self._draft_recovery_error = None
        before_context = self.context
        before_page = self._snapshot_restore_token()
        before_query = self.query.snapshot_generation
        before_editor = session.editor_revision
        before_sql_revision = self.query.editor_revision
        before_document = self.authoring.ownership_revision
        before_choice = self._context_choice_revision
        accepted = declined = cancelled = False

        def unchanged() -> bool:
            return (
                self._is_alive()
                and drafts.enabled
                and self.context == before_context
                and self.query.context == before_context
                and self._snapshot_restore_token() == before_page
                and self.query.snapshot_generation == before_query
                and session.editor_revision == before_editor
                and self.query.editor_revision == before_sql_revision
                and self.query.draft_recovery_guard_revision == before_guard
                and not self.query.is_executing
                and not self.query.is_submitting
                and not self.query.is_context_resolving
            )

        async def read_selected() -> SqlDraft | None:
            await drafts.refresh()
            if drafts.error_text is not None:
                return None
            return next((row for row in drafts.items if row.id == draft_id), None)

        async def current_context_valid() -> bool:
            return await self._validate_draft_execution(before_context)

        try:
            selected = await read_selected()
            if selected is None or selected.context != before_context.cache_key:
                return False
            if not unchanged() or not await current_context_valid() or not unchanged():
                return False
            if self.authoring.dirty and not await confirm_replace():
                declined = True
                return False
            latest = await read_selected()
            if latest != selected or not unchanged():
                return False
            if not await current_context_valid() or not unchanged():
                return False
            async with self.query.snapshot_restore_guard(before_query):
                if not unchanged():
                    return False
                self.authoring.install_snapshot(
                    AuthoringDocumentSnapshot(origin="Local draft"), notify=False
                )
                self.query.install_draft_sql(selected)
                if (
                    not self._is_alive()
                    or self._snapshot_restore_token()[1:] != before_page[1:]
                    or self.authoring.ownership_revision != before_document + 1
                    or self.query.snapshot_generation != before_query
                    or self.query.editor_revision != before_sql_revision + 1
                    or session.editor_revision != before_editor + 1
                    or self.query.sql != selected.sql
                    or self.query.context != before_context
                    or self.query.draft_recovery_guard_revision != before_guard
                ):
                    return False
                self.query.set_draft_recovery_guard(False)

                def installed_is_current() -> bool:
                    return (
                        self._is_alive()
                        and self.context == before_context
                        and self._context_choice_revision == before_choice
                        and self.query.context == before_context
                        and self.query.editor_revision == before_sql_revision + 1
                        and session.editor_revision == before_editor + 1
                        and self.authoring.ownership_revision == before_document + 1
                        and self.query.draft_recovery_guard_revision == before_guard + 1
                    )

                if not installed_is_current():
                    return False
                self._select_view_state("query")
                if not installed_is_current():
                    return False
                self._draft_recovery_error = None
                accepted = True
                return True
        except asyncio.CancelledError:
            cancelled = True
            if self.query.draft_recovery_guard_revision == before_guard:
                self.query.set_draft_recovery_guard(prior_guard)
                self._draft_recovery_error = prior_error
            raise
        except Exception:
            # A lifecycle guard may reject after its lock was awaited. Discard
            # operational callback errors too; no raw error reaches the UI worker.
            return False
        finally:
            self._draft_restore_running = False
            if declined:
                if self.query.draft_recovery_guard_revision == before_guard:
                    self.query.set_draft_recovery_guard(prior_guard)
                    self._draft_recovery_error = prior_error
            elif not accepted and self._is_alive() and not cancelled:
                self._draft_recovery_error = "Draft context is unavailable or changed. Select the exact original context and retry."
                self.query.set_draft_recovery_guard(True)
            self._notify("draft_recovery_error")

    def keep_current_editor(self) -> None:
        if self._draft_restore_running:
            return
        self._draft_recovery_error = None
        self.query.set_draft_recovery_guard(False)
        self._notify("draft_recovery_error")

    @property
    def connection(self) -> Connection:
        return self._connection

    @property
    def source(self) -> ServiceSourceContext:
        return self._source

    @property
    def client(self) -> Any:
        return self._client

    @property
    def dispatcher(self) -> Dispatcher:
        return self._dispatcher

    @property
    def context(self) -> QueryContext:
        return self._context

    @property
    def active_view(self) -> AthenaView:
        return self._active_view

    @property
    def results(self) -> AthenaResultsVM:
        return self.query.results

    @property
    def workgroups(self) -> tuple[AthenaWorkgroupSummary, ...]:
        return tuple(self._workgroup_pager.items)

    @property
    def catalogs(self) -> tuple[AthenaCatalogSummary, ...]:
        return tuple(self._catalog_pager.items)

    @property
    def databases(self) -> tuple[DatabaseSummary, ...]:
        return tuple(self._database_pager.items)

    @property
    def workgroup_detail(self) -> AthenaWorkgroupDetail | None:
        return self._workgroup_detail

    @property
    def workgroup_detail_state(self) -> PaneState:
        return self._workgroup_detail_state

    @property
    def workgroup_detail_error_text(self) -> str | None:
        return self._workgroup_detail_error_text

    @property
    def has_more_workgroups(self) -> bool:
        return self._workgroup_pager.current_token is not None

    @property
    def has_more_catalogs(self) -> bool:
        return self._catalog_pager.current_token is not None

    @property
    def has_more_databases(self) -> bool:
        return self._database_pager.current_token is not None

    @property
    def workgroup_limit_reached(self) -> bool:
        return self._workgroup_pager.limit_reached

    @property
    def catalog_limit_reached(self) -> bool:
        return self._catalog_pager.limit_reached

    @property
    def database_limit_reached(self) -> bool:
        return self._database_pager.limit_reached

    @property
    def is_loading_more_workgroups(self) -> bool:
        return self._workgroup_list.is_loading_more

    @property
    def is_loading_more_catalogs(self) -> bool:
        return self._catalog_list.is_loading_more

    @property
    def is_loading_more_databases(self) -> bool:
        return self._database_list.is_loading_more

    @property
    def workgroups_state(self) -> PaneState:
        return self._workgroup_list.state

    @property
    def catalogs_state(self) -> PaneState:
        return self._catalog_list.state

    @property
    def databases_state(self) -> PaneState:
        return self._database_list.state

    @property
    def workgroups_error_text(self) -> str | None:
        return self._workgroup_list.error_text

    @property
    def catalogs_error_text(self) -> str | None:
        return self._catalog_list.error_text

    @property
    def databases_error_text(self) -> str | None:
        return self._database_list.error_text

    @property
    def _disposed(self) -> bool:
        return self.status is ConstructionStatus.DISPOSED

    def construct(self) -> None:
        if not self._is_alive():
            return
        super().construct()
        self.query.construct()
        self.history.construct()
        self.saved.construct()
        self.tables.construct()
        self.authoring.construct()
        self.completion.construct()
        self.exports.construct()

    def activate_drafts(self) -> None:
        if self._draft_session is not None:
            self._draft_session.activate(self.query.sql, self.query.context)

    async def setup(self) -> None:
        async with self._setup_lock:
            if self._disposed or self._shutdown_started:
                return
            self._selection_store.remember_navigation_scope(self._selection_scope)
            # Establish the source baseline even while persistence is off, so
            # later Enable cannot adopt a remapped credentials selector.
            if self._drafts is not None:
                source_current = await self._source_is_current()
                if self._drafts.enabled and not source_current:
                    self._draft_recovery_error = "Draft context is unavailable or changed."
                    self.query.set_draft_recovery_guard(True)
            stored_view = self._selection_store.get(
                self._selection_scope,
                "active_view",
            )
            if stored_view in _VIEWS:
                self._active_view = stored_view  # type: ignore[assignment]
            elif stored_view is not None:
                self._selection_store.discard(
                    self._selection_scope,
                    "active_view",
                )
            await self.refresh_workgroups()
            if not self._is_alive():
                return
            if self._workgroup_list.state not in {PaneState.IDLE, PaneState.EMPTY}:
                return
            if self._workgroup_list.state is PaneState.EMPTY:
                self._clear_context_store()
                return
            stored_workgroup = self._selection_store.get(
                self._selection_scope,
                "workgroup",
            )
            if stored_workgroup is not None:
                discovered = await self._discover_listed(
                    "workgroups",
                    lambda: any(row.name == stored_workgroup for row in self.workgroups),
                    self.load_more_workgroups,
                )
                if not self._is_alive() or discovered is None:
                    return
            workgroup_names = tuple(row.name for row in self.workgroups)
            workgroup = (
                stored_workgroup if stored_workgroup in workgroup_names else workgroup_names[0]
            )
            stored_catalog = self._selection_store.get(
                self._selection_scope,
                "catalog",
            )
            stored_database = self._selection_store.get(
                self._selection_scope,
                "database",
            )
            await self._select_workgroup(
                workgroup,
                preferred_catalog=stored_catalog,
                preferred_database=stored_database,
                setup_active=False,
            )
            if self._is_alive():
                await self._setup_view(
                    self._active_view,
                    self._context_generation,
                )

    async def select_view(self, view: AthenaView) -> None:
        if not self._is_alive():
            return
        self._select_view_state(view)
        await self._setup_view(view, self._context_generation)

    def _select_view_state(self, view: AthenaView) -> None:
        if view not in _VIEWS:
            raise ValueError(f"unknown Athena view: {view}")
        changed = view != self._active_view
        self._active_view = view
        self._selection_store.set(self._selection_scope, "active_view", view)
        if changed:
            self._notify("active_view")

    def export_snapshot(self) -> AthenaPageSnapshot:
        if not self._is_alive() or self._context_selection_required:
            raise ValueError("Athena page is unavailable")
        detail = self._workgroup_detail
        if detail is None:
            raise ValueError("Athena snapshot is invalid")
        snapshot = AthenaPageSnapshot(
            context=self._context,
            context_state=_SnapshotContextStage(
                context=self._context,
                workgroups=_rows_with_current(self.workgroups, detail),
                workgroups_token=self._workgroup_pager.current_token,
                workgroup_detail=detail,
                catalogs=self.catalogs,
                catalogs_token=self._catalog_pager.current_token,
                databases=self.databases,
                databases_token=self._database_pager.current_token,
                workgroups_limit_reached=self._workgroup_pager.limit_reached,
                catalogs_limit_reached=self._catalog_pager.limit_reached,
                databases_limit_reached=self._database_pager.limit_reached,
            ),
            active_view=self._active_view,
            query=self.query.export_snapshot(),
            history_execution_id=self.history.selected_execution_id,
            saved_kind=self.saved.selected_kind,
            saved_query_id=self.saved.selected_query_id,
            loaded_views=tuple(sorted(self._loaded_views)),
            history=self.history.export_snapshot(),
            saved=self.saved.export_snapshot(),
            draft_recovery_error=self._draft_recovery_error,
            document=self.authoring.export_snapshot(),
        )
        if not self.snapshot_is_valid(snapshot):
            raise ValueError("Athena snapshot is invalid")
        return snapshot

    def export_editor_snapshot(self) -> AthenaPageEditorSnapshot:
        if not self._is_alive():
            raise ValueError("Athena page is unavailable")
        return AthenaPageEditorSnapshot(
            self.query.export_editor_snapshot(),
            self._draft_recovery_error,
            self._context_selection_required,
            self.authoring.export_snapshot(),
        )

    def install_editor_snapshot(self, snapshot: AthenaPageEditorSnapshot) -> None:
        if (
            not self._is_alive()
            or type(snapshot) is not AthenaPageEditorSnapshot
            or not optional_exact_string(snapshot.recovery_error)
            or type(snapshot.context_selection_required) is not bool
            or not AthenaAuthoringVM.snapshot_is_valid(snapshot.document)
        ):
            raise ValueError("Athena editor provenance is unavailable")
        recovery_error = (
            self._draft_recovery_error
            if self.query.draft_recovery_guard and self._draft_recovery_error is not None
            else snapshot.recovery_error
        )
        self.query.install_editor_snapshot(snapshot.editor, notify=False)
        self.authoring.install_snapshot(snapshot.document, notify=False)
        self.completion.invalidate(notify=False)
        self._context_selection_required |= snapshot.context_selection_required
        self._draft_recovery_error = recovery_error
        self.query._notify_snapshot_restored()
        self._notify("draft_recovery_error")

    async def restore_source_editor(self, snapshot: AthenaPageEditorSnapshot) -> None:
        """Restore an off-screen editor without substituting another context.

        Source rollback uses this when complete context restoration is
        unavailable. Validate the editor before clearing any selectors.
        """
        original_context = self._context
        self.install_editor_snapshot(snapshot)
        if self._context_selection_required or snapshot.editor.context != original_context:
            await self._clear_query_context()
            self._context_selection_required = True
            self._workgroup_detail_state = PaneState.ERROR
            self._workgroup_detail_error_text = _SOURCE_CONTEXT_ERROR
            self._notify_workgroup_detail()

    async def restore_snapshot(self, snapshot: AthenaPageSnapshot) -> None:
        prepared, issue = _prepare_page_snapshot(
            snapshot,
            connection_name=self._connection.name,
            region=self._connection.region,
        )
        del snapshot
        if not self._is_alive():
            raise ValueError("Athena page is unavailable")
        if issue == "source":
            raise ValueError("Athena snapshot does not match the active source")
        if prepared is None:
            raise ValueError("Athena snapshot is invalid")
        if not self.query.can_restore_draft_provenance(prepared.query.draft):
            raise ValueError("Athena editor provenance is unavailable")
        try:
            query_before = self.query.export_snapshot()
            history_before = self.history.export_snapshot()
            saved_before = self.saved.export_snapshot()
        except ValueError:
            raise ValueError("Athena snapshot restore is unavailable") from None
        page_before = self._snapshot_restore_token()
        query_generation = self.query.snapshot_generation
        workgroup_detail = await self._preflight_snapshot(prepared)
        if workgroup_detail is None:
            raise ValueError("Athena snapshot context is unavailable")

        async with self.query.snapshot_restore_guard(query_generation):
            try:
                unchanged = (
                    self._is_alive()
                    and self._snapshot_restore_token() == page_before
                    and self.query.export_snapshot() == query_before
                    and self.history.export_snapshot() == history_before
                    and self.saved.export_snapshot() == saved_before
                )
            except ValueError:
                unchanged = False
            if not unchanged:
                raise ValueError("Athena snapshot restore is unavailable")
            self._install_snapshot(prepared, workgroup_detail)

    @staticmethod
    def snapshot_is_valid(snapshot: object) -> bool:
        try:
            return AthenaPageVM._snapshot_is_valid(snapshot)
        except Exception:
            return False

    @staticmethod
    def _snapshot_is_valid(snapshot: object) -> bool:
        return not (
            type(snapshot) is not AthenaPageSnapshot
            or type(snapshot.context) is not QueryContext
            or not _snapshot_context_stage_is_valid(snapshot.context_state, snapshot.context)
            or type(snapshot.active_view) is not str
            or snapshot.active_view not in _VIEWS
            or not all(
                type(part) is str
                for part in (
                    snapshot.context.connection_name,
                    snapshot.context.region,
                    snapshot.context.workgroup,
                    snapshot.context.catalog,
                    snapshot.context.database,
                )
            )
            or not AthenaQueryVM.snapshot_is_valid(
                snapshot.query,
                snapshot.context,
            )
            or not optional_exact_string(snapshot.history_execution_id)
            or not optional_exact_string(snapshot.draft_recovery_error)
            or not AthenaAuthoringVM.snapshot_is_valid(snapshot.document)
            or (snapshot.saved_kind is not None and type(snapshot.saved_kind) is not SavedQueryKind)
            or not optional_exact_string(snapshot.saved_query_id)
            or ((snapshot.saved_kind is None) != (snapshot.saved_query_id is None))
            or type(snapshot.loaded_views) is not tuple
            or not all(
                type(view) is str and view in {"history", "saved"} for view in snapshot.loaded_views
            )
            or len(set(snapshot.loaded_views)) != len(snapshot.loaded_views)
            or not AthenaHistoryVM.snapshot_is_valid(snapshot.history)
            or snapshot.history.context != snapshot.context
            or snapshot.history.selected_execution_id != snapshot.history_execution_id
            or not AthenaSavedVM.snapshot_is_valid(snapshot.saved)
            or snapshot.saved.workgroup != snapshot.context.workgroup
            or snapshot.saved.selected_kind != snapshot.saved_kind
            or snapshot.saved.selected_query_id != snapshot.saved_query_id
            or (
                snapshot.history_execution_id is not None and "history" not in snapshot.loaded_views
            )
            or (snapshot.saved_query_id is not None and "saved" not in snapshot.loaded_views)
        )

    async def _preflight_snapshot(
        self,
        snapshot: AthenaPageSnapshot,
    ) -> AthenaWorkgroupDetail | None:
        """Return the newest detail of the snapshot's workgroup, or ``None`` to refuse it.

        The workgroup can change after the snapshot was taken: it can be disabled, or get another
        output location or scan limit. The user's place is restored; its settings are not replayed.
        """
        context = snapshot.context
        if context == self._context:
            live = self._workgroup_detail
            if (
                self._workgroup_detail_state is PaneState.IDLE
                and live is not None
                and live.summary.name == context.workgroup
            ):
                return live
            return snapshot.context_state.workgroup_detail
        detail = await self._preflight_snapshot_context(snapshot)
        if detail is None or not await self._preflight_snapshot_children(snapshot):
            return None
        return detail

    async def _preflight_snapshot_context(
        self,
        snapshot: AthenaPageSnapshot,
    ) -> AthenaWorkgroupDetail | None:
        context = snapshot.context
        try:
            workgroup_available = await self._snapshot_identity_is_available(
                lambda token: self._client.list_workgroups_page(start_token=token),
                valid=valid_athena_workgroup_summary,
                matches=lambda row: row.name == context.workgroup,
                identity=lambda row: row.name,
            )
            if not workgroup_available:
                return None
            detail: AthenaWorkgroupDetail = await self._client.get_workgroup(context.workgroup)
            if (
                not valid_athena_workgroup_detail(detail)
                or detail.summary.name != context.workgroup
            ):
                return None
            catalog_available = await self._snapshot_identity_is_available(
                lambda token: self._client.list_catalogs_page(
                    workgroup=context.workgroup,
                    start_token=token,
                ),
                valid=valid_athena_catalog_summary,
                matches=lambda row: row.name == context.catalog,
                identity=lambda row: row.name,
            )
            if not catalog_available:
                return None
            database_available = await self._snapshot_identity_is_available(
                lambda token: self._client.list_databases_page(
                    context.catalog,
                    workgroup=context.workgroup,
                    start_token=token,
                ),
                valid=lambda row: (
                    valid_database_summary(row)
                    and row.ref.connection_name == context.connection_name
                    and row.ref.region == context.region
                    and row.ref.catalog_name == context.catalog
                ),
                matches=lambda row: row.ref.database_name == context.database,
                identity=lambda row: row.ref,
            )
            if not database_available:
                return None
        except ProviderError:
            return None
        except Exception as exc:
            report_unexpected_service_error(
                self._hub,
                service="athena",
                operation="restore_snapshot_context",
                error=exc,
                source=context.connection_name,
                region=context.region,
            )
            return None
        return detail

    async def _preflight_snapshot_children(
        self,
        snapshot: AthenaPageSnapshot,
    ) -> bool:
        staging_hub: MessageHub[Message] = MessageHub()
        diagnostic_sub = staging_hub.messages.subscribe(
            lambda message: (
                self._hub.send(
                    replace(
                        message,
                        source=snapshot.context.connection_name,
                        region=snapshot.context.region,
                    )
                )
                if isinstance(message, ServiceOperationFailedMessage)
                else None
            )
        )
        history = AthenaHistoryVM(
            client=self._client,
            context=snapshot.context,
            hub=staging_hub,
            dispatcher=self._dispatcher,
        )
        saved = AthenaSavedVM(
            client=self._client,
            workgroup=snapshot.context.workgroup,
            hub=staging_hub,
            dispatcher=self._dispatcher,
        )
        history.construct()
        saved.construct()
        try:
            if "history" in snapshot.loaded_views:
                await history.setup()
                if history.state not in {PaneState.IDLE, PaneState.EMPTY}:
                    return False
                if snapshot.history_execution_id is not None:
                    await history.select_execution(snapshot.history_execution_id)
                    if history.selected_execution_id != snapshot.history_execution_id:
                        return False
            if "saved" in snapshot.loaded_views:
                await saved.setup()
                if saved.named_state not in {
                    PaneState.IDLE,
                    PaneState.EMPTY,
                } or saved.prepared_state not in {PaneState.IDLE, PaneState.EMPTY}:
                    return False
                if (
                    snapshot.saved_kind is SavedQueryKind.NAMED
                    and snapshot.saved_query_id is not None
                ):
                    await saved.select_named_query(snapshot.saved_query_id)
                elif (
                    snapshot.saved_kind is SavedQueryKind.PREPARED
                    and snapshot.saved_query_id is not None
                ):
                    await saved.select_prepared_statement(snapshot.saved_query_id)
                if (
                    saved.selected_kind != snapshot.saved_kind
                    or saved.selected_query_id != snapshot.saved_query_id
                    or (
                        snapshot.saved_query_id is not None
                        and saved.detail_state is not PaneState.IDLE
                    )
                ):
                    return False
            history.export_snapshot()
            saved.export_snapshot()
            return True
        except ProviderError:
            return False
        except Exception as exc:
            report_unexpected_service_error(
                self._hub,
                service="athena",
                operation="restore_snapshot_children",
                error=exc,
                source=snapshot.context.connection_name,
                region=snapshot.context.region,
            )
            return False
        finally:
            history.dispose()
            saved.dispose()
            diagnostic_sub.dispose()
            staging_hub.dispose()

    async def _snapshot_identity_is_available(
        self,
        fetch: Callable[[str | None], Awaitable[tuple[list[T], str | None]]],
        *,
        valid: Callable[[T], bool],
        matches: Callable[[T], bool],
        identity: Callable[[T], object],
    ) -> bool:
        token: str | None = None
        seen_tokens: set[str] = set()
        seen_rows: set[object] = set()
        empty_pages = 0
        for _ in range(_DISCOVERY_PAGE_LIMIT):
            page_rows, next_token = await fetch(token)
            if type(page_rows) is not list or not all(valid(row) for row in page_rows):
                return False
            if next_token is not None and (type(next_token) is not str or not next_token):
                return False
            for row in page_rows:
                key = identity(row)
                if key in seen_rows:
                    return False
                seen_rows.add(key)
            if len(seen_rows) > _MAX_CONTEXT_ITEMS:
                return False
            if any(matches(row) for row in page_rows):
                return True
            if not page_rows:
                empty_pages += 1
                if empty_pages > _DISCOVERY_EMPTY_PAGE_LIMIT:
                    return False
            else:
                empty_pages = 0
            if next_token is None or next_token in seen_tokens:
                return False
            seen_tokens.add(next_token)
            token = next_token
        return False

    def _install_snapshot(
        self,
        snapshot: AthenaPageSnapshot,
        workgroup_detail: AthenaWorkgroupDetail,
    ) -> None:
        if not self.query.can_restore_draft_provenance(snapshot.query.draft):
            raise ValueError("Athena editor provenance is unavailable")
        recovery_error = (
            self._draft_recovery_error
            if self.query.draft_recovery_guard and self._draft_recovery_error is not None
            else snapshot.draft_recovery_error
        )
        context = snapshot.context_state
        # A same-context restore keeps a failed read of the workgroup settings.
        # The saved settings are not current, so they must not allow queries.
        keep_failed_detail = (
            context.context == self._context
            and self._workgroup_detail_state in _RECOVERY_FAILURE_STATES
        )
        self._context_generation += 1
        self._workgroup_list.generation += 1
        self._catalog_list.generation += 1
        self._database_list.generation += 1
        self._context = context.context
        self._context_selection_required = False
        self.tables.replace_context(self._context, notify=False)
        self._loaded_views = set(snapshot.loaded_views)
        self._active_view = snapshot.active_view
        if keep_failed_detail:
            self._workgroup_detail = None
        else:
            self._workgroup_detail = workgroup_detail
            self._workgroup_detail_state = PaneState.IDLE
            self._workgroup_detail_error_text = None
        workgroup_worker = self._replace_workgroup_worker()
        catalog_worker = self._replace_catalog_worker(
            context.context.workgroup,
        )
        database_worker = self._replace_database_worker(
            context.context.workgroup,
            context.context.catalog,
        )
        seed_token_pager(
            workgroup_worker.pager,
            _rows_with_current(context.workgroups, workgroup_detail),
            context.workgroups_token,
            limit_reached=context.workgroups_limit_reached,
        )
        seed_token_pager(
            catalog_worker.pager,
            context.catalogs,
            context.catalogs_token,
            limit_reached=context.catalogs_limit_reached,
        )
        seed_token_pager(
            database_worker.pager,
            context.databases,
            context.databases_token,
            limit_reached=context.databases_limit_reached,
        )
        recovery_error_changed = self._draft_recovery_error != recovery_error
        self.query._install_snapshot(snapshot.query)
        self.authoring.install_snapshot(snapshot.document, notify=False)
        self.completion.invalidate(notify=False)
        self._draft_recovery_error = recovery_error
        refs = self._policy.table_refs(snapshot.query.sql, self._context)
        self._selected_table_ref = refs[0] if len(refs) == 1 else None
        self.history._install_snapshot(snapshot.history)
        self.saved._install_snapshot(snapshot.saved)
        self._workgroup_list.state = PaneState.IDLE if context.workgroups else PaneState.EMPTY
        self._catalog_list.state = PaneState.IDLE if context.catalogs else PaneState.EMPTY
        self._database_list.state = PaneState.IDLE if context.databases else PaneState.EMPTY
        self._workgroup_list.error_text = None
        self._catalog_list.error_text = None
        self._database_list.error_text = None
        for key, value in (
            ("workgroup", snapshot.context.workgroup),
            ("catalog", snapshot.context.catalog),
            ("database", snapshot.context.database),
            ("active_view", snapshot.active_view),
            ("history_execution_id", snapshot.history_execution_id),
            ("saved_query_id", snapshot.saved_query_id),
        ):
            if value is None:
                self._selection_store.discard(self._selection_scope, key)
            else:
                self._selection_store.set(self._selection_scope, key, value)
        self.query._notify_snapshot_restored()
        self.history._notify_snapshot_restored()
        self.saved._notify_snapshot_restored()
        self._notify("context")
        self._notify("active_view")
        self._notify_context_lists()
        self._notify_workgroup_detail()
        if recovery_error_changed:
            self._notify("draft_recovery_error")

    def _snapshot_restore_token(self) -> tuple[object, ...]:
        return (
            self.authoring.ownership_revision,
            self._context,
            self._context_selection_required,
            self._active_view,
            frozenset(self._loaded_views),
            self._lifecycle_generation,
            self._context_generation,
            self._workgroup_list.generation,
            self._catalog_list.generation,
            self._database_list.generation,
            self._workgroup_list.worker,
            self._catalog_list.worker,
            self._database_list.worker,
            self.workgroups,
            self.catalogs,
            self.databases,
            self._workgroup_pager.current_token,
            self._catalog_pager.current_token,
            self._database_pager.current_token,
            self._workgroup_detail,
            self._workgroup_list.state,
            self._catalog_list.state,
            self._database_list.state,
            self._workgroup_detail_state,
            self._workgroup_list.error_text,
            self._catalog_list.error_text,
            self._database_list.error_text,
            self._workgroup_detail_error_text,
            self._workgroup_list.is_loading_more,
            self._catalog_list.is_loading_more,
            self._database_list.is_loading_more,
            tuple(
                self._selection_store.get(self._selection_scope, key)
                for key in (
                    "workgroup",
                    "catalog",
                    "database",
                    "active_view",
                    "history_execution_id",
                    "saved_query_id",
                )
            ),
        )

    @property
    def context_tables_managed(self) -> bool:
        """Explicit choices own their listing; the view only loads ordinary startup."""
        return (
            self._context_table_selection_revision is not None
            or self._context_table_listing_revision == self.tables.context_revision
        )

    async def select_workgroup(self, workgroup: str, *, confirm: Confirm | None = None) -> None:
        if not self._is_alive() or not any(row.name == workgroup for row in self.workgroups):
            return
        await self._select_context_tables(
            lambda: self._select_workgroup(
                workgroup,
                preferred_catalog=self._selection_store.get(self._selection_scope, "catalog"),
                preferred_database=self._selection_store.get(self._selection_scope, "database"),
                setup_active=True,
                # A switch picks from what is loaded; only a remount restores by paging.
                discover_preferred=False,
            ),
            confirm=confirm,
        )

    async def select_catalog(self, catalog: str, *, confirm: Confirm | None = None) -> None:
        if not self._is_alive() or not any(row.name == catalog for row in self.catalogs):
            return
        await self._select_context_tables(
            lambda: self._select_catalog(
                catalog,
                preferred_database=self._selection_store.get(self._selection_scope, "database"),
                setup_active=True,
                discover_preferred=False,
            ),
            confirm=confirm,
        )

    async def select_database(self, database: str, *, confirm: Confirm | None = None) -> None:
        if not self._is_alive() or not any(
            row.ref.database_name == database for row in self.databases
        ):
            return
        await self._select_context_tables(lambda: self._select_database(database), confirm=confirm)

    async def _select_context_tables(
        self, select_context: Callable[[], Awaitable[None]], *, confirm: Confirm | None
    ) -> None:
        self._context_choice_revision += 1
        choice = self._context_choice_revision
        previous = self._selected_table_ref

        def choice_current() -> bool:
            return self._is_alive() and self._context_choice_revision == choice

        # Decide before publishing any new context. A refusal keeps the selected
        # table, source context and edited document together.
        if (
            not await self.authoring.confirm_replacement(
                confirm=confirm or _decline_sql_replace,
                still_selected=choice_current,
            )
            or not choice_current()
        ):
            return
        editor = self.query.editor_revision
        document = self.authoring.ownership_revision
        guard = self.query.draft_recovery_guard_revision
        if not self.authoring.dirty and self.authoring.export_snapshot().origin == "Table query":
            editor += int(self.query.sql != "")
            document += 1
            if (
                not await self.authoring.replace_sql(
                    "",
                    confirm=_decline_sql_replace,
                    origin="Table query",
                    still_selected=choice_current,
                )
                or not choice_current()
                or self.query.editor_revision != editor
                or self.authoring.ownership_revision != document
                or self.query.draft_recovery_guard_revision != guard
            ):
                return

        def owns_document() -> bool:
            return (
                choice_current()
                and self.query.editor_revision == editor
                and self.authoring.ownership_revision == document
                and self.query.draft_recovery_guard_revision == guard
            )

        self._context_table_selection_revision = choice
        self.abandon_table_query_prime()
        self._context_selection_required = False
        try:
            if not owns_document():
                return
            await select_context()
            if not owns_document() or not all(self._context.cache_key):
                return
            context = self._context
            generation = self._context_generation
            self._context_table_listing_revision = self.tables.context_revision
            await self.tables.refresh()

            def listing_current() -> bool:
                return (
                    owns_document()
                    and self._is_current_context(generation)
                    and self.tables.context == context
                )

            def preferred_available() -> bool:
                return (
                    any(row.ref.table_name == previous.table_name for row in self.tables.items)
                    if previous is not None
                    else bool(self.tables.items)
                )

            if not listing_current() or self.tables.error_text is not None:
                return
            discovered = await self._load_until_discovered(
                preferred_available,
                has_more=lambda: listing_current() and self.tables.has_more,
                current_token=lambda: self.tables.continuation_token,
                item_count=lambda: len(self.tables.items),
                load_more=self.tables.load_more,
                failed=lambda: not listing_current() or self.tables.error_text is not None,
            )
            # An incomplete/failed listing cannot prove a retained table absent.
            if not listing_current():
                return
            if discovered is None:
                if self.tables.error_text is None:
                    self.tables.report_incomplete_discovery()
                return
            if not discovered and self.tables.limit_reached:
                # The cap leaves the retained table unproven, so choose none. The
                # loaded tables stay choosable, and the list shows its cap notice.
                return
            ref = next(
                (
                    row.ref
                    for row in self.tables.items
                    if previous is not None and row.ref.table_name == previous.table_name
                ),
                next((row.ref for row in self.tables.items), None),
            )
            if ref is not None:

                async def already_confirmed(_message: str) -> bool:
                    return owns_document()

                await self.select_table(
                    ref.table_name, confirm=already_confirmed, activate_query=False
                )
        finally:
            if self._context_table_selection_revision == choice:
                self._context_table_selection_revision = None
                self._notify("context")

    async def _select_database(self, database: str) -> None:
        generation = self._begin_context_change(
            self._context.workgroup,
            self._context.catalog,
            database,
            clear_catalogs=False,
            clear_databases=False,
        )
        self._selection_store.set(self._selection_scope, "database", database)
        await self.query.set_context(self._context)
        if self._is_current_context(generation):
            await self._setup_view(self._active_view, generation)

    async def open_table(
        self,
        table_ref: TableRef,
        snapshot_id: int | None = None,
        *,
        confirm: Confirm | None = None,
    ) -> None:
        """Prefill one exact table in the editor without executing it."""
        prime_identity = (table_ref, snapshot_id)
        already_primed = (
            self.query.is_context_resolving and self._table_query_prime == prime_identity
        )
        if not self._is_alive() or self.query.is_executing or self.query.is_submitting:
            return
        if (
            not valid_table_ref(table_ref)
            or table_ref.connection_name != self._connection.name
            or table_ref.region != self._connection.region
        ):
            raise ValueError("table is unavailable in the active Athena source")
        previous_view = self._active_view
        previous_editor = self.export_editor_snapshot() if not already_primed else None
        previous_table = self._selected_table_ref
        if not already_primed:
            if not await self.authoring.confirm_replacement(
                confirm=confirm or _decline_sql_replace
            ):
                return
            self._prime_table_query(table_ref, snapshot_id)
        prime_token = self._table_query_prime_token
        choice_revision = self._table_query_prime_choice_revision
        primed_sql = select_starter_sql(table_ref, snapshot_id)

        def owns_resolution() -> bool:
            return (
                self._is_alive()
                and self._table_query_prime_token is prime_token
                and self._context_choice_revision == choice_revision
            )

        def restore_previous_editor() -> None:
            if (
                not already_primed
                and owns_resolution()
                and self.owns_table_query_input(prime_token)
                and previous_editor is not None
            ):
                self._selected_table_ref = previous_table
                self.install_editor_snapshot(
                    replace(
                        previous_editor,
                        context_selection_required=(
                            previous_editor.context_selection_required
                            or previous_editor.editor.context != self._context
                        ),
                    )
                )
                self._select_view_state(previous_view)
                self._notify("selected_table_ref")
                if self._context_selection_required:
                    self._workgroup_detail_error_text = _SOURCE_CONTEXT_ERROR
                    self._notify_workgroup_detail()

        try:
            if not self.owns_table_query_input(prime_token):
                return
            await self._resolve_table_context(
                table_ref, choice_revision=choice_revision, prime_token=prime_token
            )
            if not (
                owns_resolution()
                and self.owns_table_query_input(prime_token)
                and self._context.catalog == table_ref.catalog_name
                and self._context.database == table_ref.database_name
                and self._enabled_workgroup_available()
            ):
                return
            if not self.query.bind_table_document(
                expected_sql=primed_sql,
                expected_context=self._context,
                expected_editor_revision=self._table_query_prime_editor_revision,
            ) or not self.owns_table_query_input(prime_token):
                return
            before_guard = self._table_query_prime_guard_revision
            self.query.set_draft_recovery_guard(False)
            if self.query.draft_recovery_guard_revision == before_guard + 1:
                self._table_query_prime_guard_revision = before_guard + 1
                if self.owns_table_query_input(prime_token):
                    self._context_selection_required = False
                    self.query.refresh_execution_availability()
        except asyncio.CancelledError:
            restore_previous_editor()
            raise
        except Exception:
            # A superseded discovery failure belongs to the old choice. Let
            # it retire without asking the app to roll back the newer page.
            if not owns_resolution() or self.query.sql != primed_sql:
                return
            restore_previous_editor()
            raise
        finally:
            if self._table_query_prime_token is prime_token:
                self._table_query_prime = None
                self.query.end_context_resolution()

    def prime_table_query(
        self,
        table_ref: TableRef,
        snapshot_id: int | None = None,
    ) -> object:
        """Publish local handoff state before remote Athena discovery."""
        if self.authoring.dirty:
            raise ValueError("Modified SQL requires an explicit replacement decision")
        return self._prime_table_query(table_ref, snapshot_id)

    def _prime_table_query(self, table_ref: TableRef, snapshot_id: int | None) -> object:
        if (
            not self._is_alive()
            or not valid_table_ref(table_ref)
            or table_ref.connection_name != self._connection.name
            or table_ref.region != self._connection.region
        ):
            raise ValueError("table is unavailable in the active Athena source")
        starter_sql = select_starter_sql(table_ref, snapshot_id)
        before_document = self.authoring.ownership_revision
        before_guard = self.query.draft_recovery_guard_revision
        if (
            not self.authoring._adopt(starter_sql, path=None, origin="Table query")
            or self.authoring.ownership_revision != before_document + 1
        ):
            raise ValueError("SQL table request is no longer current")
        self._table_query_prime = (table_ref, snapshot_id)
        self._table_query_prime_token = object()
        self._table_query_prime_sql = starter_sql
        self._table_query_prime_choice_revision = self._context_choice_revision
        self._table_query_prime_editor_revision = self.query.editor_revision
        self._table_query_prime_document_revision = self.authoring.ownership_revision
        self._table_query_prime_guard_revision = before_guard
        self._selected_table_ref = table_ref
        token = self._table_query_prime_token
        self._select_view_state("query")
        if self.owns_table_query_input(token):
            self.query.begin_context_resolution()
        self._notify("selected_table_ref")
        return token

    def owns_table_query_input(self, prime_token: object) -> bool:
        """Check whether a transaction still owns its published editor/context."""
        return (
            self._is_alive()
            and self._table_query_prime_token is not None
            and self._table_query_prime_token is prime_token
            and self._context_choice_revision == self._table_query_prime_choice_revision
            and self._active_view == "query"
            and self.query.sql == self._table_query_prime_sql
            and self.query.editor_revision == self._table_query_prime_editor_revision
            and self.authoring.ownership_revision == self._table_query_prime_document_revision
            and self.query.draft_recovery_guard_revision == self._table_query_prime_guard_revision
        )

    def abandon_table_query_prime(self, *, prime_token: object | None = None) -> None:
        if prime_token is not None and self._table_query_prime_token is not prime_token:
            return
        self._table_query_prime = None
        self.query.end_context_resolution()

    async def _resolve_table_context(
        self, table_ref: TableRef, *, choice_revision: int, prime_token: object | None
    ) -> None:
        def choice_is_current() -> bool:
            return (
                choice_revision == self._context_choice_revision
                and self._table_query_prime_token is prime_token
            )

        if not choice_is_current():
            return
        attempted: set[str] = set()
        if (
            self._workgroup_detail is not None
            and self._workgroup_detail.summary.state == "DISABLED"
        ):
            attempted.add(self._workgroup_detail.summary.name)
        while not self._enabled_workgroup_available():

            def eligible() -> tuple[str, ...]:
                return tuple(
                    row.name
                    for row in self.workgroups
                    if row.state == "ENABLED" and row.name not in attempted
                )

            available = await self._load_until_discovered(
                lambda: bool(eligible()),
                has_more=lambda: self.has_more_workgroups,
                current_token=lambda: self._workgroup_pager.current_token,
                item_count=lambda: len(self.workgroups),
                load_more=self.load_more_workgroups,
                failed=lambda: self._workgroup_list.error_text is not None,
            )
            if not choice_is_current():
                return
            if not available:
                raise ValueError("table requires an available enabled workgroup")
            enabled_workgroup = eligible()[0]
            attempted.add(enabled_workgroup)
            # The table's own catalog and database are discovered below, so the
            # workgroup's first rows stand in meanwhile.
            await self._select_workgroup(
                enabled_workgroup,
                preferred_catalog=table_ref.catalog_name,
                preferred_database=table_ref.database_name,
                setup_active=True,
                discover_preferred=False,
            )
            if not choice_is_current():
                return
            if self._workgroup_detail_state is not PaneState.IDLE:
                raise ValueError("table requires an available enabled workgroup")
        catalog_available = await self._ensure_catalog_loaded(table_ref)
        if not choice_is_current():
            return
        if not catalog_available:
            raise ValueError("table is unavailable in the active Athena source")

        if self._context.catalog != table_ref.catalog_name:
            await self._select_catalog(
                table_ref.catalog_name,
                preferred_database=self._selection_store.get(self._selection_scope, "database"),
                setup_active=True,
                discover_preferred=False,
            )
            if not choice_is_current():
                return
        database_available = await self._ensure_database_loaded(table_ref)
        if not choice_is_current():
            return
        if not database_available:
            raise ValueError("table is unavailable in the active Athena source")
        if self._context.database != table_ref.database_name:
            await self._select_database(table_ref.database_name)
            if not choice_is_current():
                return
        if (
            not self._is_alive()
            or self._context.catalog != table_ref.catalog_name
            or self._context.database != table_ref.database_name
        ):
            raise ValueError("table is unavailable in the active Athena source")

    def _single_query_table(self) -> TableRef | None:
        if not self._is_alive() or self._active_view != "query":
            return None
        refs = self._policy.table_refs(self.query.sql, self._context)
        return refs[0] if len(refs) == 1 else None

    def can_open_table_in_glue(self) -> bool:
        """Whether :meth:`open_table_in_glue` would act: the query names one table."""
        return self._single_query_table() is not None

    def open_table_in_glue(self) -> bool:
        """Request Glue navigation for one unambiguous visible SQL table."""
        ref = self._single_query_table()
        if ref is None:
            return False
        self._hub.send(OpenGlueTableRequest(ref))
        return True

    async def load_more_workgroups(self) -> None:
        if not self._is_alive():
            return
        worker = self._workgroup_list.worker
        if self._workgroup_list.loading_more_worker is worker:
            # A second call would find the command busy, return at once and
            # clear the busy flag while the first page is still loading.
            return
        if self.has_more_workgroups and self._is_current_workgroup(worker):
            self._begin_loading_more("workgroups", worker)
            try:
                await self._run_page_command(
                    worker.pager.load_more_command.execute_async,
                    worker,
                    "workgroups",
                )
            finally:
                self._finish_loading_more("workgroups", worker)

    async def load_more_catalogs(self) -> None:
        if not self._is_alive():
            return
        worker = self._catalog_list.worker
        if self._catalog_list.loading_more_worker is worker:
            # A second call would find the command busy, return at once and
            # clear the busy flag while the first page is still loading.
            return
        if self.has_more_catalogs and self._is_current_catalog(worker):
            self._begin_loading_more("catalogs", worker)
            try:
                await self._run_page_command(
                    worker.pager.load_more_command.execute_async,
                    worker,
                    "catalogs",
                )
            finally:
                self._finish_loading_more("catalogs", worker)

    async def load_more_databases(self) -> None:
        if not self._is_alive():
            return
        worker = self._database_list.worker
        if self._database_list.loading_more_worker is worker:
            # A second call would find the command busy, return at once and
            # clear the busy flag while the first page is still loading.
            return
        if self.has_more_databases and self._is_current_database(worker):
            self._begin_loading_more("databases", worker)
            try:
                await self._run_page_command(
                    worker.pager.load_more_command.execute_async,
                    worker,
                    "databases",
                )
            finally:
                self._finish_loading_more("databases", worker)

    async def select_history_execution(self, execution_id: str) -> None:
        if not self._is_alive():
            return
        await self.history.select_execution(execution_id)
        if self.history.selected_execution_id == execution_id:
            self._selection_store.set(
                self._selection_scope,
                "history_execution_id",
                execution_id,
            )

    async def select_named_query(self, query_id: str) -> None:
        if not self._is_alive():
            return
        lifecycle_generation = self._lifecycle_generation
        context_generation = self._context_generation
        await self.saved.select_named_query(query_id)
        if lifecycle_generation != self._lifecycle_generation or not self._is_current_context(
            context_generation
        ):
            return
        if self.saved.selected_query_id == query_id:
            self._selection_store.set(
                self._selection_scope,
                "saved_query_id",
                query_id,
            )

    async def select_prepared_statement(self, name: str) -> None:
        if not self._is_alive():
            return
        lifecycle_generation = self._lifecycle_generation
        context_generation = self._context_generation
        await self.saved.select_prepared_statement(name)
        if lifecycle_generation != self._lifecycle_generation or not self._is_current_context(
            context_generation
        ):
            return
        if self.saved.selected_query_id == name:
            self._selection_store.set(
                self._selection_scope,
                "saved_query_id",
                name,
            )

    async def open_saved_in_editor(self, *, confirm: Confirm | None = None) -> None:
        if (
            not self._is_alive()
            or self.query.is_executing
            or self.query.is_submitting
            or self.query.is_context_resolving
        ):
            return
        sql = self.saved.selected_sql()
        if sql is None:
            return
        selected_id = self.saved.selected_query_id
        kind = self.saved.selected_kind
        revision = self.saved.selection_revision
        context = self._context_generation
        document = self.authoring.ownership_revision

        def still_selected() -> bool:
            return (
                self._is_current_context(context)
                and self.saved.selection_revision == revision
                and self.saved.selected_kind is kind
                and self.saved.selected_query_id == selected_id
                and self.saved.selected_sql() == sql
            )

        if (
            not await self.authoring.replace_sql(
                sql,
                confirm=confirm or _decline_sql_replace,
                origin="AWS named query"
                if kind is SavedQueryKind.NAMED
                else "AWS prepared statement",
                still_selected=still_selected,
            )
            or not still_selected()
            or self.authoring.ownership_revision != document + 1
        ):
            return
        if selected_id is not None:
            self._selection_store.set(
                self._selection_scope,
                "saved_query_id",
                selected_id,
            )
        await self.select_view("query")

    async def open_history_results(self) -> None:
        if not self._is_alive():
            return
        execution_id = self.history.selected_execution_id
        if execution_id is None:
            return
        context_generation = self._context_generation
        task = asyncio.current_task()
        await self.results.load(execution_id, from_history=True)
        if (
            (task is not None and task.cancelling())
            or not self._is_current_context(context_generation)
            or self.history.selected_execution_id != execution_id
            # results.load returns normally when another load or a reset
            # superseded it; only switch to the rows that were requested.
            or self.results.execution_id != execution_id
            or not self.results.from_history
        ):
            return
        await self.select_view("results")

    async def refresh_workgroups(self) -> None:
        if not self._is_alive():
            return
        self._workgroup_list.generation += 1
        worker = self._replace_workgroup_worker()
        self._workgroup_list.error_text = None
        self._workgroup_list.state = PaneState.LOADING
        self._notify_context_lists("workgroups")
        await self._run_page_command(
            worker.pager.refresh_command.execute_async,
            worker,
            "workgroups",
        )

    async def refresh_query_context(self) -> None:
        if not self._is_alive():
            return
        self.completion.invalidate()
        # Reserve existing metadata guards too, including recovery selectors
        # awaiting an older request. This changes no query/editor identity.
        self._context_generation += 1
        self._query_refresh_generation += 1
        request = self._query_refresh_generation
        choice = self._context_choice_revision
        lifecycle = self._lifecycle_generation
        task = asyncio.current_task()

        def owns_request() -> bool:
            return (
                self._is_alive()
                and request == self._query_refresh_generation
                and choice == self._context_choice_revision
                and lifecycle == self._lifecycle_generation
            )

        if task is not None:
            self._page_tasks.add(task)
        try:
            if all(self._context.cache_key) and not self._context_selection_required:
                current = await self._refresh_complete_query_context(owns_request)
            else:
                await self._refresh_query_context()
                current = owns_request()
            if (
                current
                and owns_request()
                and not self._context_selection_required
                and all(self._context.cache_key)
            ):
                await self.tables.refresh()
        finally:
            if task is not None:
                self._page_tasks.discard(task)

    async def _refresh_complete_query_context(self, owns_request: Callable[[], bool]) -> bool:
        context = self._context
        generation = self._context_generation

        def current() -> bool:
            return owns_request() and self._is_current_context(generation)

        workgroups = await self._refresh_choices(
            "workgroups",
            lambda token: self._client.list_workgroups_page(start_token=token),
            valid=valid_athena_workgroup_summary,
            identity=lambda row: row.name,
            selected=lambda row: row.name == context.workgroup,
            current=current,
        )
        if not current():
            return False
        if workgroups is not None and workgroups.selected_present is False:
            if workgroups.rows:
                await self._select_workgroup(
                    workgroups.rows[0].name,
                    preferred_catalog=context.catalog,
                    preferred_database=context.database,
                    setup_active=True,
                    discover_preferred=False,
                )
            else:
                await self._clear_query_context()
            return owns_request()

        await self._refresh_workgroup_detail(context.workgroup, current)
        if not current():
            return False
        catalogs = await self._refresh_choices(
            "catalogs",
            lambda token: self._client.list_catalogs_page(
                workgroup=context.workgroup, start_token=token
            ),
            valid=valid_athena_catalog_summary,
            identity=lambda row: row.name,
            selected=lambda row: row.name == context.catalog,
            current=current,
        )
        if not current():
            return False
        if catalogs is not None and catalogs.selected_present is False:
            if catalogs.rows:
                await self._select_catalog(
                    catalogs.rows[0].name,
                    preferred_database=context.database,
                    setup_active=True,
                    discover_preferred=False,
                )
            else:
                changed = self._begin_context_change(
                    context.workgroup, "", "", clear_catalogs=False, clear_databases=True
                )
                self._selection_store.discard(self._selection_scope, "catalog")
                self._selection_store.discard(self._selection_scope, "database")
                await self.query.set_context(self._context)
                await self._setup_active_view(True, changed)
            return owns_request()

        databases = await self._refresh_choices(
            "databases",
            lambda token: self._client.list_databases_page(
                context.catalog, workgroup=context.workgroup, start_token=token
            ),
            valid=lambda row: (
                valid_database_summary(row)
                and row.ref.connection_name == context.connection_name
                and row.ref.region == context.region
                and row.ref.catalog_name == context.catalog
            ),
            identity=lambda row: row.ref,
            selected=lambda row: row.ref.database_name == context.database,
            current=current,
        )
        if not current():
            return False
        if databases is not None and databases.selected_present is False:
            if databases.rows:
                await self._select_database(databases.rows[0].ref.database_name)
            else:
                changed = self._begin_context_change(
                    context.workgroup,
                    context.catalog,
                    "",
                    clear_catalogs=False,
                    clear_databases=False,
                )
                self._selection_store.discard(self._selection_scope, "database")
                await self.query.set_context(self._context)
                await self._setup_active_view(True, changed)
            return owns_request()
        return current()

    async def _refresh_choices(
        self,
        kind: _ContextKind,
        fetch: Callable[[str | None], Awaitable[tuple[list[T], str | None]]],
        *,
        valid: Callable[[T], bool],
        identity: Callable[[T], object],
        selected: Callable[[T], bool],
        current: Callable[[], bool],
    ) -> _RefreshedChoices[T] | None:
        previous_count = len(self._list(kind).worker.pager.items)
        # Keep loaded controls usable while detached stages fetch. Mutating
        # their loading states here would outlive a superseded request.
        seen_rows: set[object] = set()

        async def checked_fetch(token: str | None) -> tuple[list[T], str | None]:
            # VMx can release its cancelled awaiter before this actual read
            # finishes. Retain the provider task until shutdown drains it.
            task = asyncio.current_task()
            if task is not None:
                self._page_tasks.add(task)
                task.add_done_callback(self._page_tasks.discard)
            rows, next_token = await fetch(token)
            if task is not None and task.cancelling():
                raise asyncio.CancelledError
            if not current():
                return [], None
            if (
                type(rows) is not list
                or not all(valid(row) for row in rows)
                or not optional_non_empty_exact_string(next_token)
            ):
                raise ValueError("Athena metadata response identity mismatch")
            for row in rows:
                key = identity(row)
                if key in seen_rows:
                    raise ValueError("Athena metadata response repeats an identity")
                seen_rows.add(key)
            return rows, next_token

        pager = SnapshotTokenPager(checked_fetch, max_items=_MAX_CONTEXT_ITEMS)
        try:
            if not current():
                return None
            await pager.refresh_command.execute_async()
            seen_tokens: set[str] = set()
            empty_pages = 0
            for _ in range(_DISCOVERY_PAGE_LIMIT):
                if not current():
                    return None
                if (
                    any(selected(row) for row in pager.items) and len(pager.items) >= previous_count
                ) or pager.current_token is None:
                    break
                token = pager.current_token
                if token in seen_tokens:
                    break
                seen_tokens.add(token)
                count = len(pager.items)
                try:
                    await pager.load_more_command.execute_async()
                except PagerCollectionLimitError:
                    # The pager keeps its rows and records the limit; a reached
                    # limit is incomplete discovery, not removal (see below).
                    break
                empty_pages = empty_pages + 1 if len(pager.items) == count else 0
                if empty_pages > _DISCOVERY_EMPTY_PAGE_LIMIT:
                    break
            if not current():
                return None
            present: bool | None = any(selected(row) for row in pager.items)
            if not present and (pager.current_token is not None or pager.limit_reached):
                present = None
            lst = self._list(kind)
            old_worker = lst.worker
            self._finish_loading_more(kind, old_worker)
            if not current():
                return None
            lst.generation += 1
            worker: _PageWorker[Any]
            if kind == "workgroups":
                worker = self._make_workgroup_worker()
            elif kind == "catalogs":
                worker = self._make_catalog_worker(self._context.workgroup)
            else:
                worker = self._make_database_worker(self._context.workgroup, self._context.catalog)
            # kind couples the staged row type to its installed pager.
            target_pager = cast("SnapshotTokenPager[T, str]", worker.pager)
            target_pager.restore(
                pager.items, pager.current_token, limit_reached=pager.limit_reached
            )
            lst.worker = worker
            old_worker.pager.dispose()
            self._set_list_state(kind, PaneState.IDLE if pager.items else PaneState.EMPTY)
            self._notify_context_lists(kind)
            return _RefreshedChoices(tuple(pager.items), present)
        except Exception as exc:
            if not current():
                return None
            if isinstance(exc, ProviderError):
                state, error = map_provider_error(exc, fallback=_CONTEXT_ERROR)
            else:
                state, error = map_unexpected_error(fallback=_CONTEXT_ERROR)
                report_unexpected_service_error(
                    self._hub,
                    service="athena",
                    operation=f"refresh_{kind}",
                    error=exc,
                    source=self._connection.name,
                    region=self._connection.region,
                )
            if current():
                self._set_list_error(kind, state, error)
            return None
        finally:
            pager.dispose()

    async def _refresh_workgroup_detail(self, workgroup: str, current: Callable[[], bool]) -> None:
        try:
            if not current():
                return
            detail = await self._client.get_workgroup(workgroup)
            task = asyncio.current_task()
            if task is not None and task.cancelling():
                raise asyncio.CancelledError
            if not current():
                return
            if not valid_athena_workgroup_detail(detail) or detail.summary.name != workgroup:
                raise ValueError("Athena workgroup response identity mismatch")
            self._workgroup_detail = detail
            self._workgroup_detail_state = PaneState.IDLE
            self._workgroup_detail_error_text = None
        except Exception as exc:
            if not current():
                return
            self._workgroup_detail = None
            if isinstance(exc, ProviderError):
                state, error = map_provider_error(exc, fallback=_WORKGROUP_DETAIL_ERROR)
            else:
                state, error = map_unexpected_error(fallback=_WORKGROUP_DETAIL_ERROR)
                report_unexpected_service_error(
                    self._hub,
                    service="athena",
                    operation="refresh_workgroup",
                    error=exc,
                    source=self._connection.name,
                    region=self._connection.region,
                )
            if not current():
                return
            self._workgroup_detail_state = state
            self._workgroup_detail_error_text = error
        if current():
            self._notify_workgroup_detail()

    async def _refresh_query_context(self) -> None:
        if not self._is_alive():
            return
        workgroup = self._context.workgroup
        context_generation = self._context_generation
        workgroup_generation = self._workgroup_list.generation + 1
        await self.refresh_workgroups()
        if (
            not self._is_current_context(context_generation)
            or workgroup_generation != self._workgroup_list.generation
        ):
            return
        if self._workgroup_list.state not in {
            PaneState.IDLE,
            PaneState.EMPTY,
        }:
            return
        if self._context_selection_required:
            return
        if workgroup:
            available = await self._load_until_discovered(
                lambda: any(row.name == workgroup for row in self.workgroups),
                has_more=lambda: self.has_more_workgroups,
                current_token=lambda: self._workgroup_pager.current_token,
                item_count=lambda: len(self.workgroups),
                load_more=self.load_more_workgroups,
                failed=lambda: self._workgroup_list.error_text is not None,
            )
            if (
                available is None
                or (not available and self.workgroup_limit_reached)
                or not self._is_current_context(context_generation)
                or workgroup_generation != self._workgroup_list.generation
            ):
                return
        workgroup_names = tuple(row.name for row in self.workgroups)
        if not workgroup_names:
            await self._clear_query_context()
            return
        if workgroup not in workgroup_names:
            await self._select_workgroup(
                workgroup_names[0],
                preferred_catalog=self._selection_store.get(
                    self._selection_scope,
                    "catalog",
                ),
                preferred_database=self._selection_store.get(
                    self._selection_scope,
                    "database",
                ),
                setup_active=True,
            )
            return
        if (
            self._workgroup_detail_state is PaneState.IDLE
            and self._catalog_list.state is PaneState.IDLE
            and self._database_list.state is PaneState.IDLE
            and all(self._context.cache_key)
            and self._workgroup_allows_execution()
        ):
            return
        await self._select_workgroup(
            workgroup,
            preferred_catalog=self._selection_store.get(
                self._selection_scope,
                "catalog",
            ),
            preferred_database=self._selection_store.get(
                self._selection_scope,
                "database",
            ),
            setup_active=True,
        )

    def credential_recovery_state(self) -> PaneState:
        """Return the terminal state of the currently loaded read-only surface."""
        if self._active_view == "history":
            return self.history.state
        if self._active_view == "saved":
            if self.saved.named_state in _RECOVERY_FAILURE_STATES:
                return self.saved.named_state
            if self.saved.prepared_state in _RECOVERY_FAILURE_STATES:
                return self.saved.prepared_state
            return (
                PaneState.IDLE
                if PaneState.IDLE in {self.saved.named_state, self.saved.prepared_state}
                else PaneState.EMPTY
            )
        if self._active_view == "results" and self.results.execution_id is not None:
            return self.results.state
        context_states = (
            self._workgroup_list.state,
            self._workgroup_detail_state,
            self._catalog_list.state,
            self._database_list.state,
        )
        failure = next(
            (state for state in context_states if state in _RECOVERY_FAILURE_STATES),
            None,
        )
        return failure or self._workgroup_list.state

    async def _clear_query_context(self) -> None:
        self._begin_context_change(
            "",
            "",
            "",
            clear_catalogs=True,
            clear_databases=True,
        )
        self._workgroup_detail = None
        self._workgroup_detail_state = PaneState.EMPTY
        self._workgroup_detail_error_text = None
        self._clear_context_store()
        self._notify_workgroup_detail()
        await self.query.set_context(self._context)

    def close_input_admission(self) -> None:
        """Reserve this outgoing page against queued editor/selector actions."""
        self._input_admission_closed = True
        self.query.close_input_admission()
        self.authoring.close_input_admission()
        self.completion.close_input_admission()
        self.exports.close_input_admission()

    async def shutdown(self) -> None:
        async with self._shutdown_lock:
            if self._disposed or self._shutdown_complete:
                return
            if not self._input_admission_closed:
                self.close_input_admission()
            self._shutdown_started = True
            self._lifecycle_generation += 1
            self._context_generation += 1
            self._workgroup_list.generation += 1
            self._catalog_list.generation += 1
            self._database_list.generation += 1
            self._context = QueryContext(
                self._connection.name,
                self._connection.region,
                "",
                "",
                "",
            )
            self._workgroup_pager.dispose()
            self._catalog_pager.dispose()
            self._database_pager.dispose()
            self._workgroup_list.state = PaneState.EMPTY
            self._catalog_list.state = PaneState.EMPTY
            self._database_list.state = PaneState.EMPTY
            self._workgroup_detail = None
            self._workgroup_detail_state = PaneState.EMPTY
            self._workgroup_detail_error_text = None
            self._notify("context")
            self._notify_context_lists()
            self._notify_workgroup_detail()
            await asyncio.gather(
                self.query.shutdown(),
                self.history.shutdown(),
                self.saved.shutdown(),
                self.tables.shutdown(),
                self.authoring.shutdown(),
                self.completion.shutdown(),
                self.exports.aclose(),
            )
            await self._drain_page_tasks()
            self._shutdown_complete = True

    def _on_dispose(self) -> None:
        if not self._input_admission_closed:
            self.close_input_admission()
        self._lifecycle_generation += 1
        self._context_generation += 1

    async def _select_workgroup(
        self,
        workgroup: str,
        *,
        preferred_catalog: str | None,
        preferred_database: str | None,
        setup_active: bool,
        discover_preferred: bool = True,
    ) -> None:
        generation = self._begin_context_change(
            workgroup,
            "",
            "",
            clear_catalogs=True,
            clear_databases=True,
        )
        self._selection_store.set(self._selection_scope, "workgroup", workgroup)
        await self.query.set_context(self._context)
        if not self._is_current_context(generation):
            return
        if not await self._load_workgroup_detail(workgroup, generation):
            await self._setup_active_view(setup_active, generation)
            return
        await self._refresh_catalogs(generation)
        if not self._is_current_context(generation):
            return
        if self._catalog_list.state not in {PaneState.IDLE, PaneState.EMPTY}:
            await self._setup_active_view(setup_active, generation)
            return
        if discover_preferred and preferred_catalog is not None:
            discovered = await self._discover_listed(
                "catalogs",
                lambda: any(row.name == preferred_catalog for row in self.catalogs),
                self.load_more_catalogs,
            )
            if not self._is_current_context(generation) or discovered is None:
                await self._setup_active_view(setup_active, generation)
                return
        catalog_names = tuple(row.name for row in self.catalogs)
        catalog = (
            preferred_catalog
            if preferred_catalog in catalog_names
            else next(iter(catalog_names), None)
        )
        if catalog is None:
            self._selection_store.discard(self._selection_scope, "catalog")
            self._selection_store.discard(self._selection_scope, "database")
            await self._setup_active_view(setup_active, generation)
            return
        await self._select_catalog(
            catalog,
            preferred_database=preferred_database,
            setup_active=setup_active,
            discover_preferred=discover_preferred,
        )

    async def _select_catalog(
        self,
        catalog: str,
        *,
        preferred_database: str | None,
        setup_active: bool,
        discover_preferred: bool = True,
    ) -> None:
        generation = self._begin_context_change(
            self._context.workgroup,
            catalog,
            "",
            clear_catalogs=False,
            clear_databases=True,
        )
        self._selection_store.set(self._selection_scope, "catalog", catalog)
        await self.query.set_context(self._context)
        if not self._is_current_context(generation):
            return
        await self._refresh_databases(generation)
        if not self._is_current_context(generation):
            return
        if self._database_list.state not in {PaneState.IDLE, PaneState.EMPTY}:
            await self._setup_active_view(setup_active, generation)
            return
        if discover_preferred and preferred_database is not None:
            discovered = await self._discover_listed(
                "databases",
                lambda: any(row.ref.database_name == preferred_database for row in self.databases),
                self.load_more_databases,
            )
            if not self._is_current_context(generation) or discovered is None:
                await self._setup_active_view(setup_active, generation)
                return
        database_names = tuple(row.ref.database_name for row in self.databases)
        database = (
            preferred_database
            if preferred_database in database_names
            else next(iter(database_names), None)
        )
        if database is None:
            self._selection_store.discard(self._selection_scope, "database")
            await self._setup_active_view(setup_active, generation)
            return
        final_generation = self._begin_context_change(
            self._context.workgroup,
            catalog,
            database,
            clear_catalogs=False,
            clear_databases=False,
        )
        self._selection_store.set(self._selection_scope, "database", database)
        await self.query.set_context(self._context)
        if setup_active and self._is_current_context(final_generation):
            await self._setup_view(self._active_view, final_generation)

    async def _ensure_catalog_loaded(self, table_ref: TableRef) -> bool:
        def matches() -> bool:
            return any(row.name == table_ref.catalog_name for row in self.catalogs)

        discovery = await self._load_until_discovered(
            matches,
            has_more=lambda: self.has_more_catalogs,
            current_token=lambda: self._catalog_pager.current_token,
            item_count=lambda: len(self.catalogs),
            load_more=self.load_more_catalogs,
            failed=lambda: self._catalog_list.error_text is not None,
        )
        if discovery is None:
            raise ProviderError("Athena catalog discovery did not complete")
        return discovery

    async def _ensure_database_loaded(self, table_ref: TableRef) -> bool:
        def matches() -> bool:
            return any(
                row.ref.database_name == table_ref.database_name
                and row.ref.catalog_name == table_ref.catalog_name
                and row.ref.connection_name == table_ref.connection_name
                and row.ref.region == table_ref.region
                for row in self.databases
            )

        discovery = await self._load_until_discovered(
            matches,
            has_more=lambda: self.has_more_databases,
            current_token=lambda: self._database_pager.current_token,
            item_count=lambda: len(self.databases),
            load_more=self.load_more_databases,
            failed=lambda: self._database_list.error_text is not None,
        )
        if discovery is None:
            raise ProviderError("Athena database discovery did not complete")
        return discovery

    async def _discover_listed(
        self,
        kind: _ContextKind,
        available: Callable[[], bool],
        load_more: Callable[[], Awaitable[None]],
    ) -> bool | None:
        """Page one context list until ``available``.

        A remembered choice may be on a later page. None means a page failed (its
        error shows) or the list was superseded, so the caller keeps the stored
        choice. A list that ends, cycles or reaches its page or item bound without
        the choice is False: the caller falls back to the first row, so the page
        keeps a usable context.
        """
        listing = self._list(kind)
        worker = listing.worker

        def current() -> bool:
            return self._is_alive() and listing.worker is worker

        discovered = await self._load_until_discovered(
            available,
            has_more=lambda: current() and worker.pager.current_token is not None,
            current_token=lambda: worker.pager.current_token,
            item_count=lambda: len(worker.pager.items),
            load_more=load_more,
            failed=lambda: not current() or listing.error_text is not None,
        )
        if discovered:
            return True
        if not current() or listing.error_text is not None:
            return None
        return False

    async def _load_until_discovered(
        self,
        available: Callable[[], bool],
        *,
        has_more: Callable[[], bool],
        current_token: Callable[[], str | None],
        item_count: Callable[[], int],
        load_more: Callable[[], Awaitable[None]],
        failed: Callable[[], bool],
    ) -> bool | None:
        seen_tokens: set[str] = set()
        empty_pages = 0
        request_count = 0
        while not available() and has_more():
            token = current_token()
            if token is None or token in seen_tokens or request_count >= _DISCOVERY_PAGE_LIMIT:
                return None
            seen_tokens.add(token)
            count_before = item_count()
            await load_more()
            request_count += 1
            if failed():
                return None
            if available():
                return True
            count_after = item_count()
            if count_after == count_before:
                empty_pages += 1
                if empty_pages > _DISCOVERY_EMPTY_PAGE_LIMIT:
                    return None
            else:
                empty_pages = 0
            next_token = current_token()
            if next_token is not None and next_token in seen_tokens:
                return None
        return available()

    def _begin_context_change(
        self,
        workgroup: str,
        catalog: str,
        database: str,
        *,
        clear_catalogs: bool,
        clear_databases: bool,
    ) -> int:
        self.completion.invalidate(notify=False)
        self._context_generation += 1
        generation = self._context_generation
        self._context = QueryContext(
            self._connection.name,
            self._connection.region,
            workgroup,
            catalog,
            database,
        )
        self.tables.replace_context(self._context)
        if not self.query.is_context_resolving:
            self._selected_table_ref = None
        self.results.clear()
        self.history.replace_context(self._context)
        self.saved.replace_workgroup(workgroup)
        self._loaded_views.discard("history")
        self._loaded_views.discard("saved")
        if clear_catalogs:
            self._catalog_list.generation += 1
            self._replace_catalog_worker(workgroup)
            self._catalog_list.state = PaneState.EMPTY
            self._catalog_list.error_text = None
        if clear_databases:
            self._database_list.generation += 1
            self._replace_database_worker(workgroup, catalog)
            self._database_list.state = PaneState.EMPTY
            self._database_list.error_text = None
        self._notify("context")
        self._notify_context_lists()
        return generation

    async def _load_workgroup_detail(
        self,
        workgroup: str,
        context_generation: int,
    ) -> bool:
        previous = (
            self._workgroup_detail,
            self._workgroup_detail_state,
            self._workgroup_detail_error_text,
        )
        self._workgroup_detail = None
        self._workgroup_detail_state = PaneState.LOADING
        self._workgroup_detail_error_text = None
        self._notify_workgroup_detail()
        task = asyncio.current_task()
        if task is not None:
            self._page_tasks.add(task)
        try:
            detail = await self._client.get_workgroup(workgroup)
            if task is not None and task.cancelling():
                raise asyncio.CancelledError
            if detail.summary.name != workgroup:
                raise ValueError("Athena workgroup response identity mismatch")
        except asyncio.CancelledError:
            if self._is_current_context(context_generation):
                old_detail, old_state, old_error = previous
                if old_detail is not None and old_detail.summary.name != workgroup:
                    old_detail, old_state, old_error = None, PaneState.EMPTY, None
                if old_state is PaneState.LOADING:
                    old_state = PaneState.IDLE if old_detail is not None else PaneState.EMPTY
                    old_error = None
                self._workgroup_detail = old_detail
                self._workgroup_detail_state = old_state
                self._workgroup_detail_error_text = old_error
                self._notify_workgroup_detail()
            raise
        except ProviderError as exc:
            if self._is_current_context(context_generation):
                state, error_text = map_provider_error(
                    exc,
                    fallback=_WORKGROUP_DETAIL_ERROR,
                )
                self._workgroup_detail_state = state
                self._workgroup_detail_error_text = error_text
                self._notify_workgroup_detail()
            return False
        except Exception as exc:
            if self._is_current_context(context_generation):
                report_unexpected_service_error(
                    self._hub,
                    service="athena",
                    operation="get_workgroup",
                    error=exc,
                    source=self._connection.name,
                    region=self._connection.region,
                )
                state, error_text = map_unexpected_error(
                    fallback=_WORKGROUP_DETAIL_ERROR,
                )
                self._workgroup_detail_state = state
                self._workgroup_detail_error_text = error_text
                self._notify_workgroup_detail()
            return False
        finally:
            if task is not None:
                self._page_tasks.discard(task)
        if not self._is_current_context(context_generation):
            return False
        self._workgroup_detail = detail
        self._workgroup_detail_state = PaneState.IDLE
        self._workgroup_detail_error_text = None
        self._notify_workgroup_detail()
        return True

    async def _refresh_catalogs(self, context_generation: int) -> None:
        worker = self._catalog_list.worker
        self._catalog_list.error_text = None
        self._catalog_list.state = PaneState.LOADING
        self._notify_context_lists("catalogs")
        await self._run_page_command(
            worker.pager.refresh_command.execute_async,
            worker,
            "catalogs",
        )
        if not self._is_current_context(context_generation):
            return

    async def _refresh_databases(self, context_generation: int) -> None:
        worker = self._database_list.worker
        self._database_list.error_text = None
        self._database_list.state = PaneState.LOADING
        self._notify_context_lists("databases")
        await self._run_page_command(
            worker.pager.refresh_command.execute_async,
            worker,
            "databases",
        )
        if not self._is_current_context(context_generation):
            return

    async def _setup_active_view(self, setup_active: bool, generation: int) -> None:
        """Reload the open tab when a context change stops before it chooses a database.

        Every context change empties History and Saved, so an early exit must
        reload the one on screen. ``_setup_view`` skips a superseded generation.
        """
        if setup_active:
            await self._setup_view(self._active_view, generation)

    async def _setup_view(self, view: AthenaView, generation: int) -> None:
        if (
            not self._is_current_context(generation)
            or view in self._loaded_views
            or view in {"query", "results"}
        ):
            return
        if view == "history":
            await self.history.setup()
            if not self._is_current_context(generation):
                return
            await self._restore_history_selection()
        else:
            await self.saved.setup()
            if not self._is_current_context(generation):
                return
            await self._restore_saved_selection()
        if self._is_current_context(generation):
            self._loaded_views.add(view)

    async def _restore_history_selection(self) -> None:
        stored_id = self._selection_store.get(
            self._selection_scope,
            "history_execution_id",
        )
        ids = tuple(row.ref.execution_id for row in self.history.items)
        selected_id = stored_id if stored_id in ids else next(iter(ids), None)
        if selected_id is None:
            self._selection_store.discard(
                self._selection_scope,
                "history_execution_id",
            )
            return
        await self.history.select_execution(selected_id)
        if self.history.selected_execution_id == selected_id:
            self._selection_store.set(
                self._selection_scope,
                "history_execution_id",
                selected_id,
            )

    async def _restore_saved_selection(self) -> None:
        stored_id = self._selection_store.get(
            self._selection_scope,
            "saved_query_id",
        )
        named_ids = tuple(query.query_id for query in self.saved.named_queries)
        prepared_names = tuple(summary.name for summary in self.saved.prepared_statements)
        if stored_id in named_ids:
            await self.saved.select_named_query(stored_id)
        elif stored_id in prepared_names:
            await self.saved.select_prepared_statement(stored_id)
        elif named_ids:
            await self.saved.select_named_query(named_ids[0])
        elif prepared_names:
            await self.saved.select_prepared_statement(prepared_names[0])
        selected_id = self.saved.selected_query_id
        if selected_id is None:
            self._selection_store.discard(
                self._selection_scope,
                "saved_query_id",
            )
        else:
            self._selection_store.set(
                self._selection_scope,
                "saved_query_id",
                selected_id,
            )

    async def _run_page_command(
        self,
        command: Callable[[], Awaitable[None]],
        worker: _PageWorker[Any],
        kind: _ContextKind,
    ) -> None:
        task = asyncio.current_task()
        if task is not None:
            self._page_tasks.add(task)
        try:
            await command()
        except PagerCollectionLimitError:
            if self._is_current_worker(worker, kind):
                self._list(kind).error_text = None
                items = {
                    "workgroups": self.workgroups,
                    "catalogs": self.catalogs,
                    "databases": self.databases,
                }[kind]
                self._set_list_state(kind, PaneState.IDLE if items else PaneState.EMPTY)
                self._notify_context_lists(kind)
            return
        except ProviderError as exc:
            if self._is_current_worker(worker, kind):
                state, error_text = map_provider_error(
                    exc,
                    fallback=_CONTEXT_ERROR,
                )
                self._set_list_error(kind, state, error_text)
            return
        except Exception as exc:
            if self._is_current_worker(worker, kind):
                state, error_text = map_unexpected_error(
                    fallback=_CONTEXT_ERROR,
                )
                report_unexpected_service_error(
                    self._hub,
                    service="athena",
                    operation=f"list_{kind}",
                    error=exc,
                    source=self._connection.name,
                    region=self._connection.region,
                )
                self._set_list_error(kind, state, error_text)
            return
        finally:
            if task is not None:
                self._page_tasks.discard(task)
        if not self._is_current_worker(worker, kind):
            return
        items = {
            "workgroups": self.workgroups,
            "catalogs": self.catalogs,
            "databases": self.databases,
        }[kind]
        self._set_list_state(kind, PaneState.IDLE if items else PaneState.EMPTY)
        self._notify_context_lists(kind)

    def _make_workgroup_worker(self) -> _PageWorker[AthenaWorkgroupSummary]:
        generation = self._workgroup_list.generation
        worker: _PageWorker[AthenaWorkgroupSummary] = _PageWorker(generation)

        async def fetch(
            token: str | None,
        ) -> tuple[list[AthenaWorkgroupSummary], str | None]:
            task = asyncio.current_task()
            if task is not None:
                self._page_tasks.add(task)
                task.add_done_callback(self._page_tasks.discard)
            rows, next_token = await self._client.list_workgroups_page(
                start_token=token,
            )
            if not self._is_current_workgroup(worker):
                return [], None
            return rows, next_token

        worker.pager = SnapshotTokenPager(fetch, max_items=_MAX_CONTEXT_ITEMS)
        return worker

    def _make_catalog_worker(self, workgroup: str) -> _PageWorker[AthenaCatalogSummary]:
        generation = self._catalog_list.generation
        worker: _PageWorker[AthenaCatalogSummary] = _PageWorker(generation)

        async def fetch(
            token: str | None,
        ) -> tuple[list[AthenaCatalogSummary], str | None]:
            task = asyncio.current_task()
            if task is not None:
                self._page_tasks.add(task)
                task.add_done_callback(self._page_tasks.discard)
            if not workgroup:
                return [], None
            rows, next_token = await self._client.list_catalogs_page(
                workgroup=workgroup,
                start_token=token,
            )
            if not self._is_current_catalog(worker):
                return [], None
            return rows, next_token

        worker.pager = SnapshotTokenPager(fetch, max_items=_MAX_CONTEXT_ITEMS)
        return worker

    def _make_database_worker(
        self,
        workgroup: str,
        catalog: str,
    ) -> _PageWorker[DatabaseSummary]:
        generation = self._database_list.generation
        worker: _PageWorker[DatabaseSummary] = _PageWorker(generation)

        async def fetch(
            token: str | None,
        ) -> tuple[list[DatabaseSummary], str | None]:
            task = asyncio.current_task()
            if task is not None:
                self._page_tasks.add(task)
                task.add_done_callback(self._page_tasks.discard)
            if not workgroup or not catalog:
                return [], None
            rows, next_token = await self._client.list_databases_page(
                catalog,
                workgroup=workgroup,
                start_token=token,
            )
            if not self._is_current_database(worker):
                return [], None
            for row in rows:
                if (
                    row.ref.connection_name != self._connection.name
                    or row.ref.region != self._connection.region
                    or row.ref.catalog_name != catalog
                ):
                    raise ValueError("Athena database response identity mismatch")
            return rows, next_token

        worker.pager = SnapshotTokenPager(fetch, max_items=_MAX_CONTEXT_ITEMS)
        return worker

    def _replace_workgroup_worker(self) -> _PageWorker[AthenaWorkgroupSummary]:
        old_worker = self._workgroup_list.worker
        self._finish_loading_more("workgroups", old_worker)
        worker = self._make_workgroup_worker()
        self._workgroup_list.worker = worker
        old_worker.pager.dispose()
        return worker

    def _replace_catalog_worker(self, workgroup: str) -> _PageWorker[AthenaCatalogSummary]:
        old_worker = self._catalog_list.worker
        self._finish_loading_more("catalogs", old_worker)
        worker = self._make_catalog_worker(workgroup)
        self._catalog_list.worker = worker
        old_worker.pager.dispose()
        return worker

    def _replace_database_worker(
        self,
        workgroup: str,
        catalog: str,
    ) -> _PageWorker[DatabaseSummary]:
        old_worker = self._database_list.worker
        self._finish_loading_more("databases", old_worker)
        worker = self._make_database_worker(workgroup, catalog)
        self._database_list.worker = worker
        old_worker.pager.dispose()
        return worker

    def _is_current_workgroup(
        self,
        worker: _PageWorker[AthenaWorkgroupSummary],
    ) -> bool:
        return (
            worker is self._workgroup_list.worker
            and worker.generation == self._workgroup_list.generation
            and self._is_alive()
        )

    def _is_current_catalog(
        self,
        worker: _PageWorker[AthenaCatalogSummary],
    ) -> bool:
        return (
            worker is self._catalog_list.worker
            and worker.generation == self._catalog_list.generation
            and self._is_alive()
        )

    def _is_current_database(
        self,
        worker: _PageWorker[DatabaseSummary],
    ) -> bool:
        return (
            worker is self._database_list.worker
            and worker.generation == self._database_list.generation
            and self._is_alive()
        )

    def _is_current_worker(
        self,
        worker: _PageWorker[Any],
        kind: _ContextKind,
    ) -> bool:
        if kind == "workgroups":
            return worker is self._workgroup_list.worker and self._is_alive()
        if kind == "catalogs":
            return worker is self._catalog_list.worker and self._is_alive()
        return worker is self._database_list.worker and self._is_alive()

    def _is_current_context(self, generation: int) -> bool:
        return generation == self._context_generation and self._is_alive()

    def _list(self, kind: _ContextKind) -> _ContextList[Any]:
        if kind == "workgroups":
            return self._workgroup_list
        if kind == "catalogs":
            return self._catalog_list
        return self._database_list

    @property
    def _workgroup_pager(self) -> SnapshotTokenPager[AthenaWorkgroupSummary, str]:
        return self._workgroup_list.worker.pager

    @property
    def _catalog_pager(self) -> SnapshotTokenPager[AthenaCatalogSummary, str]:
        return self._catalog_list.worker.pager

    @property
    def _database_pager(self) -> SnapshotTokenPager[DatabaseSummary, str]:
        return self._database_list.worker.pager

    def _is_alive(self) -> bool:
        return (
            not self._disposed and not self._shutdown_started and not self._input_admission_closed
        )

    @property
    def is_alive(self) -> bool:
        """Whether the page still admits input: not disposed and not shutting down."""
        return self._is_alive()

    async def _drain_page_tasks(self) -> None:
        current = asyncio.current_task()
        cancellation_count = current.cancelling() if current is not None else 0
        cancelled = False
        while True:
            tasks = {task for task in self._page_tasks if task is not current and not task.done()}
            if not tasks:
                if cancelled:
                    raise asyncio.CancelledError
                return
            for task in tasks:
                task.cancel()
            for task in tasks:
                while not task.done():
                    try:
                        await asyncio.shield(task)
                    except asyncio.CancelledError:
                        current_count = current.cancelling() if current is not None else 0
                        if current_count > cancellation_count:
                            cancelled = True
                            cancellation_count = current_count
                        continue
                if not task.cancelled():
                    with contextlib.suppress(Exception):
                        task.result()

    def _set_list_error(
        self,
        kind: _ContextKind,
        state: PaneState,
        error_text: str,
    ) -> None:
        lst = self._list(kind)
        lst.state = state
        lst.error_text = error_text
        self._notify_context_lists(kind)

    def _set_list_state(
        self,
        kind: _ContextKind,
        state: PaneState,
    ) -> None:
        lst = self._list(kind)
        lst.state = state
        if state in {PaneState.IDLE, PaneState.EMPTY}:
            lst.error_text = None

    def _begin_loading_more(
        self,
        kind: _ContextKind,
        worker: _PageWorker[Any],
    ) -> None:
        lst = self._list(kind)
        lst.loading_more_worker = worker
        if not lst.is_loading_more:
            lst.is_loading_more = True
            self._notify(f"is_loading_more_{kind}")

    def _finish_loading_more(
        self,
        kind: _ContextKind,
        worker: _PageWorker[Any],
    ) -> None:
        lst = self._list(kind)
        if lst.loading_more_worker is not worker:
            return
        lst.loading_more_worker = None
        if lst.is_loading_more:
            lst.is_loading_more = False
            self._notify(f"is_loading_more_{kind}")

    def _notify_context_lists(self, *kinds: _ContextKind) -> None:
        """Publish the named context lists' four names, or all twelve with no kind.

        With no kind, the names go out in the order the page has always used.
        """
        self.query.refresh_execution_availability()
        for pattern in ("{kind}", "has_more_{kind}", "{kind}_state", "{kind}_error_text"):
            for kind in kinds or _CONTEXT_LIST_KINDS:
                self._notify(pattern.format(kind=kind))

    def _workgroup_allows_execution(self) -> bool:
        return (
            not self._context_selection_required
            and self._enabled_workgroup_available()
            and any(row.name == self._context.catalog for row in self.catalogs)
            and any(row.ref.database_name == self._context.database for row in self.databases)
        )

    def _query_reuse_unavailable_reason(self) -> str | None:
        detail = self._workgroup_detail
        if not self._enabled_workgroup_available() or detail is None:
            return "Result reuse requires current enabled workgroup metadata"
        if not valid_athena_workgroup_detail(detail):
            return "Result reuse is unavailable because workgroup metadata is invalid"
        if detail.managed_query_results_enabled:
            return "Managed query results do not support result reuse"
        return None

    def _enabled_workgroup_available(self) -> bool:
        detail = self._workgroup_detail
        return (
            self._workgroup_detail_state is PaneState.IDLE
            and detail is not None
            and detail.summary.name == self._context.workgroup
            and detail.summary.state == "ENABLED"
            and any(
                row.name == self._context.workgroup and row.state == "ENABLED"
                for row in self.workgroups
            )
            and not any(
                row.name == self._context.workgroup and row.state == "DISABLED"
                for row in self.workgroups
            )
        )

    def _notify_workgroup_detail(self) -> None:
        self.query.refresh_execution_availability()
        for property_name in (
            "workgroup_detail",
            "workgroup_detail_state",
            "workgroup_detail_error_text",
        ):
            self._notify(property_name)

    def _clear_context_store(self) -> None:
        for key in ("workgroup", "catalog", "database"):
            self._selection_store.discard(self._selection_scope, key)

    def _notify(self, property_name: str) -> None:
        if self._disposed:
            return
        if hasattr(self, "exports"):
            self.exports.invalidate()
        self._publish(property_name)


def _prepare_page_snapshot(
    value: object,
    *,
    connection_name: str,
    region: str,
) -> tuple[AthenaPageSnapshot | None, str | None]:
    if type(value) is not AthenaPageSnapshot:
        return None, "invalid"
    context = value.context
    if not valid_query_context(context):
        return None, "invalid"
    if context.connection_name != connection_name or context.region != region:
        return None, "source"
    if not AthenaPageVM.snapshot_is_valid(value):
        return None, "invalid"
    return value, None


def _rows_with_current(
    rows: tuple[AthenaWorkgroupSummary, ...], detail: AthenaWorkgroupDetail
) -> tuple[AthenaWorkgroupSummary, ...]:
    """Return ``rows`` with the row of ``detail`` brought up to date.

    The detail is read after the list, so a workgroup changed in between differs in the two.
    """
    current = detail.summary
    return tuple(current if row.name == current.name else row for row in rows)


def _snapshot_context_stage_is_valid(
    value: object,
    expected_context: QueryContext,
) -> bool:
    if (
        type(value) is not _SnapshotContextStage
        or not valid_query_context(value.context)
        or value.context != expected_context
        or type(value.workgroups) is not tuple
        or type(value.catalogs) is not tuple
        or type(value.databases) is not tuple
        or len(value.workgroups) > _MAX_CONTEXT_ITEMS
        or len(value.catalogs) > _MAX_CONTEXT_ITEMS
        or len(value.databases) > _MAX_CONTEXT_ITEMS
        or not optional_non_empty_exact_string(value.workgroups_token)
        or not optional_non_empty_exact_string(value.catalogs_token)
        or not optional_non_empty_exact_string(value.databases_token)
        or type(value.workgroups_limit_reached) is not bool
        or type(value.catalogs_limit_reached) is not bool
        or type(value.databases_limit_reached) is not bool
        or (value.workgroups_limit_reached and value.workgroups_token is not None)
        or (value.catalogs_limit_reached and value.catalogs_token is not None)
        or (value.databases_limit_reached and value.databases_token is not None)
        or type(value.workgroup_detail) is not AthenaWorkgroupDetail
        or not valid_athena_workgroup_detail(value.workgroup_detail)
        or not all(valid_athena_workgroup_summary(row) for row in value.workgroups)
        or not all(valid_athena_catalog_summary(row) for row in value.catalogs)
        or not all(valid_database_summary(row) for row in value.databases)
    ):
        return False
    workgroup_names = tuple(row.name for row in value.workgroups)
    catalog_names = tuple(row.name for row in value.catalogs)
    database_refs = tuple(row.ref for row in value.databases)
    selected_workgroups = tuple(
        row for row in value.workgroups if row.name == expected_context.workgroup
    )
    if (
        len(set(workgroup_names)) != len(workgroup_names)
        or len(set(catalog_names)) != len(catalog_names)
        or len(set(database_refs)) != len(database_refs)
        or len(selected_workgroups) != 1
        or value.workgroup_detail.summary != selected_workgroups[0]
        or catalog_names.count(expected_context.catalog) != 1
        or any(
            row.ref.connection_name != expected_context.connection_name
            or row.ref.region != expected_context.region
            or row.ref.catalog_name != expected_context.catalog
            for row in value.databases
        )
    ):
        return False
    # The catalog rows have passed the checks above. With no database selected nothing else is
    # required; a selected database must then appear exactly once.
    if not expected_context.database:
        return True
    return sum(row.ref.database_name == expected_context.database for row in value.databases) == 1


__all__ = ["AthenaPageEditorSnapshot", "AthenaPageSnapshot", "AthenaPageVM", "AthenaView"]
