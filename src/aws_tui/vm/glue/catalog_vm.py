from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal, cast

from vmx import (
    ConstructionStatus,
    Dispatcher,
    Message,
    MessageHub,
)

from aws_tui.domain.data_catalog import (
    ColumnStatistics,
    ColumnStatisticsResult,
    DatabaseSummary,
    PartitionSummary,
    TableDetail,
    TableFormat,
    TableRef,
    TableSummary,
)
from aws_tui.domain.filesystem import ProviderError
from aws_tui.domain.s3_uri import parse_s3_uri
from aws_tui.infra.duckdb import DuckDbPort
from aws_tui.vm._component import IsolatedComponentVM
from aws_tui.vm.file_manager.pane_vm import PaneState
from aws_tui.vm.glue._guarded import guarded
from aws_tui.vm.glue._lifecycle import GlueOperationOwner, GlueOperationSuperseded
from aws_tui.vm.glue._pager import bounded_glue_pager
from aws_tui.vm.glue.iceberg_vm import (
    GlueIcebergVM,
    IcebergInspectorProtocol,
    UnavailableIcebergInspector,
)
from aws_tui.vm.messages import (
    CopyTableReferenceRequest,
    OpenAthenaTableRequest,
    OpenS3LocationRequest,
)
from aws_tui.vm.paging import BoundedTokenPagedComposition


class GlueSelectionSuperseded(ValueError):
    """An exact table open lost ownership to a later catalog selection."""


_DISCOVERY_PAGE_LIMIT = 64
_DISCOVERY_EMPTY_PAGE_LIMIT = 3
_DISCOVERY_INCOMPLETE = "Glue catalog discovery did not complete"
_DATABASE_CYCLE_MESSAGE = "Glue repeated a database continuation token"
_TABLE_CYCLE_MESSAGE = "Glue repeated a table continuation token"
_MAX_DATABASE_ITEMS = 1_000
_MAX_TABLE_ITEMS = 1_000
_MAX_PARTITION_ITEMS = 1_000


@dataclass(frozen=True, slots=True)
class _CatalogOperationToken:
    selection_request: int
    table: int
    detail: int
    partition: int
    database_refresh: int | None = None


@dataclass(frozen=True, slots=True)
class _CommittedSelectionIdentity:
    database_name: str | None
    table_name: str | None
    table: int
    detail: int
    partition: int


@dataclass(frozen=True, slots=True)
class _PendingEmptyDatabaseClear:
    database_refresh: int
    selection_request: int
    committed_identity: _CommittedSelectionIdentity


class GlueCatalogVM(IsolatedComponentVM):
    def __init__(
        self,
        *,
        client: Any,
        iceberg_inspector: IcebergInspectorProtocol | None = None,
        hub: MessageHub[Message],
        dispatcher: Dispatcher,
        aws_profile: str | None = None,
        duckdb_port: DuckDbPort | None = None,
        _operations: GlueOperationOwner | None = None,
    ) -> None:
        super().__init__(name="glue.catalog", hub=hub, dispatcher=dispatcher)
        self._client = client
        self._hub: MessageHub[Message] = hub
        self._shutdown_started = False
        self._shutdown_complete = False
        self._shutdown_lock = asyncio.Lock()
        self._operations = _operations or GlueOperationOwner()
        self._owns_operations = _operations is None
        self.iceberg = GlueIcebergVM(
            inspector=iceberg_inspector or UnavailableIcebergInspector(),
            hub=hub,
            dispatcher=dispatcher,
            aws_profile=aws_profile,
            duckdb_port=duckdb_port,
        )
        self._own(self.iceberg)

        self._database_generation = 0
        self._selection_request_epoch = 0
        self._table_generation = 0
        self._detail_generation = 0
        self._partition_generation = 0
        self._database_pager = self._make_database_pager()
        self._table_pager = self._make_table_pager(None)
        self._partition_pager = self._make_partition_pager(None)
        self._own(self._dispose_pagers)

        self._selected_database_name: str | None = None
        self._selected_table_name: str | None = None
        self._table_detail: TableDetail | None = None
        self._column_statistics: tuple[ColumnStatistics, ...] = ()
        self._statistics_incomplete_text: str | None = None

        self._databases_state = PaneState.LOADING
        self._tables_state = PaneState.EMPTY
        self._detail_state = PaneState.EMPTY
        self._partitions_state = PaneState.EMPTY
        self._statistics_state = PaneState.EMPTY
        self._databases_error_text: str | None = None
        self._tables_error_text: str | None = None
        self._detail_error_text: str | None = None
        self._partitions_error_text: str | None = None
        self._statistics_error_text: str | None = None

    @property
    def databases(self) -> tuple[DatabaseSummary, ...]:
        return tuple(self._database_pager.items)

    @property
    def tables(self) -> tuple[TableSummary, ...]:
        return tuple(self._table_pager.items)

    @property
    def partitions(self) -> tuple[PartitionSummary, ...]:
        return tuple(self._partition_pager.items)

    @property
    def table_detail(self) -> TableDetail | None:
        return self._table_detail

    @property
    def column_statistics(self) -> tuple[ColumnStatistics, ...]:
        return self._column_statistics

    @property
    def selected_database_name(self) -> str | None:
        return self._selected_database_name

    @property
    def selected_table_name(self) -> str | None:
        return self._selected_table_name

    @property
    def has_more_databases(self) -> bool:
        return self._database_pager.has_more

    @property
    def has_more_tables(self) -> bool:
        return self._table_pager.has_more

    @property
    def has_more_partitions(self) -> bool:
        return self._partition_pager.has_more

    @property
    def database_limit_reached(self) -> bool:
        return self._database_pager.limit_reached

    @property
    def table_limit_reached(self) -> bool:
        return self._table_pager.limit_reached

    @property
    def partition_limit_reached(self) -> bool:
        return self._partition_pager.limit_reached

    @property
    def state(self) -> PaneState:
        return self._databases_state

    @property
    def error_text(self) -> str | None:
        return self._databases_error_text

    @property
    def databases_state(self) -> PaneState:
        return self._databases_state

    @property
    def tables_state(self) -> PaneState:
        return self._tables_state

    @property
    def detail_state(self) -> PaneState:
        return self._detail_state

    @property
    def partitions_state(self) -> PaneState:
        return self._partitions_state

    @property
    def statistics_incomplete_text(self) -> str | None:
        """Why some columns could not be loaded, when the statistics set is partial."""
        return self._statistics_incomplete_text

    @property
    def statistics_state(self) -> PaneState:
        return self._statistics_state

    @property
    def databases_error_text(self) -> str | None:
        return self._databases_error_text

    @property
    def tables_error_text(self) -> str | None:
        return self._tables_error_text

    @property
    def detail_error_text(self) -> str | None:
        return self._detail_error_text

    @property
    def partitions_error_text(self) -> str | None:
        return self._partitions_error_text

    @property
    def statistics_error_text(self) -> str | None:
        return self._statistics_error_text

    def construct(self) -> None:
        if not self._is_alive():
            return
        super().construct()
        self.iceberg.construct()

    def _on_dispose(self) -> None:
        if self._owns_operations:
            self._operations.close()
        self._invalidate_operations()

    def _dispose_pagers(self) -> None:
        # Read at disposal time: the VM replaces its pagers while it lives.
        for pager in (self._partition_pager, self._table_pager, self._database_pager):
            pager.dispose()

    async def shutdown(self) -> None:
        self._begin_shutdown()
        async with self._shutdown_lock:
            if self._shutdown_complete:
                return
            await self.iceberg.shutdown()
            if self._owns_operations:
                await self._operations.cancel_and_drain()
            self._shutdown_complete = True

    async def setup(self) -> None:
        if not self._is_alive():
            return
        await self.refresh_databases()

    async def refresh_databases(self) -> None:
        if not self._is_alive():
            return
        self._database_generation += 1
        old_pager = self._database_pager
        self._database_pager = self._make_database_pager()
        old_pager.dispose()
        self._notify("has_more_databases")
        generation = self._database_generation
        self._databases_error_text = None
        self._set_state("_databases_state", PaneState.LOADING, "state")
        ok, _ = await guarded(
            self._database_pager.refresh_command.execute_async,
            hub=self._hub,
            operation="list_databases",
            is_current=lambda: generation == self._database_generation,
            on_failure=self._fail_databases,
        )
        if not ok:
            return
        self._notify("databases")
        self._notify("has_more_databases")
        if not self.databases:
            await self._clear_database_selection(generation)
            if not self._is_alive() or generation != self._database_generation:
                return
        self._set_state(
            "_databases_state",
            PaneState.IDLE if self.databases else PaneState.EMPTY,
            "state",
        )

    async def load_more_databases(self) -> None:
        if not self._is_alive() or not self.has_more_databases:
            return
        generation = self._database_generation
        ok, _ = await guarded(
            self._database_pager.load_more_command.execute_async,
            hub=self._hub,
            operation="list_databases",
            is_current=lambda: generation == self._database_generation,
            on_failure=self._fail_databases,
        )
        if not ok:
            return
        # A failed page left the pane in ERROR, which hides its rows; a good page returns it to rows.
        self._databases_error_text = None
        self._set_state(
            "_databases_state", PaneState.IDLE if self.databases else PaneState.EMPTY, "state"
        )
        self._notify("databases")
        self._notify("has_more_databases")

    async def select_database(self, database_name: str) -> None:
        if not self._is_alive() or not any(
            row.ref.database_name == database_name for row in self.databases
        ):
            return
        transition = self._begin_selection_transition()
        await self.iceberg.cancel_metadata_loads_and_drain_silently()
        if not self._is_catalog_operation_current(transition):
            return
        self._table_generation += 1
        self._detail_generation += 1
        self._selected_database_name = database_name
        self._selected_table_name = None
        self._table_detail = None
        self._column_statistics = ()
        self._statistics_incomplete_text = None
        self._replace_table_pager(database_name)
        self._replace_partition_pager(None)
        self._tables_error_text = None
        self._detail_error_text = None
        self._partitions_error_text = None
        self._statistics_error_text = None
        state_notifications = self._replace_states(
            ("_tables_state", PaneState.LOADING, "tables_state"),
            ("_detail_state", PaneState.EMPTY, "detail_state"),
            ("_partitions_state", PaneState.EMPTY, "partitions_state"),
            ("_statistics_state", PaneState.EMPTY, "statistics_state"),
        )
        operation = self._catalog_operation_token()
        self.iceberg.clear_table()
        if not self._is_catalog_operation_current(operation):
            return
        self._notify_each(state_notifications)
        self._notify("selected_database_name")
        self._notify("selected_table_name")
        self._notify("tables")
        self._notify("table_detail")
        self._notify("partitions")
        self._notify("column_statistics")
        ok, _ = await guarded(
            self._table_pager.refresh_command.execute_async,
            hub=self._hub,
            operation="list_tables",
            is_current=lambda: self._is_catalog_operation_current(operation),
            on_failure=self._fail_tables,
        )
        if not ok:
            return
        self._notify("tables")
        self._notify("has_more_tables")
        self._set_state(
            "_tables_state",
            PaneState.IDLE if self.tables else PaneState.EMPTY,
            "tables_state",
        )

    async def load_more_tables(self) -> None:
        if not self._is_alive() or not self.has_more_tables:
            return
        generation = self._table_generation
        ok, _ = await guarded(
            self._table_pager.load_more_command.execute_async,
            hub=self._hub,
            operation="list_tables",
            is_current=lambda: self._is_table_identity_current(generation),
            on_failure=self._fail_tables,
        )
        if not ok:
            return
        # A failed page left the pane in ERROR, which hides its rows; a good page returns it to rows.
        self._tables_error_text = None
        self._set_state(
            "_tables_state", PaneState.IDLE if self.tables else PaneState.EMPTY, "tables_state"
        )
        self._notify("tables")
        self._notify("has_more_tables")

    async def select_table(self, table_name: str) -> None:
        if not self._is_alive():
            return
        summary = next(
            (row for row in self.tables if row.ref.table_name == table_name),
            None,
        )
        if summary is None:
            return
        transition = self._begin_selection_transition()
        await self.iceberg.cancel_metadata_loads_and_drain_silently()
        if not self._is_catalog_operation_current(transition):
            return
        self._detail_generation += 1
        self._selected_table_name = table_name
        self._table_detail = None
        self._column_statistics = ()
        self._statistics_incomplete_text = None
        self._replace_partition_pager(summary.ref)
        self._detail_error_text = None
        self._partitions_error_text = None
        self._statistics_error_text = None
        state_notifications = self._replace_states(
            ("_detail_state", PaneState.LOADING, "detail_state"),
            ("_partitions_state", PaneState.LOADING, "partitions_state"),
            ("_statistics_state", PaneState.LOADING, "statistics_state"),
        )
        operation = self._catalog_operation_token()
        self.iceberg.clear_table()
        if not self._is_catalog_operation_current(operation):
            return
        self._notify_each(state_notifications)
        self._notify("selected_table_name")
        self._notify("table_detail")
        self._notify("partitions")
        self._notify("column_statistics")

        detail = await self._load_detail(summary.ref, operation)
        if not self._is_catalog_operation_current(operation):
            return
        if detail is not None:
            self._table_detail = detail
            self._notify("table_detail")
            self._set_state("_detail_state", PaneState.IDLE, "detail_state")
            if detail.table_format is TableFormat.ICEBERG:
                await self.iceberg.bind_table(
                    detail.summary.ref,
                    table_format=detail.table_format,
                    location=detail.storage.location,
                )
                if not self._is_catalog_operation_current(operation):
                    return

        await self._load_partitions(operation)
        if not self._is_catalog_operation_current(operation):
            return
        if detail is None:
            self._set_state("_statistics_state", PaneState.EMPTY, "statistics_state")
            return
        await self._load_statistics(detail, operation)

    async def open_table(self, ref: TableRef) -> None:
        """Select one exact table without substituting source identity."""
        if not self._is_alive():
            raise ValueError("table cannot be opened")

        request_epoch = self._selection_request_epoch

        def ensure_current() -> None:
            if not self._is_alive() or request_epoch != self._selection_request_epoch:
                raise GlueSelectionSuperseded("table selection was superseded")

        def database_available() -> bool:
            return any(
                row
                for row in self.databases
                if row.ref.catalog_name == ref.catalog_name
                and row.ref.database_name == ref.database_name
                and row.ref.connection_name == ref.connection_name
                and row.ref.region == ref.region
            )

        database_discovery = await self._load_until_discovered(
            database_available,
            has_more=lambda: self.has_more_databases,
            current_token=lambda: self._database_pager.current_token,
            item_count=lambda: len(self.databases),
            load_more=self.load_more_databases,
        )
        ensure_current()
        if database_discovery is None:
            raise _incomplete_discovery(self._databases_error_text, _DATABASE_CYCLE_MESSAGE)
        if not database_discovery:
            if self._databases_error_text is not None:
                # A provider failure is reported as itself, not as a missing table.
                raise ProviderError(self._databases_error_text)
            raise ValueError("table is unavailable in the active Glue source")
        if self._selected_database_name != ref.database_name:
            request_epoch += 1
            await self.select_database(ref.database_name)
            ensure_current()

        def table_available() -> bool:
            return any(row.ref == ref for row in self.tables)

        table_discovery = await self._load_until_discovered(
            table_available,
            has_more=lambda: self.has_more_tables,
            current_token=lambda: self._table_pager.current_token,
            item_count=lambda: len(self.tables),
            load_more=self.load_more_tables,
        )
        ensure_current()
        if table_discovery is None:
            raise _incomplete_discovery(self._tables_error_text, _TABLE_CYCLE_MESSAGE)
        if not table_discovery:
            if self._tables_error_text is not None:
                # A provider failure is reported as itself, not as a missing table.
                raise ProviderError(self._tables_error_text)
            raise ValueError("table is unavailable in the active Glue source")
        request_epoch += 1
        await self.select_table(ref.table_name)
        ensure_current()
        selected_ref = next(
            (row.ref for row in self.tables if row.ref.table_name == self._selected_table_name),
            None,
        )
        if self._selected_database_name != ref.database_name or selected_ref != ref:
            raise ValueError("table is unavailable in the active Glue source")

    async def _load_until_discovered(
        self,
        available: Callable[[], bool],
        *,
        has_more: Callable[[], bool],
        current_token: Callable[[], str | None],
        item_count: Callable[[], int],
        load_more: Callable[[], Awaitable[None]],
    ) -> bool | None:
        seen_tokens: set[str] = set()
        empty_pages = 0
        request_count = 0
        while self._is_alive() and not available() and has_more():
            token = current_token()
            if token is None or token in seen_tokens or request_count >= _DISCOVERY_PAGE_LIMIT:
                return None
            seen_tokens.add(token)
            count_before = item_count()
            await load_more()
            request_count += 1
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
        return self._is_alive() and available()

    def query_in_athena(
        self, snapshot_id: int | None = None, *, table_name: str | None = None
    ) -> bool:
        """Publish a current catalog row, including a pending visible selection."""
        selected = table_name if table_name is not None else self._selected_table_name
        if not self._is_alive() or selected is None:
            return False
        summary = next(
            (row for row in self.tables if row.ref.table_name == selected),
            None,
        )
        if summary is None:
            return False
        self._hub.send(
            OpenAthenaTableRequest(
                table_ref=summary.ref,
                snapshot_id=snapshot_id,
            )
        )
        return True

    @property
    def can_copy_table_reference(self) -> bool:
        return (
            self._is_alive()
            and self._selected_table_name is not None
            and any(row.ref.table_name == self._selected_table_name for row in self.tables)
        )

    def copy_table_reference(self) -> bool:
        """Publish the currently selected table for the app clipboard."""
        if not self.can_copy_table_reference:
            return False
        summary = next(
            (row for row in self.tables if row.ref.table_name == self._selected_table_name),
            None,
        )
        if summary is None:
            return False
        self._hub.send(CopyTableReferenceRequest(summary.ref))
        return True

    async def load_more_partitions(self) -> None:
        if not self._is_alive() or not self.has_more_partitions:
            return
        generation = self._partition_generation
        ok, _ = await guarded(
            self._partition_pager.load_more_command.execute_async,
            hub=self._hub,
            operation="list_partitions",
            is_current=lambda: self._is_partition_identity_current(generation),
            on_failure=self._fail_partitions,
        )
        if not ok:
            return
        # As for tables and databases: a good page returns an earlier ERROR to rows.
        self._partitions_error_text = None
        self._set_state(
            "_partitions_state",
            PaneState.IDLE if self.partitions else PaneState.EMPTY,
            "partitions_state",
        )
        self._notify("partitions")
        self._notify("has_more_partitions")

    def open_s3_location(
        self,
        *,
        preferred_pane: Literal["left", "right"] = "left",
    ) -> bool:
        """Publish a same-identity S3 request for the selected table."""
        detail = self._table_detail
        if not self._is_alive() or detail is None:
            return False
        location = detail.storage.location
        if location is None or parse_s3_uri(location) is None:
            return False
        ref = detail.summary.ref
        self._hub.send(
            OpenS3LocationRequest(
                connection_name=ref.connection_name,
                region=ref.region,
                uri=location,
                preferred_pane=preferred_pane,
            )
        )
        return True

    async def _load_detail(
        self,
        ref: TableRef,
        operation: _CatalogOperationToken,
    ) -> TableDetail | None:
        async def get_detail() -> TableDetail:
            if not self._is_catalog_operation_current(operation):
                raise GlueOperationSuperseded
            return cast(TableDetail, await self._client.get_table(ref))

        ok, detail = await guarded(
            lambda: self._operations.run(get_detail),
            hub=self._hub,
            operation="get_table",
            is_current=lambda: self._is_catalog_operation_current(operation),
            on_failure=self._fail_detail,
        )
        return detail if ok else None

    async def _load_partitions(self, operation: _CatalogOperationToken) -> None:
        ok, _ = await guarded(
            self._partition_pager.refresh_command.execute_async,
            hub=self._hub,
            operation="list_partitions",
            is_current=lambda: self._is_catalog_operation_current(operation),
            on_failure=self._fail_partitions,
        )
        if not ok:
            return
        self._notify("partitions")
        self._notify("has_more_partitions")
        self._set_state(
            "_partitions_state",
            PaneState.IDLE if self.partitions else PaneState.EMPTY,
            "partitions_state",
        )

    async def _load_statistics(
        self,
        detail: TableDetail,
        operation: _CatalogOperationToken,
    ) -> None:
        async def get_statistics() -> ColumnStatisticsResult:
            if not self._is_catalog_operation_current(operation):
                raise GlueOperationSuperseded
            return cast(
                ColumnStatisticsResult,
                await self._client.get_column_statistics(
                    detail.summary.ref,
                    tuple(column.name for column in detail.columns),
                ),
            )

        ok, result = await guarded(
            lambda: self._operations.run(get_statistics),
            hub=self._hub,
            operation="get_column_statistics",
            is_current=lambda: self._is_catalog_operation_current(operation),
            on_failure=self._fail_statistics,
        )
        if not ok or result is None:
            return
        self._column_statistics = result.rows
        self._statistics_incomplete_text = result.incomplete_reason
        self._notify("column_statistics")
        self._set_state(
            "_statistics_state",
            PaneState.IDLE if self._column_statistics else PaneState.EMPTY,
            "statistics_state",
        )

    def _make_database_pager(
        self,
    ) -> BoundedTokenPagedComposition[DatabaseSummary, str]:
        generation = self._database_generation

        async def list_page(token: str | None) -> tuple[list[DatabaseSummary], str | None]:
            return cast(
                tuple[list[DatabaseSummary], str | None],
                await self._client.list_databases_page(start_token=token),
            )

        return bounded_glue_pager(
            self._operations,
            list_page,
            is_current=lambda: self._is_database_identity_current(generation),
            cycle_message=_DATABASE_CYCLE_MESSAGE,
            max_items=_MAX_DATABASE_ITEMS,
        )

    def _make_table_pager(
        self,
        database_name: str | None,
    ) -> BoundedTokenPagedComposition[TableSummary, str]:
        generation = self._table_generation

        async def list_page(token: str | None) -> tuple[list[TableSummary], str | None]:
            assert database_name is not None  # an unbound pager never reaches the provider
            return cast(
                tuple[list[TableSummary], str | None],
                await self._client.list_tables_page(database_name, start_token=token),
            )

        return bounded_glue_pager(
            self._operations,
            list_page,
            is_current=lambda: self._is_table_identity_current(generation),
            cycle_message=_TABLE_CYCLE_MESSAGE,
            max_items=_MAX_TABLE_ITEMS,
            unbound=database_name is None,
        )

    def _make_partition_pager(
        self,
        ref: TableRef | None,
    ) -> BoundedTokenPagedComposition[PartitionSummary, str]:
        generation = self._partition_generation

        async def list_page(token: str | None) -> tuple[list[PartitionSummary], str | None]:
            assert ref is not None  # an unbound pager never reaches the provider
            return cast(
                tuple[list[PartitionSummary], str | None],
                await self._client.list_partitions_page(ref, start_token=token),
            )

        return bounded_glue_pager(
            self._operations,
            list_page,
            is_current=lambda: self._is_partition_identity_current(generation),
            cycle_message="Glue repeated a partition continuation token",
            max_items=_MAX_PARTITION_ITEMS,
            unbound=ref is None,
        )

    def _replace_table_pager(self, database_name: str | None) -> None:
        old_pager = self._table_pager
        self._table_pager = self._make_table_pager(database_name)
        old_pager.dispose()

    def _replace_partition_pager(self, ref: TableRef | None) -> None:
        self._partition_generation += 1
        old_pager = self._partition_pager
        self._partition_pager = self._make_partition_pager(ref)
        old_pager.dispose()

    async def _clear_database_selection(self, database_generation: int) -> None:
        pending_clear = _PendingEmptyDatabaseClear(
            database_refresh=database_generation,
            selection_request=self._selection_request_epoch,
            committed_identity=self._committed_selection_identity(),
        )
        await self.iceberg.cancel_metadata_loads_and_drain_silently()
        if not self._is_pending_empty_clear_current(pending_clear):
            return
        self._selection_request_epoch += 1
        self._table_generation += 1
        self._detail_generation += 1
        self._selected_database_name = None
        self._selected_table_name = None
        self._table_detail = None
        self._column_statistics = ()
        self._statistics_incomplete_text = None
        self._replace_table_pager(None)
        self._replace_partition_pager(None)
        self._tables_error_text = None
        self._detail_error_text = None
        self._partitions_error_text = None
        self._statistics_error_text = None
        state_notifications = self._replace_states(
            ("_tables_state", PaneState.EMPTY, "tables_state"),
            ("_detail_state", PaneState.EMPTY, "detail_state"),
            ("_partitions_state", PaneState.EMPTY, "partitions_state"),
            ("_statistics_state", PaneState.EMPTY, "statistics_state"),
        )
        operation = self._catalog_operation_token(
            database_refresh=database_generation,
        )
        self.iceberg.clear_table()
        if not self._is_catalog_operation_current(operation):
            return
        self._notify_each(state_notifications)
        self._notify("selected_database_name")
        self._notify("selected_table_name")
        self._notify("tables")
        self._notify("has_more_tables")
        self._notify("table_detail")
        self._notify("partitions")
        self._notify("has_more_partitions")
        self._notify("column_statistics")

    def _replace_states(
        self,
        *updates: tuple[str, PaneState, str],
    ) -> tuple[str, ...]:
        notifications: list[str] = []
        for field, state, property_name in updates:
            if getattr(self, field) != state:
                notifications.append(property_name)
            setattr(self, field, state)
        return tuple(notifications)

    def _notify_each(self, property_names: tuple[str, ...]) -> None:
        for property_name in property_names:
            self._notify(property_name)

    def _fail_databases(self, state: PaneState, text: str | None) -> None:
        self._databases_error_text = text
        self._set_state("_databases_state", state, "state")

    def _fail_tables(self, state: PaneState, text: str | None) -> None:
        self._tables_error_text = text
        self._set_state("_tables_state", state, "tables_state")

    def _fail_detail(self, state: PaneState, text: str | None) -> None:
        self._detail_error_text = text
        self._set_state("_detail_state", state, "detail_state")

    def _fail_partitions(self, state: PaneState, text: str | None) -> None:
        self._partitions_error_text = text
        self._set_state("_partitions_state", state, "partitions_state")

    def _fail_statistics(self, state: PaneState, text: str | None) -> None:
        self._statistics_error_text = text
        self._set_state("_statistics_state", state, "statistics_state")

    def _set_state(self, field: str, state: PaneState, property_name: str) -> None:
        if getattr(self, field) == state:
            return
        setattr(self, field, state)
        self._notify(property_name)

    def _begin_shutdown(self) -> None:
        if self._shutdown_started:
            return
        self._shutdown_started = True
        if self._owns_operations:
            self._operations.close()
        self._invalidate_operations()
        self.iceberg.begin_shutdown()

    def _invalidate_operations(self) -> None:
        self._database_generation += 1
        self._selection_request_epoch += 1
        self._table_generation += 1
        self._detail_generation += 1
        self._partition_generation += 1

    def _begin_selection_transition(
        self,
        *,
        database_refresh: int | None = None,
    ) -> _CatalogOperationToken:
        self._selection_request_epoch += 1
        return self._catalog_operation_token(database_refresh=database_refresh)

    def _catalog_operation_token(
        self,
        *,
        database_refresh: int | None = None,
    ) -> _CatalogOperationToken:
        return _CatalogOperationToken(
            selection_request=self._selection_request_epoch,
            table=self._table_generation,
            detail=self._detail_generation,
            partition=self._partition_generation,
            database_refresh=database_refresh,
        )

    def _is_catalog_operation_current(
        self,
        operation: _CatalogOperationToken,
    ) -> bool:
        return (
            self._is_alive()
            and operation.selection_request == self._selection_request_epoch
            and operation.table == self._table_generation
            and operation.detail == self._detail_generation
            and operation.partition == self._partition_generation
            and (
                operation.database_refresh is None
                or operation.database_refresh == self._database_generation
            )
        )

    def _is_table_identity_current(self, generation: int) -> bool:
        return self._is_alive() and generation == self._table_generation

    def _is_database_identity_current(self, generation: int) -> bool:
        return self._is_alive() and generation == self._database_generation

    def _is_partition_identity_current(self, generation: int) -> bool:
        return self._is_alive() and generation == self._partition_generation

    def _committed_selection_identity(self) -> _CommittedSelectionIdentity:
        return _CommittedSelectionIdentity(
            database_name=self._selected_database_name,
            table_name=self._selected_table_name,
            table=self._table_generation,
            detail=self._detail_generation,
            partition=self._partition_generation,
        )

    def _is_pending_empty_clear_current(
        self,
        pending_clear: _PendingEmptyDatabaseClear,
    ) -> bool:
        return (
            self._is_alive()
            and pending_clear.database_refresh == self._database_generation
            and pending_clear.selection_request == self._selection_request_epoch
            and pending_clear.committed_identity == self._committed_selection_identity()
        )

    def _is_alive(self) -> bool:
        return (
            self.status is not ConstructionStatus.DISPOSED
            and not self._shutdown_started
            and self._operations.accepting
        )

    def _notify(self, property_name: str) -> None:
        if not self._is_alive():
            return
        self._publish(property_name)


def _incomplete_discovery(error_text: str | None, cycle_message: str) -> ProviderError:
    # A provider failure on a later page is reported as itself; a repeated
    # continuation token, an empty run or the page cap stays an incomplete discovery.
    if error_text is None or error_text == cycle_message:
        return ProviderError(_DISCOVERY_INCOMPLETE)
    return ProviderError(error_text)


__all__ = ["GlueCatalogVM", "GlueSelectionSuperseded"]
