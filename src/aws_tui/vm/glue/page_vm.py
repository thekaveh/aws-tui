from __future__ import annotations

import asyncio
from typing import Any, Literal, TypeAlias

from vmx import ConstructionStatus, Dispatcher, Message, MessageHub, PropertyChangedMessage

from aws_tui.domain.data_catalog import TableRef
from aws_tui.domain.s3_uri import parse_s3_uri
from aws_tui.infra.connection_resolver import Connection
from aws_tui.infra.duckdb import DuckDbPort
from aws_tui.vm._component import IsolatedComponentVM
from aws_tui.vm._observable import send_value_free
from aws_tui.vm.file_manager.pane_vm import PaneState
from aws_tui.vm.glue._lifecycle import GlueOperationOwner
from aws_tui.vm.glue.catalog_vm import GlueCatalogVM, GlueSelectionSuperseded
from aws_tui.vm.glue.crawlers_vm import GlueCrawlersVM
from aws_tui.vm.glue.iceberg_vm import IcebergInspectorProtocol
from aws_tui.vm.glue.jobs_vm import GlueJobsVM
from aws_tui.vm.service_source_vm import (
    SelectionScope,
    ServiceSelectionStore,
    ServiceSourceContext,
)

GlueView: TypeAlias = Literal["catalog", "jobs", "crawlers"]
_VIEWS = frozenset({"catalog", "jobs", "crawlers"})
_SUCCESS_STATES = frozenset({PaneState.IDLE, PaneState.EMPTY})
# Database-list pages read to find a remembered database; the same bound Athena uses.
_REMEMBERED_DATABASE_PAGE_LIMIT = 64
_CREDENTIAL_OR_NETWORK_STATES = frozenset({PaneState.AUTH_REQUIRED, PaneState.UNREACHABLE})
_RECOVERY_FAILURE_STATES = frozenset(
    {
        PaneState.AUTH_REQUIRED,
        PaneState.FORBIDDEN,
        PaneState.UNREACHABLE,
        PaneState.ERROR,
    }
)


class GluePageVM(IsolatedComponentVM):
    def __init__(
        self,
        *,
        client: Any,
        iceberg_inspector: IcebergInspectorProtocol | None = None,
        connection: Connection,
        hub: MessageHub[Message],
        dispatcher: Dispatcher,
        selection_store: ServiceSelectionStore | None = None,
        duckdb_port: DuckDbPort | None = None,
    ) -> None:
        super().__init__(name="glue.page", hub=hub, dispatcher=dispatcher)
        self._client = client
        self._connection = connection
        self._hub: MessageHub[Message] = hub
        self._dispatcher: Dispatcher = dispatcher
        self._source = ServiceSourceContext.from_connection(connection)
        self._selection_scope = SelectionScope("glue", connection.name, connection.region)
        self._selection_store = selection_store or ServiceSelectionStore()
        self._active_view: GlueView = "catalog"
        self._loaded_views: set[GlueView] = set()
        self._shutdown_started = False
        self._shutdown_complete = False
        self._shutdown_lock = asyncio.Lock()
        self._lifecycle_generation = 0
        self._catalog_selection_revision = 0
        self._operations = GlueOperationOwner()
        self._provider_tasks = self._operations.tasks
        self.catalog = GlueCatalogVM(
            client=client,
            iceberg_inspector=iceberg_inspector,
            hub=hub,
            dispatcher=dispatcher,
            aws_profile=connection.profile if connection.kind == "aws" else None,
            duckdb_port=duckdb_port,
            _operations=self._operations,
        )
        self.jobs = GlueJobsVM(
            client=client,
            hub=hub,
            dispatcher=dispatcher,
            _operations=self._operations,
        )
        self.crawlers = GlueCrawlersVM(
            client=client,
            hub=hub,
            dispatcher=dispatcher,
            _operations=self._operations,
        )
        # Owned in creation order: the base releases them newest first (crawlers, jobs, catalog).
        for child in (self.catalog, self.jobs, self.crawlers):
            self._own(child)

    @property
    def _disposed(self) -> bool:
        # Read-only view of the lifecycle; readers of the old flag keep working.
        return self.status is ConstructionStatus.DISPOSED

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
    def hub(self) -> MessageHub[Message]:
        return self._hub

    @property
    def dispatcher(self) -> Dispatcher:
        return self._dispatcher

    @property
    def active_view(self) -> GlueView:
        return self._active_view

    @property
    def actions_available(self) -> bool:
        return self._is_alive()

    def construct(self) -> None:
        if not self._is_alive():
            return
        super().construct()
        self.catalog.construct()
        self.jobs.construct()
        self.crawlers.construct()

    def _on_dispose(self) -> None:
        self._operations.close()
        self._lifecycle_generation += 1
        # _publish is inert once the VM is DISPOSED, so the final notice goes out directly.
        send_value_free(
            self._hub, PropertyChangedMessage.create(self, self.name, "actions_available")
        )

    async def shutdown(self) -> None:
        self._begin_shutdown()
        async with self._shutdown_lock:
            if self._shutdown_complete:
                return
            await self.catalog.shutdown()
            await self.jobs.shutdown()
            await self.crawlers.shutdown()
            await self._operations.cancel_and_drain()
            self._shutdown_complete = True

    async def setup(self, *, discover_remembered: bool = True) -> None:
        """Load the active view and restore its stored selection.

        ``discover_remembered`` lets setup page the database list to find a remembered database
        on a later page. Workspace navigation passes False, because it pages with its own budget.
        """
        if not self._is_alive():
            return
        self._selection_store.remember_navigation_scope(self._selection_scope)
        generation = self._lifecycle_generation
        stored_view = self._selection_store.get(self._selection_scope, "active_view")
        if stored_view in _VIEWS:
            self._active_view = stored_view  # type: ignore[assignment]
        elif stored_view is not None:
            self._selection_store.discard(self._selection_scope, "active_view")
        await self._setup_view(
            self._active_view, generation, discover_remembered=discover_remembered
        )

    async def select_view(self, view: GlueView) -> None:
        if view not in _VIEWS:
            raise ValueError(f"unknown Glue view: {view}")
        if not self._is_alive():
            return
        generation = self._lifecycle_generation
        changed = view != self._active_view
        self._active_view = view
        self._selection_store.set(self._selection_scope, "active_view", view)
        if changed:
            self._notify("active_view")
        await self._setup_view(view, generation)

    async def select_database(self, database_name: str) -> None:
        if not self._is_alive():
            return
        generation = self._lifecycle_generation
        await self._select_database(
            database_name,
            preferred_table=None,
            generation=generation,
        )

    async def select_table(self, table_name: str) -> None:
        if not self._is_alive():
            return
        generation = self._lifecycle_generation
        await self._select_table(table_name, generation)

    async def open_table(self, table_ref: TableRef) -> None:
        """Open an exact table and persist its destination selection."""
        if (
            not self._is_alive()
            or table_ref.connection_name != self._connection.name
            or table_ref.region != self._connection.region
        ):
            raise ValueError("table is unavailable in the active Glue source")
        generation = self._lifecycle_generation
        await self.select_view("catalog")
        if not self._is_current_generation(generation):
            raise ValueError("table is unavailable in the active Glue source")
        revision = self._catalog_selection_revision
        await self.catalog.open_table(table_ref)
        if revision != self._catalog_selection_revision:
            raise GlueSelectionSuperseded("table selection was superseded")
        if not self._is_current_generation(generation):
            raise ValueError("table is unavailable in the active Glue source")
        self._selection_store.set(
            self._selection_scope,
            "database_name",
            table_ref.database_name,
        )
        self._selection_store.set(
            self._selection_scope,
            "table_name",
            table_ref.table_name,
        )

    async def _select_table(self, table_name: str, generation: int) -> None:
        if not self._is_current_generation(generation) or not any(
            row.ref.table_name == table_name for row in self.catalog.tables
        ):
            return
        self._catalog_selection_revision += 1
        self._selection_store.set(self._selection_scope, "table_name", table_name)
        await self.catalog.select_table(table_name)

    async def select_job(self, job_name: str) -> None:
        if not self._is_alive():
            return
        generation = self._lifecycle_generation
        await self._select_job(job_name, generation)

    async def _select_job(self, job_name: str, generation: int) -> None:
        if not self._is_current_generation(generation) or not any(
            job.name == job_name for job in self.jobs.jobs
        ):
            return
        self._selection_store.set(self._selection_scope, "job_name", job_name)
        await self.jobs.select_job(job_name)

    async def set_job_run_states(self, states: frozenset[str]) -> None:
        if not self._is_alive():
            return
        # Refresh workers must see this choice before provider reads suspend.
        self._selection_store.set(
            self._selection_scope,
            "job_run_states",
            ",".join(sorted(states)),
        )
        await self.jobs.set_run_state_filter(states)

    def select_job_run(self, run_id: str) -> None:
        if not self._is_alive():
            return
        self.jobs.select_run(run_id)

    async def select_crawler(self, name: str) -> None:
        if not self._is_alive():
            return
        generation = self._lifecycle_generation
        await self._select_crawler(name, generation)

    async def _select_crawler(self, name: str, generation: int) -> None:
        if not self._is_current_generation(generation) or not any(
            crawler.name == name for crawler in self.crawlers.crawlers
        ):
            return
        self._selection_store.set(self._selection_scope, "crawler_name", name)
        await self.crawlers.select_crawler(name)

    async def set_crawler_state(self, state: str | None) -> None:
        if not self._is_alive():
            return
        generation = self._lifecycle_generation
        if state is None:
            self._selection_store.discard(self._selection_scope, "crawler_state")
        else:
            self._selection_store.set(self._selection_scope, "crawler_state", state)
        await self.crawlers.set_state_filter(state)
        if not self._is_current_generation(generation):
            return
        if self.crawlers.state not in _SUCCESS_STATES:
            return
        stored_name = self._selection_store.get(self._selection_scope, "crawler_name")
        crawler_names = tuple(crawler.name for crawler in self.crawlers.crawlers)
        selected = stored_name if stored_name in crawler_names else next(iter(crawler_names), None)
        if selected is None:
            self._selection_store.discard(self._selection_scope, "crawler_name")
            return
        await self._select_crawler(selected, generation)

    async def refresh_active(self) -> None:
        if not self._is_alive():
            return
        generation = self._lifecycle_generation
        if self._active_view == "catalog":
            self._loaded_views.discard("catalog")
        elif self._active_view == "jobs":
            self._loaded_views.discard("jobs")
        else:
            self._loaded_views.discard("crawlers")
        await self._setup_view(self._active_view, generation)

    async def refresh_for_credential_recovery(self) -> PaneState:
        """Await the active read-only surface and return its terminal state."""
        await self.refresh_active()
        return self.credential_recovery_state()

    def credential_recovery_state(self) -> PaneState:
        """Return the terminal state of the currently restored read-only surface."""
        states: tuple[PaneState, ...]
        if self._active_view == "catalog":
            # Partitions and column statistics need their own IAM actions and
            # show their own pane errors. Only a credential or network failure
            # there means the credentials still fail.
            states = (
                self.catalog.databases_state,
                self.catalog.tables_state,
                self.catalog.detail_state,
                *(
                    state
                    for state in (self.catalog.partitions_state, self.catalog.statistics_state)
                    if state in _CREDENTIAL_OR_NETWORK_STATES
                ),
            )
            fallback = self.catalog.state
        elif self._active_view == "jobs":
            states = (self.jobs.jobs_state, self.jobs.runs_state)
            fallback = self.jobs.state
        else:
            states = (self.crawlers.state, self.crawlers.detail_state)
            fallback = self.crawlers.state
        return next(
            (state for state in states if state in _RECOVERY_FAILURE_STATES),
            fallback,
        )

    def open_s3_location(
        self,
        *,
        preferred_pane: Literal["left", "right"] = "left",
    ) -> bool:
        # Jobs and Crawlers hide the catalog table, so its location is not the user's choice.
        if not self._is_alive() or self._active_view != "catalog":
            return False
        return self.catalog.open_s3_location(preferred_pane=preferred_pane)

    @property
    def can_open_s3_location(self) -> bool:
        detail = self.catalog.table_detail
        location = detail.storage.location if detail is not None else None
        return (
            self._is_alive()
            and self._active_view == "catalog"
            and location is not None
            and parse_s3_uri(location) is not None
        )

    def query_in_athena(self, *, table_name: str | None = None) -> bool:
        if not self.can_query_in_athena:
            return False
        return self.catalog.query_in_athena(table_name=table_name)

    @property
    def can_query_in_athena(self) -> bool:
        return (
            self._is_alive()
            and self._active_view == "catalog"
            and self.catalog.can_copy_table_reference
        )

    @property
    def can_copy_table_reference(self) -> bool:
        return (
            self._is_alive()
            and self._active_view == "catalog"
            and self.catalog.can_copy_table_reference
        )

    def copy_table_reference(self) -> bool:
        if not self.can_copy_table_reference:
            return False
        return self.catalog.copy_table_reference()

    def time_travel_in_athena(self) -> bool:
        if not self.can_time_travel_in_athena:
            return False
        return self.catalog.iceberg.time_travel_in_athena()

    @property
    def can_time_travel_in_athena(self) -> bool:
        return (
            self._is_alive()
            and self._active_view == "catalog"
            and self.catalog.iceberg.can_time_travel_in_athena
        )

    async def _setup_view(
        self, view: GlueView, generation: int, *, discover_remembered: bool = True
    ) -> None:
        if not self._is_current_generation(generation) or view in self._loaded_views:
            return
        if view == "catalog":
            await self._setup_catalog(generation, discover_remembered=discover_remembered)
        elif view == "jobs":
            await self._setup_jobs(generation)
        else:
            await self._setup_crawlers(generation)
        if not self._is_current_generation(generation):
            return
        self._loaded_views.add(view)

    async def _setup_catalog(self, generation: int, *, discover_remembered: bool = True) -> None:
        await self.catalog.setup()
        if not self._is_current_generation(generation):
            return
        if self.catalog.databases_state not in _SUCCESS_STATES:
            return
        stored_database = self._selection_store.get(self._selection_scope, "database_name")
        if discover_remembered and stored_database is not None:
            found = await self._discover_remembered_database(stored_database, generation)
            if found is None:
                # A failed or superseded page cannot confirm the choice, so it keeps the stored one.
                return
        database_names = tuple(row.ref.database_name for row in self.catalog.databases)
        database_name = (
            stored_database
            if stored_database in database_names
            else next(iter(database_names), None)
        )
        if database_name is None:
            self._selection_store.discard(self._selection_scope, "database_name")
            self._selection_store.discard(self._selection_scope, "table_name")
            return
        stored_table = self._selection_store.get(self._selection_scope, "table_name")
        await self._select_database(
            database_name,
            preferred_table=stored_table,
            generation=generation,
        )

    def _database_is_listed(self, database_name: str) -> bool:
        return any(row.ref.database_name == database_name for row in self.catalog.databases)

    async def _discover_remembered_database(
        self, database_name: str, generation: int
    ) -> bool | None:
        """Page the database list until ``database_name`` is listed.

        True: it is listed. False: the list ended or reached its page bound without it. None: a
        page failed or was superseded, so the caller keeps the stored choice.
        """
        pages = 0
        while not self._database_is_listed(database_name):
            if not self.catalog.has_more_databases or pages == _REMEMBERED_DATABASE_PAGE_LIMIT:
                return False
            await self.catalog.load_more_databases()
            pages += 1
            if (
                not self._is_alive()
                or not self._is_current_generation(generation)
                or self.catalog.databases_state not in _SUCCESS_STATES
            ):
                return None
        return True

    async def _select_database(
        self,
        database_name: str,
        *,
        preferred_table: str | None,
        generation: int,
    ) -> None:
        if not self._is_current_generation(generation) or not any(
            row.ref.database_name == database_name for row in self.catalog.databases
        ):
            return
        self._catalog_selection_revision += 1
        revision = self._catalog_selection_revision
        self._selection_store.set(self._selection_scope, "database_name", database_name)
        if preferred_table is None:
            self._selection_store.discard(self._selection_scope, "table_name")
        await self.catalog.select_database(database_name)
        if (
            not self._is_current_generation(generation)
            or revision != self._catalog_selection_revision
        ):
            return
        if self.catalog.selected_database_name != database_name:
            return
        if self.catalog.tables_state not in _SUCCESS_STATES:
            return
        table_names = tuple(row.ref.table_name for row in self.catalog.tables)
        table_name = (
            preferred_table if preferred_table in table_names else next(iter(table_names), None)
        )
        if table_name is None:
            self._selection_store.discard(self._selection_scope, "table_name")
            return
        await self._select_table(table_name, generation)

    async def _setup_jobs(self, generation: int) -> None:
        stored_states = self._selection_store.get(self._selection_scope, "job_run_states")
        if stored_states is not None:
            states = frozenset(state for state in stored_states.split(",") if state)
            await self.jobs.set_run_state_filter(states)
            if not self._is_current_generation(generation):
                return
        await self.jobs.setup()
        if not self._is_current_generation(generation):
            return
        if self.jobs.jobs_state not in _SUCCESS_STATES:
            return
        stored_job = self._selection_store.get(self._selection_scope, "job_name")
        job_names = tuple(job.name for job in self.jobs.jobs)
        job_name = stored_job if stored_job in job_names else next(iter(job_names), None)
        if job_name is None:
            self._selection_store.discard(self._selection_scope, "job_name")
            return
        await self._select_job(job_name, generation)

    async def _setup_crawlers(self, generation: int) -> None:
        stored_state = self._selection_store.get(self._selection_scope, "crawler_state")
        if stored_state is None:
            await self.crawlers.setup()
        elif stored_state != self.crawlers.state_filter:
            await self.crawlers.set_state_filter(stored_state)
        else:
            await self.crawlers.setup()
        if not self._is_current_generation(generation):
            return
        if self.crawlers.state not in _SUCCESS_STATES:
            return
        stored_name = self._selection_store.get(self._selection_scope, "crawler_name")
        crawler_names = tuple(crawler.name for crawler in self.crawlers.crawlers)
        crawler_name = (
            stored_name if stored_name in crawler_names else next(iter(crawler_names), None)
        )
        if crawler_name is None:
            self._selection_store.discard(self._selection_scope, "crawler_name")
            return
        await self._select_crawler(crawler_name, generation)

    def _is_current_generation(self, generation: int) -> bool:
        return generation == self._lifecycle_generation and self._is_alive()

    def _is_alive(self) -> bool:
        return (
            self.status is not ConstructionStatus.DISPOSED
            and not self._shutdown_started
            and self._operations.accepting
        )

    def _begin_shutdown(self) -> None:
        if self._shutdown_started:
            return
        self._shutdown_started = True
        self._lifecycle_generation += 1
        self._operations.close()
        self.catalog._begin_shutdown()
        self.jobs._begin_shutdown()
        self.crawlers._begin_shutdown()

    def _notify(self, property_name: str) -> None:
        if not self._is_alive():
            return
        self._publish(property_name)


__all__ = ["GluePageVM", "GlueView"]
