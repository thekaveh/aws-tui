from __future__ import annotations

import asyncio
import traceback
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest
from vmx import NULL_DISPATCHER, ConstructionStatus, Message, MessageHub

from aws_tui.domain.athena import (
    AthenaCatalogSummary,
    AthenaWorkgroupDetail,
    AthenaWorkgroupSummary,
)
from aws_tui.domain.data_catalog import DatabaseRef, DatabaseSummary, TableRef, TableSummary
from aws_tui.domain.filesystem import (
    AuthRequiredError,
    PermissionDeniedError,
    ProviderError,
    ProviderUnreachableError,
    ThrottledError,
)
from aws_tui.domain.query import (
    NamedQuery,
    PreparedStatement,
    PreparedStatementSummary,
    QueryContext,
    QueryExecutionDetail,
    QueryExecutionRef,
    QueryExecutionSummary,
    QueryState,
    QueryStatistics,
    ResultColumn,
    ResultPage,
)
from aws_tui.domain.sql_policy import ReadOnlySqlPolicy
from aws_tui.infra.connection_resolver import Connection
from aws_tui.infra.crash_dump import CrashDump
from aws_tui.infra.sql_authoring_store import SqlFileStore
from aws_tui.infra.sql_snippet_store import SqlSnippetStore
from aws_tui.vm._component import IsolatedComponentVM
from aws_tui.vm.athena._pager_compat import SnapshotTokenPager, seed_token_pager
from aws_tui.vm.athena.drafts_vm import AthenaDraftsVM
from aws_tui.vm.athena.page_vm import AthenaPageVM
from aws_tui.vm.athena.saved_vm import SavedQueryKind
from aws_tui.vm.file_manager.pane_vm import PaneState
from aws_tui.vm.messages import OpenGlueTableRequest, ServiceOperationFailedMessage
from aws_tui.vm.service_source_vm import SelectionScope, ServiceSelectionStore
from tests.helpers import EVENT_TIMEOUT_SECONDS, record_hub

_STATS = QueryStatistics(1, 1, 1, 1, 0, False)
_COLUMN = ResultColumn("value", "integer", "NULLABLE")


async def _accept_sql_replacement(_message: str) -> bool:
    return True


class PageClient:
    def __init__(
        self,
        *,
        connection_name: str = "analytics",
        region: str = "us-west-2",
    ) -> None:
        self.connection_name = connection_name
        self.region = region
        self.workgroups = [
            AthenaWorkgroupSummary("primary", "ENABLED", None, None),
            AthenaWorkgroupSummary("analysts", "ENABLED", None, None),
        ]
        self.catalogs = {
            "primary": [
                AthenaCatalogSummary("AwsDataCatalog", "LAMBDA", None),
                AthenaCatalogSummary("federated", "LAMBDA", None),
            ],
            "analysts": [AthenaCatalogSummary("AwsDataCatalog", "LAMBDA", None)],
        }
        self.databases = {
            ("primary", "AwsDataCatalog"): ["default"],
            ("primary", "federated"): ["remote"],
            ("analysts", "AwsDataCatalog"): ["events"],
        }
        self.workgroup_calls: list[str | None] = []
        self.workgroup_detail_calls: list[str] = []
        self.catalog_calls: list[tuple[str, str | None]] = []
        self.database_calls: list[tuple[str, str, str | None]] = []
        self.history_calls: list[tuple[str, str | None]] = []
        self.history_error: ProviderError | None = None
        self.block_history_for: str | None = None
        self.history_started = asyncio.Event()
        self.release_history = asyncio.Event()
        self.named_calls: list[tuple[str, str | None]] = []
        self.prepared_calls: list[tuple[str, str | None]] = []
        self.start_calls: list[tuple[str, QueryContext, str]] = []
        self.stop_calls: list[str] = []
        self.result_calls: list[tuple[str, str | None]] = []
        self.block_catalog_for: str | None = None
        self.workgroup_error: ProviderError | None = None
        self.workgroup_detail_error: ProviderError | None = None
        self.catalog_error: ProviderError | None = None
        self.database_error: ProviderError | None = None
        self.database_row_override: DatabaseSummary | None = None
        self.catalog_started = asyncio.Event()
        self.release_catalog = asyncio.Event()
        self.block_workgroup_detail_for: str | None = None
        self.workgroup_detail_started = asyncio.Event()
        self.release_workgroup_detail = asyncio.Event()
        self.block_results = False
        self.ignore_results_cancellation = False
        self.results_started = asyncio.Event()
        self.results_cancelled = asyncio.Event()
        self.release_results = asyncio.Event()
        self.block_prepared_detail = False
        self.prepared_detail_error: ProviderError | None = None
        self.ignore_prepared_detail_cancellation = False
        self.prepared_detail_started = asyncio.Event()
        self.prepared_detail_cancelled = asyncio.Event()
        self.release_prepared_detail = asyncio.Event()
        self.named = NamedQuery(
            "named-1",
            "Event count",
            None,
            "events",
            "SELECT count(*) FROM events",
            "analysts",
        )
        self.prepared = PreparedStatement(
            "prepared-1",
            "SELECT * FROM events WHERE id = ?",
            "analysts",
            "One event",
            datetime(2026, 7, 25, tzinfo=UTC),
        )
        self.workgroup_details = {
            "primary": AthenaWorkgroupDetail(
                self.workgroups[0],
                "s3://athena-results/primary/",
                True,
                True,
                None,
                "Athena engine version 3",
                False,
            ),
            "analysts": AthenaWorkgroupDetail(
                self.workgroups[1],
                None,
                True,
                False,
                10_000_000,
                "Athena engine version 3",
                True,
            ),
        }

    async def list_workgroups_page(
        self,
        *,
        start_token: str | None = None,
    ) -> tuple[list[AthenaWorkgroupSummary], str | None]:
        self.workgroup_calls.append(start_token)
        if self.workgroup_error is not None:
            raise self.workgroup_error
        return list(self.workgroups), None

    async def get_workgroup(self, name: str) -> AthenaWorkgroupDetail:
        self.workgroup_detail_calls.append(name)
        if self.workgroup_detail_error is not None:
            raise self.workgroup_detail_error
        if name == self.block_workgroup_detail_for:
            self.workgroup_detail_started.set()
            await self.release_workgroup_detail.wait()
        return self.workgroup_details[name]

    async def list_catalogs_page(
        self,
        *,
        workgroup: str | None = None,
        start_token: str | None = None,
    ) -> tuple[list[AthenaCatalogSummary], str | None]:
        assert workgroup is not None
        self.catalog_calls.append((workgroup, start_token))
        if self.catalog_error is not None:
            raise self.catalog_error
        if workgroup == self.block_catalog_for:
            self.catalog_started.set()
            await self.release_catalog.wait()
        return list(self.catalogs[workgroup]), None

    async def list_databases_page(
        self,
        catalog: str,
        *,
        workgroup: str | None = None,
        start_token: str | None = None,
    ) -> tuple[list[DatabaseSummary], str | None]:
        assert workgroup is not None
        self.database_calls.append((workgroup, catalog, start_token))
        if self.database_error is not None:
            raise self.database_error
        rows = [
            DatabaseSummary(
                DatabaseRef(
                    catalog,
                    name,
                    self.connection_name,
                    self.region,
                ),
                None,
                None,
                None,
            )
            for name in self.databases[(workgroup, catalog)]
        ]
        if self.database_row_override is not None:
            rows = [self.database_row_override]
        return rows, None

    async def list_tables_page(
        self,
        catalog: str,
        database: str,
        *,
        workgroup: str | None = None,
        start_token: str | None = None,
    ) -> tuple[list[TableSummary], str | None]:
        return [], None

    async def list_query_executions_page(
        self,
        workgroup: str,
        *,
        start_token: str | None = None,
    ) -> tuple[list[QueryExecutionRef], str | None]:
        self.history_calls.append((workgroup, start_token))
        if self.history_error is not None:
            raise self.history_error
        if workgroup == self.block_history_for:
            self.history_started.set()
            await self.release_history.wait()
        return [
            QueryExecutionRef(
                f"history-{workgroup}",
                self.connection_name,
                self.region,
                workgroup,
            )
        ], None

    async def get_query_execution(self, execution_id: str) -> QueryExecutionDetail:
        workgroup = execution_id.removeprefix("history-")
        if execution_id.startswith("q-app-"):
            workgroup = "primary"
        context = QueryContext(
            self.connection_name,
            self.region,
            workgroup,
            "AwsDataCatalog",
            "default",
        )
        ref = QueryExecutionRef(
            execution_id,
            self.connection_name,
            self.region,
            workgroup,
        )
        return QueryExecutionDetail(
            QueryExecutionSummary(
                ref,
                QueryState.SUCCEEDED,
                datetime(2026, 7, 25, tzinfo=UTC),
                datetime(2026, 7, 25, 0, 0, 1, tzinfo=UTC),
                "DML",
            ),
            None,
            context,
            _STATS,
            "s3://private/result.csv",
            "Athena engine version 3",
            None,
        )

    async def get_query_executions(
        self,
        execution_ids: list[str],
    ) -> tuple[QueryExecutionDetail, ...]:
        details: list[QueryExecutionDetail] = []
        for execution_id in execution_ids:
            details.append(await self.get_query_execution(execution_id))
        return tuple(details)

    async def list_named_queries_page(
        self,
        workgroup: str,
        *,
        start_token: str | None = None,
    ) -> tuple[list[str], str | None]:
        self.named_calls.append((workgroup, start_token))
        return ([self.named.query_id] if workgroup == "analysts" else []), None

    async def get_named_queries(self, ids: list[str]) -> tuple[NamedQuery, ...]:
        return (self.named,) if self.named.query_id in ids else ()

    async def list_prepared_statements_page(
        self,
        workgroup: str,
        *,
        start_token: str | None = None,
    ) -> tuple[list[PreparedStatementSummary], str | None]:
        self.prepared_calls.append((workgroup, start_token))
        if workgroup != "analysts":
            return [], None
        return [PreparedStatementSummary(self.prepared.name, self.prepared.last_modified_at)], None

    async def get_prepared_statement(
        self,
        name: str,
        workgroup: str,
    ) -> PreparedStatement:
        assert (name, workgroup) == (self.prepared.name, self.prepared.workgroup)
        self.prepared_detail_started.set()
        if self.prepared_detail_error is not None:
            raise self.prepared_detail_error
        if self.block_prepared_detail:
            try:
                await self.release_prepared_detail.wait()
            except asyncio.CancelledError:
                self.prepared_detail_cancelled.set()
                if not self.ignore_prepared_detail_cancellation:
                    raise
                await self.release_prepared_detail.wait()
        return self.prepared

    async def start_query(
        self,
        sql: str,
        context: QueryContext,
        *,
        request_token: str,
    ) -> QueryExecutionRef:
        self.start_calls.append((sql, context, request_token))
        return QueryExecutionRef(
            f"q-app-{len(self.start_calls)}",
            context.connection_name,
            context.region,
            context.workgroup,
        )

    async def stop_query(self, execution_id: str) -> None:
        self.stop_calls.append(execution_id)

    async def get_results_page(
        self,
        execution_id: str,
        *,
        start_token: str | None = None,
    ) -> ResultPage:
        self.result_calls.append((execution_id, start_token))
        if self.block_results:
            self.results_started.set()
            try:
                await self.release_results.wait()
            except asyncio.CancelledError:
                self.results_cancelled.set()
                if not self.ignore_results_cancellation:
                    raise
                await self.release_results.wait()
        return ResultPage((_COLUMN,), (("1",),), None)


class OwnedSelectionStore(ServiceSelectionStore):
    def __init__(self) -> None:
        super().__init__()
        self.dispose_calls = 0

    def dispose(self) -> None:
        self.dispose_calls += 1


def make_page_vm(
    client: PageClient,
    *,
    selection_store: ServiceSelectionStore | None = None,
    connection_name: str | None = None,
    region: str | None = None,
    hub: MessageHub[Message] | None = None,
    drafts: AthenaDraftsVM | None = None,
    drafts_active: bool = True,
    source_is_current: Callable[[], Awaitable[bool]] | None = None,
    sql_files: SqlFileStore | None = None,
    sql_snippets: SqlSnippetStore | None = None,
) -> AthenaPageVM:
    connection = Connection(
        name=connection_name or client.connection_name,
        kind="aws",
        region=region or client.region,
        source="config",
        profile=connection_name or client.connection_name,
    )
    resolved_hub: MessageHub[Message] = hub if hub is not None else MessageHub()
    page = AthenaPageVM(
        client=client,
        policy=ReadOnlySqlPolicy(),
        connection=connection,
        hub=resolved_hub,
        dispatcher=NULL_DISPATCHER,
        selection_store=selection_store,
        drafts=drafts,
        drafts_active=drafts_active,
        source_is_current=source_is_current,
        sql_files=sql_files,
        sql_snippets=sql_snippets,
    )
    page.construct()
    return page


async def _snapshot_failure_artifacts(
    page: AthenaPageVM,
    snapshot: object,
    crash_dir: Path,
) -> tuple[str, str, str]:
    try:
        await page.restore_snapshot(snapshot)  # type: ignore[arg-type]
    except ValueError as error:
        snapshot = None
        trace = "".join(
            traceback.TracebackException.from_exception(
                error,
                capture_locals=True,
            ).format()
        )
        crash_path = CrashDump(base_dir=crash_dir).write(exc=error)
        return str(error), trace, crash_path.read_text(encoding="utf-8")
    raise AssertionError("mismatched snapshot should fail closed")


def _page_restore_state(
    page: AthenaPageVM,
    store: ServiceSelectionStore,
) -> tuple[object, ...]:
    scope = SelectionScope("athena", "analytics", "us-west-2")
    return (
        page.context,
        page.active_view,
        page.query.context,
        page.query.sql,
        page.query.execution_ref,
        page.query.state,
        page.results.execution_id,
        page.results.columns,
        page.results.rows,
        page.results.state,
        page.results.error_text,
        page.results.has_more,
        page.results.limit_reached,
        page.history.selected_execution_id,
        page.history.items,
        page.history.detail,
        page.history.state,
        page.history.error_text,
        page.history.has_more,
        page.history.limit_reached,
        page.saved.selected_kind,
        page.saved.selected_query_id,
        page.saved.named_queries,
        page.saved.prepared_statements,
        page.saved.selected_named_query,
        page.saved.selected_prepared_statement,
        page.saved.named_state,
        page.saved.prepared_state,
        page.saved.detail_state,
        page.saved.named_error_text,
        page.saved.prepared_error_text,
        page.saved.detail_error_text,
        page.saved.named_limit_reached,
        page.saved.prepared_limit_reached,
        tuple(page.workgroups),
        tuple(page.catalogs),
        tuple(page.databases),
        page.workgroup_detail,
        page.workgroup_detail_state,
        page.workgroups_state,
        page.catalogs_state,
        page.databases_state,
        page.workgroups_error_text,
        page.catalogs_error_text,
        page.databases_error_text,
        page.workgroup_limit_reached,
        page.catalog_limit_reached,
        page.database_limit_reached,
        frozenset(page._loaded_views),  # type: ignore[attr-defined]
        dict(store._values),  # type: ignore[attr-defined]
        tuple(
            (key, store.get(scope, key))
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


def _provider_call_counts(client: PageClient) -> tuple[int, ...]:
    return (
        len(client.workgroup_calls),
        len(client.workgroup_detail_calls),
        len(client.catalog_calls),
        len(client.database_calls),
        len(client.history_calls),
        len(client.named_calls),
        len(client.prepared_calls),
        len(client.start_calls),
        len(client.result_calls),
    )


@pytest.mark.asyncio
async def test_open_table_preserves_context_and_prefills_without_execution() -> None:
    client = PageClient()
    page = make_page_vm(client)
    await page.setup()
    ref = TableRef(
        "AwsDataCatalog",
        "default",
        'events"archive',
        "analytics",
        "us-west-2",
    )

    await page.open_table(ref, snapshot_id=42)

    assert page.active_view == "query"
    assert page.context == QueryContext(
        "analytics",
        "us-west-2",
        "primary",
        "AwsDataCatalog",
        "default",
    )
    assert page.query.sql == (
        'SELECT * FROM "default"."events""archive" FOR VERSION AS OF 42 LIMIT 5'
    )
    assert page.query.execution_ref is None
    assert client.start_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "ref",
    [
        TableRef("AwsDataCatalog", "default", "events", "other", "us-west-2"),
        TableRef("AwsDataCatalog", "default", "events", "analytics", "us-east-1"),
        TableRef("missing", "default", "events", "analytics", "us-west-2"),
        TableRef("AwsDataCatalog", "missing", "events", "analytics", "us-west-2"),
    ],
)
async def test_open_table_rejects_mismatched_or_unavailable_identity(
    ref: TableRef,
) -> None:
    page = make_page_vm(PageClient())
    await page.setup()
    before = (page.context, page.active_view, page.query.sql)

    with pytest.raises(ValueError, match="table"):
        await page.open_table(ref)

    assert (page.context, page.active_view, page.query.sql) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("token_mode", ["repeated", "unique"])
async def test_open_table_bounds_empty_catalog_discovery_pages(token_mode: str) -> None:
    class EndlessCatalogClient(PageClient):
        def __init__(self) -> None:
            super().__init__()
            self.initial = AthenaCatalogSummary("initial", "LAMBDA", None)
            self.catalogs["primary"] = [self.initial]
            self.databases[("primary", "initial")] = ["default"]
            self.page_number = 0

        async def list_catalogs_page(  # type: ignore[override]
            self,
            *,
            workgroup: str | None = None,
            start_token: str | None = None,
        ) -> tuple[list[AthenaCatalogSummary], str | None]:
            assert workgroup is not None
            self.catalog_calls.append((workgroup, start_token))
            if start_token is None:
                return [self.initial], "TOKEN_SECRET-1"
            self.page_number += 1
            next_token = (
                "TOKEN_SECRET-1"
                if token_mode == "repeated"
                else f"TOKEN_SECRET-{self.page_number + 1}"
            )
            return [], next_token

    client = EndlessCatalogClient()
    page = make_page_vm(client)
    await page.setup()
    missing = TableRef(
        "missing",
        "default",
        "events",
        "analytics",
        "us-west-2",
    )

    with pytest.raises(
        ProviderError,
        match=r"^Athena catalog discovery did not complete$",
    ) as caught:
        await asyncio.wait_for(page.open_table(missing), timeout=1)

    assert len(client.catalog_calls) <= 8
    rendered = "".join(
        traceback.TracebackException.from_exception(
            caught.value,
            capture_locals=True,
        ).format()
    )
    assert "TOKEN_SECRET" not in rendered


@pytest.mark.asyncio
async def test_open_table_allows_finite_empty_catalog_pages_before_match() -> None:
    class SparseCatalogClient(PageClient):
        def __init__(self) -> None:
            super().__init__()
            self.initial = AthenaCatalogSummary("initial", "LAMBDA", None)
            self.target = AthenaCatalogSummary("target", "LAMBDA", None)
            self.catalogs["primary"] = [self.initial]
            self.databases[("primary", "initial")] = ["default"]
            self.databases[("primary", "target")] = ["warehouse"]

        async def list_catalogs_page(  # type: ignore[override]
            self,
            *,
            workgroup: str | None = None,
            start_token: str | None = None,
        ) -> tuple[list[AthenaCatalogSummary], str | None]:
            assert workgroup is not None
            self.catalog_calls.append((workgroup, start_token))
            pages = {
                None: ([self.initial], "page-1"),
                "page-1": ([], "page-2"),
                "page-2": ([], "page-3"),
                "page-3": ([self.target], None),
            }
            return pages[start_token]

    client = SparseCatalogClient()
    page = make_page_vm(client)
    await page.setup()
    target = TableRef(
        "target",
        "warehouse",
        "events",
        "analytics",
        "us-west-2",
    )

    await asyncio.wait_for(page.open_table(target), timeout=1)

    assert page.context.catalog == "target"
    assert page.context.database == "warehouse"
    assert client.catalog_calls == [
        ("primary", None),
        ("primary", "page-1"),
        ("primary", "page-2"),
        ("primary", "page-3"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("token_mode", ["repeated", "unique"])
async def test_open_table_bounds_empty_database_discovery_pages(token_mode: str) -> None:
    class EndlessDatabaseClient(PageClient):
        def __init__(self) -> None:
            super().__init__()
            self.page_number = 0

        async def list_databases_page(  # type: ignore[override]
            self,
            catalog: str,
            *,
            workgroup: str | None = None,
            start_token: str | None = None,
        ) -> tuple[list[DatabaseSummary], str | None]:
            assert workgroup is not None
            self.database_calls.append((workgroup, catalog, start_token))
            if start_token is None:
                return [
                    DatabaseSummary(
                        DatabaseRef(
                            catalog,
                            "default",
                            self.connection_name,
                            self.region,
                        ),
                        None,
                        None,
                        None,
                    )
                ], "page-1"
            self.page_number += 1
            next_token = "page-1" if token_mode == "repeated" else f"page-{self.page_number + 1}"
            return [], next_token

    client = EndlessDatabaseClient()
    page = make_page_vm(client)
    await page.setup()
    missing = TableRef(
        "AwsDataCatalog",
        "missing",
        "events",
        "analytics",
        "us-west-2",
    )

    with pytest.raises(ProviderError, match=r"^Athena database discovery did not complete$"):
        await asyncio.wait_for(page.open_table(missing), timeout=1)

    assert len(client.database_calls) <= 8


@pytest.mark.asyncio
async def test_open_table_in_glue_requires_one_visible_unambiguous_table() -> None:
    page = make_page_vm(PageClient())
    await page.setup()
    messages: list[OpenGlueTableRequest] = []
    subscription = page.hub.messages.subscribe(
        on_next=lambda message: (
            messages.append(message) if isinstance(message, OpenGlueTableRequest) else None
        )
    )
    try:
        page.query.set_sql("SELECT * FROM events AS first JOIN events AS second USING (id)")
        # The command list asks the same predicate the action uses.
        assert page.can_open_table_in_glue()
        assert page.open_table_in_glue()
        assert messages == [
            OpenGlueTableRequest(
                TableRef(
                    "AwsDataCatalog",
                    "default",
                    "events",
                    "analytics",
                    "us-west-2",
                )
            )
        ]

        page.query.set_sql("SELECT * FROM events JOIN users USING (id)")
        assert not page.can_open_table_in_glue()
        assert not page.open_table_in_glue()
        page.query.set_sql('SELECT * FROM "foreign"."default"."events"')
        assert not page.can_open_table_in_glue()
        assert not page.open_table_in_glue()
        page.query.set_sql("SELECT * FROM events")
        await page.select_view("history")
        assert not page.can_open_table_in_glue()
        assert not page.open_table_in_glue()
        await page.select_view("query")
        assert page.can_open_table_in_glue()
        assert page.is_alive
        page.dispose()
        assert not page.is_alive
        assert not page.can_open_table_in_glue()
        assert not page.open_table_in_glue()
        assert len(messages) == 1
    finally:
        subscription.dispose()


def test_athena_package_exports_task_4_viewmodels() -> None:
    from aws_tui.vm.athena import AthenaHistoryVM, AthenaPageVM, AthenaSavedVM

    assert AthenaHistoryVM.__name__ == "AthenaHistoryVM"
    assert AthenaSavedVM.__name__ == "AthenaSavedVM"
    assert AthenaPageVM.__name__ == "AthenaPageVM"


@pytest.mark.asyncio
async def test_setup_loads_context_lists_in_order_and_keeps_other_views_lazy() -> None:
    client = PageClient()
    page = make_page_vm(client)

    await page.setup()

    assert isinstance(page._workgroup_pager, SnapshotTokenPager)  # type: ignore[attr-defined]
    assert isinstance(page._catalog_pager, SnapshotTokenPager)  # type: ignore[attr-defined]
    assert isinstance(page._database_pager, SnapshotTokenPager)  # type: ignore[attr-defined]
    assert page.context == QueryContext(
        "analytics",
        "us-west-2",
        "primary",
        "AwsDataCatalog",
        "default",
    )
    assert client.workgroup_calls == [None]
    assert client.workgroup_detail_calls == ["primary"]
    assert page.workgroup_detail == client.workgroup_details["primary"]
    assert page.workgroup_detail_state is PaneState.IDLE
    assert client.catalog_calls == [("primary", None)]
    assert client.database_calls == [("primary", "AwsDataCatalog", None)]
    assert client.history_calls == []
    assert client.named_calls == []
    assert client.prepared_calls == []


@pytest.mark.asyncio
async def test_workgroup_detail_error_is_stable_and_blocks_executable_context() -> None:
    client = PageClient()
    client.workgroup_detail_error = ProviderError(
        "failed for s3://private-bucket/sensitive-prefix/"
    )
    page = make_page_vm(client)

    await page.setup()

    assert page.workgroup_detail is None
    assert page.workgroup_detail_state is PaneState.ERROR
    assert page.workgroup_detail_error_text == "Athena workgroup request failed"
    assert "private-bucket" not in repr(page)
    assert page.context.catalog == ""
    assert page.context.database == ""
    assert client.catalog_calls == []


@pytest.mark.asyncio
async def test_query_refresh_recovers_failed_current_workgroup_detail_context() -> None:
    client = PageClient()
    client.workgroup_detail_error = ProviderError("temporarily unavailable")
    page = make_page_vm(client)

    await page.setup()

    assert page.context.workgroup == "primary"
    assert page.context.catalog == ""
    assert page.context.database == ""
    assert page.workgroup_detail_state is PaneState.ERROR

    client.workgroup_detail_error = None
    await page.refresh_query_context()

    assert client.workgroup_detail_calls == ["primary", "primary"]
    assert page.context == QueryContext(
        "analytics",
        "us-west-2",
        "primary",
        "AwsDataCatalog",
        "default",
    )
    assert page.workgroup_detail_state is PaneState.IDLE
    assert page.workgroup_detail_error_text is None
    assert page.catalogs_state is PaneState.IDLE
    assert page.catalogs_error_text is None
    assert page.databases_state is PaneState.IDLE
    assert page.databases_error_text is None
    page.query.set_sql("SELECT 1")
    await page.query.execute()
    assert client.start_calls[-1][1] == page.context


@pytest.mark.asyncio
@pytest.mark.parametrize("failed_list", ["catalog", "database"])
async def test_query_refresh_recovers_failed_context_discovery(failed_list: str) -> None:
    client = PageClient()
    setattr(client, f"{failed_list}_error", ProviderError("temporarily unavailable"))
    page = make_page_vm(client)
    try:
        await page.setup()
        assert page.context.database == ""
        setattr(client, f"{failed_list}_error", None)

        await page.refresh_query_context()

        assert page.context == QueryContext(
            "analytics", "us-west-2", "primary", "AwsDataCatalog", "default"
        )
        assert page.catalogs_state is PaneState.IDLE
        assert page.catalogs_error_text is None
        assert page.databases_state is PaneState.IDLE
        assert page.databases_error_text is None
        page.query.set_sql("SELECT 1")
        await page.query.execute()
        assert client.start_calls[-1][1] == page.context
    finally:
        await page.shutdown()
        page.dispose()


@pytest.mark.asyncio
async def test_query_refresh_preserves_workgroup_selected_from_a_later_page() -> None:
    client = PageClient()

    async def paged_workgroups(*, start_token: str | None = None):
        client.workgroup_calls.append(start_token)
        if start_token is None:
            return [client.workgroups[0]], "second"
        return [client.workgroups[1]], None

    client.list_workgroups_page = paged_workgroups  # type: ignore[method-assign]
    page = make_page_vm(client)
    try:
        await page.setup()
        await page.load_more_workgroups()
        await page.select_workgroup("analysts")
        expected = page.context
        page.query.set_sql("SELECT 42")

        await page.refresh_query_context()

        assert page.context == expected
        assert page.query.sql == "SELECT 42"
        assert client.workgroup_calls == [None, "second", None, "second"]
        assert client.workgroup_detail_calls == ["primary", "analysts", "analysts"]
    finally:
        await page.shutdown()
        page.dispose()


@pytest.mark.asyncio
async def test_query_refresh_cannot_replace_a_newer_catalog_selection() -> None:
    client = PageClient()
    page = make_page_vm(client)
    started, release = asyncio.Event(), asyncio.Event()
    try:
        await page.setup()

        async def blocked_workgroups(*, start_token: str | None = None):
            started.set()
            await release.wait()
            return [client.workgroups[1]], None

        client.list_workgroups_page = blocked_workgroups  # type: ignore[method-assign]
        refreshing = asyncio.create_task(page.refresh_query_context())
        await started.wait()
        await page.select_catalog("federated")
        expected = page.context
        assert expected.catalog == "federated"
        release.set()
        await refreshing

        assert page.context == expected
        assert client.workgroup_detail_calls == ["primary"]
    finally:
        release.set()
        await page.shutdown()
        page.dispose()


@pytest.mark.asyncio
async def test_query_refresh_preserves_context_when_workgroup_discovery_is_capped() -> None:
    client = PageClient()
    page = make_page_vm(client)
    try:
        await page.setup()
        await page.select_workgroup("analysts")
        expected = page.context

        async def capped_workgroups(*, start_token: str | None = None):
            return [
                AthenaWorkgroupSummary(f"group-{index}", "ENABLED", None, None)
                for index in range(1000)
            ], "beyond-limit"

        client.list_workgroups_page = capped_workgroups  # type: ignore[method-assign]
        await page.refresh_query_context()

        assert page.workgroup_limit_reached
        assert page.context == expected
    finally:
        await page.shutdown()
        page.dispose()


@pytest.mark.asyncio
async def test_query_refresh_treats_a_page_past_the_cap_as_incomplete_not_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A page that crosses the safety cap raised PagerCollectionLimitError, which
    the refresh reported as a provider failure with an error list."""
    from aws_tui.vm.athena import page_vm

    client = PageClient()
    page = make_page_vm(client)
    try:
        await page.setup()
        await page.select_workgroup("analysts")
        expected = page.context
        monkeypatch.setattr(page_vm, "_MAX_CONTEXT_ITEMS", 5, raising=False)

        async def paged_workgroups(*, start_token: str | None = None):
            start = int(start_token or 0)
            rows = [
                AthenaWorkgroupSummary(f"group-{index}", "ENABLED", None, None)
                for index in range(start, start + 3)
            ]
            return rows, str(start + 3)

        client.list_workgroups_page = paged_workgroups  # type: ignore[method-assign]
        await page.refresh_query_context()

        assert page.workgroups_state is not PaneState.ERROR
        assert page.workgroups_error_text is None
        assert page.context == expected
    finally:
        await page.shutdown()
        page.dispose()


@pytest.mark.asyncio
async def test_disabled_workgroup_allows_history_but_never_query_submission() -> None:
    client = PageClient()
    disabled = replace(client.workgroups[0], state="DISABLED")
    client.workgroups[0] = disabled
    client.workgroup_details["primary"] = replace(
        client.workgroup_details["primary"], summary=disabled
    )
    page = make_page_vm(client)
    try:
        await page.setup()
        await page.select_view("history")
        assert client.history_calls == [("primary", None)]
        await page.select_view("query")
        page.query.set_sql("SELECT 1")

        assert not page.query.execute_command.can_execute()
        await page.query.execute()
        assert client.start_calls == []
    finally:
        await page.shutdown()
        page.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled_available", [True, False])
async def test_table_handoff_requires_enabled_workgroup_on_later_page(
    enabled_available: bool,
) -> None:
    client = PageClient()
    for index, summary in enumerate(client.workgroups):
        if index == 0 or not enabled_available:
            disabled = replace(summary, state="DISABLED")
            client.workgroups[index] = disabled
            client.workgroup_details[summary.name] = replace(
                client.workgroup_details[summary.name], summary=disabled
            )
    client.databases[("analysts", "AwsDataCatalog")] = ["default"]

    async def paged_workgroups(*, start_token: str | None = None):
        client.workgroup_calls.append(start_token)
        return (
            ([client.workgroups[0]], "second")
            if start_token is None
            else ([client.workgroups[1]], None)
        )

    client.list_workgroups_page = paged_workgroups  # type: ignore[method-assign]
    page = make_page_vm(client)
    try:
        await page.setup()
        page.query.set_sql("SELECT 42")
        ref = TableRef("AwsDataCatalog", "default", "events", "analytics", "us-west-2")
        if enabled_available:
            await page.open_table(ref, confirm=_accept_sql_replacement)
            assert page.context.workgroup == "analysts"
            assert page.query.sql == 'SELECT * FROM "default"."events" LIMIT 5'
            assert page.query.execute_command.can_execute()
        else:
            with pytest.raises(ValueError, match="enabled workgroup"):
                await page.open_table(ref, confirm=_accept_sql_replacement)
            assert page.query.sql == "SELECT 42"
        assert client.start_calls == []
    finally:
        await page.shutdown()
        page.dispose()


@pytest.mark.asyncio
async def test_table_handoff_skips_authoritative_disabled_detail_despite_enabled_summary() -> None:
    client = PageClient()
    client.workgroup_details["primary"] = replace(
        client.workgroup_details["primary"],
        summary=replace(client.workgroups[0], state="DISABLED"),
    )
    client.databases[("analysts", "AwsDataCatalog")] = ["default"]
    page = make_page_vm(client)
    try:
        await page.setup()
        await page.open_table(
            TableRef("AwsDataCatalog", "default", "events", "analytics", "us-west-2")
        )
        assert page.context.workgroup == "analysts"
        assert client.workgroup_detail_calls == ["primary", "analysts"]
        assert page.query.execute_command.can_execute()
        assert client.start_calls == []
    finally:
        await page.shutdown()
        page.dispose()


@pytest.mark.asyncio
async def test_query_refresh_selects_a_valid_fallback_when_workgroup_disappears() -> None:
    client = PageClient()
    store = ServiceSelectionStore()
    page = make_page_vm(client, selection_store=store)
    await page.setup()
    client.workgroups = [client.workgroups[1]]

    await page.refresh_query_context()

    assert page.context == QueryContext(
        "analytics",
        "us-west-2",
        "analysts",
        "AwsDataCatalog",
        "events",
    )
    assert page.query.context == page.context
    scope = SelectionScope("athena", "analytics", "us-west-2")
    assert store.get(scope, "workgroup") == "analysts"


@pytest.mark.asyncio
async def test_query_refresh_clears_executable_context_when_no_workgroups_remain() -> None:
    client = PageClient()
    store = ServiceSelectionStore()
    page = make_page_vm(client, selection_store=store)
    await page.setup()
    page.query.set_sql("SELECT 1")
    client.workgroups = []

    await page.refresh_query_context()
    await page.query.execute()

    empty = QueryContext("analytics", "us-west-2", "", "", "")
    assert page.context == empty
    assert page.query.context == empty
    assert page.workgroup_detail is None
    assert page.workgroup_detail_state is PaneState.EMPTY
    assert client.start_calls == []
    scope = SelectionScope("athena", "analytics", "us-west-2")
    assert all(store.get(scope, key) is None for key in ("workgroup", "catalog", "database"))


@pytest.mark.asyncio
async def test_late_workgroup_detail_cannot_replace_the_current_selection() -> None:
    client = PageClient()
    page = make_page_vm(client)
    await page.setup()
    client.block_workgroup_detail_for = "analysts"

    stale = asyncio.create_task(page.select_workgroup("analysts"))
    await client.workgroup_detail_started.wait()
    client.block_workgroup_detail_for = None
    await page.select_workgroup("primary")
    client.release_workgroup_detail.set()
    await stale

    assert page.context.workgroup == "primary"
    assert page.workgroup_detail == client.workgroup_details["primary"]
    assert page.workgroup_detail_state is PaneState.IDLE


@pytest.mark.asyncio
async def test_shutdown_drains_workgroup_detail_without_late_publication() -> None:
    client = PageClient()
    page = make_page_vm(client)
    await page.setup()
    client.block_workgroup_detail_for = "analysts"

    selection = asyncio.create_task(page.select_workgroup("analysts"))
    await client.workgroup_detail_started.wait()
    shutdown = asyncio.create_task(page.shutdown())
    await shutdown
    with pytest.raises(asyncio.CancelledError):
        await selection

    assert page.context.workgroup == ""
    assert page.workgroup_detail is None
    assert page.workgroup_detail_state is PaneState.EMPTY


@pytest.mark.asyncio
async def test_history_is_scoped_to_selected_workgroup_and_loaded_once() -> None:
    client = PageClient()
    page = make_page_vm(client)
    await page.setup()
    await page.select_workgroup("analysts")

    await page.select_view("history")
    await page.select_view("query")
    await page.select_view("history")

    assert {row.ref.workgroup for row in page.history.items} == {"analysts"}
    assert client.history_calls == [("analysts", None)]
    assert client.stop_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("view", ["history", "saved"])
@pytest.mark.parametrize(
    "change",
    [
        "catalog_without_databases",
        "catalog_database_list_fails",
        "workgroup_without_catalogs",
        "workgroup_catalog_list_fails",
        "workgroup_detail_fails",
    ],
)
async def test_a_context_change_that_stops_early_reloads_the_active_history_or_saved_view(
    view: str,
    change: str,
) -> None:
    """Every context change empties History and Saved, so each exit reloads the open one."""
    client = PageClient()
    client.catalogs["primary"].append(AthenaCatalogSummary("empty", "LAMBDA", None))
    client.databases[("primary", "empty")] = []
    page = make_page_vm(client)
    await page.setup()
    await page.select_view(view)  # type: ignore[arg-type]
    calls = client.history_calls if view == "history" else client.named_calls
    assert calls == [("primary", None)]

    workgroup = "analysts" if change.startswith("workgroup") else "primary"
    if change == "catalog_without_databases":
        await page.select_catalog("empty")
    elif change == "catalog_database_list_fails":
        client.database_error = ProviderError("database list failed")
        await page.select_catalog("federated")
    elif change == "workgroup_without_catalogs":
        client.catalogs["analysts"] = []
        await page.select_workgroup("analysts")
    elif change == "workgroup_catalog_list_fails":
        client.catalog_error = ProviderError("catalog list failed")
        await page.select_workgroup("analysts")
    else:
        client.workgroup_detail_error = ProviderError("workgroup detail failed")
        await page.select_workgroup("analysts")

    assert page.context.workgroup == workgroup
    assert page.context.database == ""
    assert calls == [("primary", None), (workgroup, None)]
    if view == "history":
        assert page.history.state is PaneState.IDLE
        assert {row.ref.workgroup for row in page.history.items} == {workgroup}
    await page.shutdown()
    page.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("view", ["history", "saved"])
@pytest.mark.parametrize("emptied", ["catalogs", "databases"])
async def test_a_context_refresh_that_empties_the_context_reloads_the_open_history_or_saved_view(
    view: str,
    emptied: str,
) -> None:
    """A refresh that finds the selected catalog or database gone also empties History and Saved."""
    client = PageClient()
    page = make_page_vm(client)
    await page.setup()
    await page.select_view(view)  # type: ignore[arg-type]
    calls = client.history_calls if view == "history" else client.named_calls
    assert calls == [("primary", None)]

    if emptied == "catalogs":
        client.catalogs["primary"] = []
    else:
        client.databases[("primary", "AwsDataCatalog")] = []
    await page.refresh_query_context()

    assert page.context.database == ""
    assert calls == [("primary", None), ("primary", None)]
    if view == "history":
        assert page.history.state is PaneState.IDLE
    await page.shutdown()
    page.dispose()


@pytest.mark.asyncio
async def test_catalog_change_invalidates_results_before_new_context_load_finishes() -> None:
    client = PageClient()
    page = make_page_vm(client)
    await page.setup()
    page.query.set_sql("SELECT 1")
    await page.query.execute()
    assert page.results.rows == (("1",),)

    change = asyncio.create_task(page.select_catalog("federated", confirm=_accept_sql_replacement))
    await asyncio.sleep(0)

    assert page.results.rows == ()
    await change
    assert page.context.catalog == "federated"
    assert page.context.database == "remote"


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", [False, True, "flag"])
async def test_source_editor_fallback_validates_before_clearing_context(invalid):
    client = PageClient()
    original = make_page_vm(client)
    candidate = make_page_vm(client)
    try:
        await original.setup()
        await candidate.setup()
        await original.select_catalog("federated")
        original.query.set_sql("SELECT 'original editor'")
        snapshot = original.export_editor_snapshot()
        candidate.query.set_sql("SELECT 'candidate editor'")
        before = candidate.export_snapshot()
        if invalid:
            if invalid == "flag":
                snapshot = replace(snapshot, context_selection_required="invalid")
            else:
                snapshot = replace(
                    snapshot,
                    editor=replace(
                        snapshot.editor,
                        context=replace(snapshot.editor.context, connection_name="other-source"),
                    ),
                )
            with pytest.raises(ValueError, match="provenance"):
                await candidate.restore_source_editor(snapshot)
            assert candidate.export_snapshot() == before
        else:
            await candidate.restore_source_editor(snapshot)
            assert candidate.query.sql == "SELECT 'original editor'"
            assert candidate.context.workgroup == ""
            assert not candidate.query.execute_command.can_execute()
            await candidate.query.execute()
            assert not client.start_calls
            await candidate.refresh_query_context()
            assert candidate.context.workgroup == ""
            assert not candidate.query.execute_command.can_execute()
            required = candidate.export_editor_snapshot()
            candidate.install_editor_snapshot(replace(required, context_selection_required=False))
            assert candidate.export_editor_snapshot().context_selection_required
            revision = candidate.context_choice_revision
            await candidate.select_workgroup("not-an-available-workgroup")
            assert candidate.context_choice_revision == revision
            assert not candidate.query.execute_command.can_execute()
            # Explicit confirmation permits context recovery while an empty
            # table list retains the authored editor and its provenance.
            await candidate.select_workgroup("primary", confirm=_accept_sql_replacement)
            assert candidate.query.sql == "SELECT 'original editor'"
            assert candidate.query.execute_command.can_execute()
    finally:
        await original.shutdown()
        await candidate.shutdown()
        original.dispose()
        candidate.dispose()


@pytest.mark.parametrize("outcome", ["failure", "cancelled", "success"])
async def test_table_resolution_owns_unresolved_source_editor_decision(monkeypatch, outcome):
    client = PageClient()
    original = make_page_vm(client)
    candidate = make_page_vm(client)
    entered = asyncio.Event()
    release = asyncio.Event()
    task = None
    try:
        await original.setup()
        await candidate.setup()
        await original.select_catalog("federated")
        original.query.set_sql("SELECT 'prior context SQL'")
        await candidate.restore_source_editor(original.export_editor_snapshot())
        missing = TableRef(
            catalog_name="missing",
            database_name="missing",
            table_name="table",
            connection_name=client.connection_name,
            region=client.region,
        )
        if outcome == "success":
            missing = replace(missing, catalog_name="AwsDataCatalog", database_name="default")
        if outcome == "cancelled":

            async def gated_catalog(_table):
                entered.set()
                await release.wait()
                return False

            monkeypatch.setattr(candidate, "_ensure_catalog_loaded", gated_catalog)
        task = asyncio.create_task(candidate.open_table(missing, confirm=_accept_sql_replacement))
        if outcome == "cancelled":
            await asyncio.wait_for(entered.wait(), timeout=EVENT_TIMEOUT_SECONDS)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        elif outcome == "failure":
            with pytest.raises(ValueError, match="unavailable"):
                await task
        else:
            await task
        if outcome == "success":
            assert candidate.query.sql.startswith("SELECT * FROM")
            assert not candidate.export_editor_snapshot().context_selection_required
            assert candidate.query.execute_command.can_execute()
        else:
            assert candidate.query.sql == "SELECT 'prior context SQL'"
            assert candidate.export_editor_snapshot().context_selection_required
            assert not candidate.query.execute_command.can_execute()
            await candidate.query.execute()
        assert not client.start_calls
    finally:
        release.set()
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)
        await original.shutdown()
        await candidate.shutdown()
        original.dispose()
        candidate.dispose()


async def test_page_snapshot_round_trip_restores_query_results_and_selections_without_execution(
    tmp_path: Path,
) -> None:
    client = PageClient()
    store = ServiceSelectionStore()
    source = make_page_vm(client, selection_store=store)
    await source.setup()
    await source.select_view("history")
    await source.select_history_execution("history-primary")
    await source.select_view("query")
    source.query.set_sql("SELECT 'PAGE_SNAPSHOT_SQL_SECRET'")
    await source.query.execute()
    await source.select_view("results")
    snapshot = source.export_snapshot()
    assert source.query.execution_ref is not None
    execution_id = source.query.execution_ref.execution_id
    start_count = len(client.start_calls)
    result_call_count = len(client.result_calls)

    destination = make_page_vm(client, selection_store=store)
    await destination.setup()
    await destination.restore_snapshot(snapshot)

    assert destination.context == source.context
    assert destination.active_view == "results"
    assert destination.query.sql == "SELECT 'PAGE_SNAPSHOT_SQL_SECRET'"
    assert destination.query.execution_ref is not None
    assert destination.query.execution_ref.execution_id == execution_id
    assert destination.query.state is QueryState.SUCCEEDED
    assert destination.query.statistics == _STATS
    assert destination.results.execution_id == execution_id
    assert destination.results.columns == (_COLUMN,)
    assert destination.results.rows == (("1",),)
    assert destination.history.selected_execution_id == "history-primary"
    assert len(client.start_calls) == start_count
    assert len(client.result_calls) == result_call_count

    rendered = repr(snapshot)
    assert "PAGE_SNAPSHOT_SQL_SECRET" not in rendered
    assert execution_id not in rendered

    hostile = replace(
        snapshot,
        context=replace(snapshot.context, connection_name="other-profile"),
    )
    error_text, trace, crash = await _snapshot_failure_artifacts(
        destination,
        hostile,
        tmp_path / "crash",
    )
    assert error_text == "Athena snapshot does not match the active source"
    assert "PAGE_SNAPSHOT_SQL_SECRET" not in trace
    assert "PAGE_SNAPSHOT_SQL_SECRET" not in crash
    assert execution_id not in trace
    assert execution_id not in crash


@pytest.mark.asyncio
async def test_page_snapshot_restores_all_context_collection_limit_states() -> None:
    source = make_page_vm(PageClient())
    await source.setup()
    seed_token_pager(
        source._workgroup_pager,  # type: ignore[attr-defined]
        source.workgroups,
        None,
        limit_reached=True,
    )
    seed_token_pager(
        source._catalog_pager,  # type: ignore[attr-defined]
        source.catalogs,
        None,
        limit_reached=True,
    )
    seed_token_pager(
        source._database_pager,  # type: ignore[attr-defined]
        source.databases,
        None,
        limit_reached=True,
    )

    destination = make_page_vm(PageClient())
    await destination.setup()
    await destination.restore_snapshot(source.export_snapshot())

    assert destination.workgroup_limit_reached
    assert destination.catalog_limit_reached
    assert destination.database_limit_reached


@pytest.mark.asyncio
async def test_page_snapshot_rejects_forged_cross_component_state_without_leaking(
    tmp_path: Path,
) -> None:
    marker = "FORGED_SNAPSHOT_PAYLOAD_SECRET"

    class SensitiveCell:
        __hash__ = None

        def __repr__(self) -> str:
            return marker

    source = make_page_vm(PageClient())
    await source.setup()
    source.query.set_sql("SELECT 'VALID_SNAPSHOT_SQL_SECRET'")
    await source.query.execute()
    snapshot = source.export_snapshot()
    assert snapshot.query.execution_ref is not None

    foreign_ref = replace(
        snapshot.query.execution_ref,
        execution_id=marker,
        connection_name="other-profile",
    )
    foreign_results = replace(
        snapshot.query.results,
        execution_id=marker,
    )
    hostile_snapshots = (
        replace(snapshot, query=replace(snapshot.query, execution_ref=foreign_ref)),
        replace(snapshot, query=replace(snapshot.query, state=QueryState.RUNNING)),
        replace(snapshot, query=replace(snapshot.query, results=foreign_results)),
        replace(
            snapshot,
            query=replace(
                snapshot.query,
                results=replace(
                    snapshot.query.results,
                    rows=((marker, "too-wide"),),
                ),
            ),
        ),
        replace(
            snapshot,
            query=replace(
                snapshot.query,
                results=replace(
                    snapshot.query.results,
                    rows=((SensitiveCell(),),),  # type: ignore[arg-type]
                ),
            ),
        ),
        replace(
            snapshot,
            query=replace(
                snapshot.query,
                results=replace(
                    snapshot.query.results,
                    is_loading_more=True,
                ),
            ),
        ),
        replace(
            snapshot,
            query=replace(
                snapshot.query,
                execution_ref=None,
            ),
        ),
        replace(
            snapshot,
            query=replace(
                snapshot.query,
                results=object(),  # type: ignore[arg-type]
            ),
        ),
        replace(snapshot, loaded_views=(SensitiveCell(),)),  # type: ignore[arg-type]
        replace(snapshot, history=object()),  # type: ignore[arg-type]
        replace(snapshot, saved=object()),  # type: ignore[arg-type]
        replace(snapshot, saved_kind=SavedQueryKind.NAMED, saved_query_id=None),
        replace(snapshot, saved_kind=None, saved_query_id=marker),
    )

    for index, hostile in enumerate(hostile_snapshots):
        destination = make_page_vm(PageClient())
        await destination.setup()
        destination.query.set_sql("UNCHANGED_DESTINATION_SQL")
        before = (
            destination.context,
            destination.active_view,
            destination.query.sql,
            destination.query.execution_ref,
            destination.results.execution_id,
            destination.results.rows,
        )

        error_text, trace, crash = await _snapshot_failure_artifacts(
            destination,
            hostile,
            tmp_path / f"crash-{index}",
        )

        assert error_text == "Athena snapshot is invalid"
        assert (
            destination.context,
            destination.active_view,
            destination.query.sql,
            destination.query.execution_ref,
            destination.results.execution_id,
            destination.results.rows,
        ) == before
        for secret in (marker, "VALID_SNAPSHOT_SQL_SECRET"):
            assert secret not in trace
            assert secret not in crash


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "record_kind",
    [
        "context_workgroup",
        "history",
        "saved_named",
        "saved_prepared",
    ],
)
async def test_page_snapshot_rejects_recursively_malformed_exact_records_atomically(
    record_kind: str,
) -> None:
    client = PageClient()
    source = make_page_vm(client)
    await source.setup()
    await source.select_workgroup("analysts")
    await source.select_view("history")
    await source.select_history_execution("history-analysts")
    await source.select_view("saved")
    await source.select_named_query("named-1")
    snapshot = source.export_snapshot()

    if record_kind == "context_workgroup":
        bad_row = replace(snapshot.context_state.workgroups[-1], state=object())
        hostile = replace(
            snapshot,
            context_state=replace(
                snapshot.context_state,
                workgroups=(*snapshot.context_state.workgroups[:-1], bad_row),
            ),
        )
    elif record_kind == "history":
        bad_summary = replace(snapshot.history.items[0], state="SUCCEEDED")
        hostile = replace(
            snapshot,
            history=replace(
                snapshot.history,
                items=(bad_summary,),
                details=(replace(snapshot.history.details[0], summary=bad_summary),),
            ),
        )
    elif record_kind == "saved_named":
        bad_named = replace(snapshot.saved.named_query_details[0], description=object())
        bad_summary = replace(snapshot.saved.named_queries[0], description=object())
        hostile = replace(
            snapshot,
            saved=replace(
                snapshot.saved,
                named_queries=(bad_summary,),
                named_query_details=(bad_named,),
                selected_named_query=bad_named,
            ),
        )
    else:
        bad_prepared = replace(
            snapshot.saved.prepared_statements[0],
            last_modified_at=object(),
        )
        hostile = replace(
            snapshot,
            saved=replace(
                snapshot.saved,
                prepared_statements=(bad_prepared,),
            ),
        )

    store = ServiceSelectionStore()
    destination = make_page_vm(client, selection_store=store)
    await destination.setup()
    before = _page_restore_state(destination, store)
    calls_before = _provider_call_counts(client)

    with pytest.raises(ValueError, match=r"^Athena snapshot is invalid$"):
        await destination.restore_snapshot(hostile)

    assert _provider_call_counts(client) == calls_before
    assert _page_restore_state(destination, store) == before


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "record_kind",
    [
        "workgroup",
        "workgroup_detail",
        "catalog",
        "database",
        "history",
        "named_query",
        "prepared_statement",
    ],
)
async def test_different_context_staging_rejects_recursively_malformed_provider_records(
    record_kind: str,
) -> None:
    client = PageClient()
    source = make_page_vm(client)
    await source.setup()
    await source.select_workgroup("analysts")
    await source.select_view("history")
    await source.select_history_execution("history-analysts")
    await source.select_view("saved")
    await source.select_named_query("named-1")
    snapshot = source.export_snapshot()

    if record_kind == "workgroup":
        client.workgroups[1] = replace(client.workgroups[1], state=object())
    elif record_kind == "workgroup_detail":
        client.workgroup_details["analysts"] = replace(
            client.workgroup_details["analysts"],
            engine_version=object(),
        )
    elif record_kind == "catalog":
        client.catalogs["analysts"][0] = replace(
            client.catalogs["analysts"][0],
            catalog_type=object(),
        )
    elif record_kind == "database":
        client.database_row_override = DatabaseSummary(
            DatabaseRef(
                "AwsDataCatalog",
                "events",
                "analytics",
                "us-west-2",
            ),
            None,
            None,
            object(),
        )
    elif record_kind == "history":
        original_get = client.get_query_execution

        async def malformed_history(execution_id: str) -> QueryExecutionDetail:
            detail = await original_get(execution_id)
            return replace(
                detail,
                summary=replace(detail.summary, state="SUCCEEDED"),
            )

        client.get_query_execution = malformed_history  # type: ignore[method-assign]
    elif record_kind == "named_query":
        client.named = replace(client.named, description=object())
    else:
        client.prepared = replace(client.prepared, last_modified_at=object())

    store = ServiceSelectionStore()
    destination = make_page_vm(client, selection_store=store)
    await destination.setup()
    before = _page_restore_state(destination, store)

    with pytest.raises(ValueError, match=r"^Athena snapshot context is unavailable$"):
        await destination.restore_snapshot(snapshot)

    assert _page_restore_state(destination, store) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("missing_level", ["workgroup", "catalog", "database"])
async def test_page_snapshot_restore_preflights_context_without_any_mutation(
    missing_level: str,
) -> None:
    client = PageClient()
    source = make_page_vm(client)
    await source.setup()
    await source.select_workgroup("analysts")
    snapshot = source.export_snapshot()

    store = ServiceSelectionStore()
    destination = make_page_vm(client, selection_store=store)
    await destination.setup()
    destination.query.set_sql("UNCHANGED_DESTINATION_SQL")
    if missing_level == "workgroup":
        client.workgroups = [row for row in client.workgroups if row.name != "analysts"]
    elif missing_level == "catalog":
        client.catalogs["analysts"] = []
    else:
        client.databases[("analysts", "AwsDataCatalog")] = []
    before = _page_restore_state(destination, store)

    with pytest.raises(ValueError, match=r"^Athena snapshot context is unavailable$"):
        await destination.restore_snapshot(snapshot)

    assert _page_restore_state(destination, store) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["oversized", "duplicate"])
async def test_cross_context_preflight_rejects_unsafe_discovery_atomically(
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    from aws_tui.vm.athena import page_vm

    client = PageClient()
    source = make_page_vm(client)
    await source.setup()
    await source.select_workgroup("analysts")
    snapshot = source.export_snapshot()

    store = ServiceSelectionStore()
    destination = make_page_vm(client, selection_store=store)
    await destination.setup()
    before = _page_restore_state(destination, store)
    other = AthenaWorkgroupSummary("other", "ENABLED", None, None)

    async def unsafe_workgroups(
        *,
        start_token: str | None = None,
    ) -> tuple[list[AthenaWorkgroupSummary], str | None]:
        client.workgroup_calls.append(start_token)
        if start_token is None:
            if failure == "oversized":
                return [client.workgroups[0], other], "next"
            return [client.workgroups[0]], "next"
        if failure == "duplicate":
            return [client.workgroups[0], client.workgroups[1]], None
        return [client.workgroups[1]], None

    client.list_workgroups_page = unsafe_workgroups  # type: ignore[method-assign]
    if failure == "oversized":
        monkeypatch.setattr(page_vm, "_MAX_CONTEXT_ITEMS", 2, raising=False)

    with pytest.raises(ValueError, match=r"^Athena snapshot context is unavailable$"):
        await destination.restore_snapshot(snapshot)

    assert _page_restore_state(destination, store) == before


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error_attribute",
    [
        "workgroup_error",
        "workgroup_detail_error",
        "catalog_error",
        "database_error",
    ],
)
async def test_page_snapshot_preflight_provider_failures_are_atomic(
    error_attribute: str,
) -> None:
    client = PageClient()
    source = make_page_vm(client)
    await source.setup()
    await source.select_workgroup("analysts")
    snapshot = source.export_snapshot()

    store = ServiceSelectionStore()
    hub: MessageHub[Message] = MessageHub()
    destination = make_page_vm(client, selection_store=store, hub=hub)
    await destination.setup()
    destination.query.set_sql("UNCHANGED_DESTINATION_SQL")
    setattr(client, error_attribute, ProviderError("SNAPSHOT_PROVIDER_SECRET"))
    before = _page_restore_state(destination, store)
    messages: list[Message] = []
    subscription = hub.messages.subscribe(messages.append)

    try:
        with pytest.raises(ValueError, match=r"^Athena snapshot context is unavailable$"):
            await destination.restore_snapshot(snapshot)
    finally:
        subscription.dispose()

    assert _page_restore_state(destination, store) == before
    assert not any(isinstance(message, ServiceOperationFailedMessage) for message in messages)


@pytest.mark.asyncio
async def test_page_snapshot_preflight_reports_unexpected_context_failure() -> None:
    client = PageClient()
    source = make_page_vm(client)
    await source.setup()
    await source.select_workgroup("analysts")
    snapshot = source.export_snapshot()
    hub: MessageHub[Message] = MessageHub()
    destination = make_page_vm(client, hub=hub)
    await destination.setup()
    client.workgroup_error = RuntimeError(  # type: ignore[assignment]
        "Authorization: Bearer SNAPSHOT_CONTEXT_SECRET"
    )
    with (
        record_hub(hub) as messages,
        pytest.raises(ValueError, match=r"^Athena snapshot context is unavailable$"),
    ):
        await destination.restore_snapshot(snapshot)

    diagnostics = [
        message for message in messages if isinstance(message, ServiceOperationFailedMessage)
    ]
    assert len(diagnostics) == 1
    assert diagnostics[0].operation == "restore_snapshot_context"
    assert diagnostics[0].source == snapshot.context.connection_name
    assert diagnostics[0].region == snapshot.context.region
    assert diagnostics[0].safe_error == "Authorization: Bearer [REDACTED]"


@pytest.mark.asyncio
async def test_page_snapshot_preflight_forwards_staged_child_diagnostic() -> None:
    client = PageClient()
    source = make_page_vm(client)
    await source.setup()
    await source.select_workgroup("analysts")
    await source.select_view("history")
    snapshot = source.export_snapshot()
    hub: MessageHub[Message] = MessageHub()
    destination = make_page_vm(client, hub=hub)
    await destination.setup()
    client.history_error = RuntimeError(  # type: ignore[assignment]
        "Authorization: Bearer SNAPSHOT_CHILD_SECRET"
    )
    with (
        record_hub(hub) as messages,
        pytest.raises(ValueError, match=r"^Athena snapshot context is unavailable$"),
    ):
        await destination.restore_snapshot(snapshot)

    diagnostics = [
        message for message in messages if isinstance(message, ServiceOperationFailedMessage)
    ]
    assert len(diagnostics) == 1
    assert diagnostics[0].operation == "list_query_executions"
    assert diagnostics[0].source == snapshot.context.connection_name
    assert diagnostics[0].region == snapshot.context.region
    assert diagnostics[0].safe_error == "Authorization: Bearer [REDACTED]"


@pytest.mark.asyncio
async def test_same_context_snapshot_restore_is_fully_local() -> None:
    client = PageClient()
    store = ServiceSelectionStore()
    page = make_page_vm(client, selection_store=store)
    await page.setup()
    await page.select_workgroup("analysts")
    await page.select_view("history")
    await page.select_history_execution("history-analysts")
    await page.select_view("saved")
    await page.select_named_query("named-1")
    snapshot = page.export_snapshot()
    expected = _page_restore_state(page, store)
    page.query.set_sql("SELECT 'temporary'")
    await page.select_view("query")
    calls_before = _provider_call_counts(client)

    await page.restore_snapshot(snapshot)

    assert _provider_call_counts(client) == calls_before
    assert _page_restore_state(page, store) == expected


def _change_workgroup(client: PageClient, name: str, change: dict[str, str]) -> None:
    """Change a workgroup in AWS, in both the list and its own settings."""
    client.workgroups = [
        replace(row, **change) if row.name == name else row for row in client.workgroups
    ]
    summary = next(row for row in client.workgroups if row.name == name)
    client.workgroup_details[name] = replace(client.workgroup_details[name], summary=summary)


@pytest.mark.asyncio
@pytest.mark.parametrize("same_context", [True, False])
async def test_a_restore_keeps_the_workgroup_settings_that_are_current_now(
    same_context: bool,
) -> None:
    """A restore put back the settings saved with the snapshot over ones read a moment before.

    After a credential recovery the page could show an old output location or scan limit, or call
    a disabled workgroup enabled.
    """
    client = PageClient()
    source = make_page_vm(client)
    await source.setup()
    if not same_context:
        await source.select_workgroup("analysts")
    snapshot = source.export_snapshot()
    old = source.workgroup_detail
    assert old is not None

    read = client.get_workgroup

    async def changed(workgroup: str) -> AthenaWorkgroupDetail:
        detail = await read(workgroup)
        return replace(detail, output_location="s3://moved/results/")

    client.get_workgroup = changed  # type: ignore[method-assign]
    destination = make_page_vm(client)
    await destination.setup()
    assert (destination.context == snapshot.context) is same_context

    await destination.restore_snapshot(snapshot)

    assert destination.context == snapshot.context
    assert destination.workgroup_detail == replace(old, output_location="s3://moved/results/")


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [{"state": "DISABLED"}, {"description": "edited"}])
@pytest.mark.parametrize("same_context", [True, False])
async def test_a_restored_page_can_be_saved_again_after_its_workgroup_changed(
    same_context: bool, change: dict[str, str]
) -> None:
    """The saved list and the current settings disagreed, and no later snapshot was possible.

    Opening a table or the S3 results was then refused until the workgroups were refreshed.
    """
    client = PageClient()
    source = make_page_vm(client)
    await source.setup()
    if not same_context:
        await source.select_workgroup("analysts")
    snapshot = source.export_snapshot()
    name = snapshot.context.workgroup
    _change_workgroup(client, name, change)
    destination = make_page_vm(client)
    await destination.setup()
    assert (destination.context == snapshot.context) is same_context

    await destination.restore_snapshot(snapshot)

    detail = destination.workgroup_detail
    assert detail is not None
    assert detail.summary == next(row for row in client.workgroups if row.name == name)
    assert [row for row in destination.workgroups if row.name == name] == [detail.summary]
    assert destination.export_snapshot().context_state.workgroup_detail == detail


@pytest.mark.asyncio
async def test_a_workgroup_that_changed_after_it_was_listed_can_be_saved() -> None:
    """The settings are read after the list, so the two can disagree without any restore."""
    client = PageClient()
    page = make_page_vm(client)
    await page.setup()
    _change_workgroup(client, "analysts", {"description": "edited"})

    await page.select_workgroup("analysts")

    state = page.export_snapshot().context_state
    assert state.workgroup_detail.summary.description == "edited"
    assert [row.name for row in state.workgroups] == [row.name for row in client.workgroups]
    assert state.workgroup_detail.summary in state.workgroups


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "state"),
    [
        (AuthRequiredError("expired"), PaneState.AUTH_REQUIRED),
        (PermissionDeniedError("denied"), PaneState.FORBIDDEN),
        (ProviderUnreachableError("transport"), PaneState.UNREACHABLE),
        (ProviderError("outage"), PaneState.ERROR),
    ],
    ids=["auth", "forbidden", "unreachable", "error"],
)
async def test_same_context_restore_keeps_a_failed_workgroup_detail_refresh(
    error: ProviderError, state: PaneState
) -> None:
    """The restore put the saved workgroup settings back as current after AWS refused them.

    The page then allowed queries with settings that the last read could not confirm.
    """
    client = PageClient()
    page = make_page_vm(client)
    try:
        await page.setup()
        page.query.set_sql("SELECT 1")
        snapshot = page.export_snapshot()
        client.workgroup_detail_error = error
        await page.refresh_query_context()
        assert page.workgroup_detail_state is state
        error_text = page.workgroup_detail_error_text
        assert error_text is not None

        await page.restore_snapshot(snapshot)

        assert page.context == snapshot.context
        assert page.workgroup_detail is None
        assert page.workgroup_detail_state is state
        assert page.workgroup_detail_error_text == error_text
        assert not page.query.execute_command.can_execute()

        client.workgroup_detail_error = None
        await page.refresh_query_context()
        assert page.workgroup_detail_state is PaneState.IDLE
        assert page.query.execute_command.can_execute()
    finally:
        await page.shutdown()


@pytest.mark.asyncio
async def test_same_context_snapshot_restores_after_failed_context_refresh_without_calls() -> None:
    client = PageClient()
    store = ServiceSelectionStore()
    page = make_page_vm(client, selection_store=store)
    await page.setup()
    await page.select_workgroup("analysts")
    await page.select_view("history")
    await page.select_history_execution("history-analysts")
    snapshot = page.export_snapshot()
    expected = _page_restore_state(page, store)

    client.workgroup_error = ProviderError("provider outage")
    await page.refresh_workgroups()
    assert page.workgroups == ()
    assert page.workgroups_state is PaneState.ERROR
    calls_before = _provider_call_counts(client)

    await page.restore_snapshot(snapshot)

    assert _provider_call_counts(client) == calls_before
    assert _page_restore_state(page, store) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("reuse", [False, True])
async def test_snapshot_publication_is_coherent_and_isolates_all_observer_failures(
    caplog: pytest.LogCaptureFixture,
    reuse: bool,
) -> None:
    client = PageClient()
    source_store = ServiceSelectionStore()
    source = make_page_vm(client, selection_store=source_store)
    await source.setup()
    await source.select_workgroup("analysts")
    await source.select_view("history")
    await source.select_history_execution("history-analysts")
    await source.select_view("saved")
    await source.select_named_query("named-1")
    snapshot = source.export_snapshot()
    expected = _page_restore_state(source, source_store)

    destination_store = ServiceSelectionStore()
    destination = make_page_vm(client, selection_store=destination_store)
    await destination.setup()
    if reuse:
        destination.query.set_reuse_options(enabled=True, max_age_minutes=42)
    destination.query.set_sql("UNCHANGED_DESTINATION_SQL")
    observed: dict[str, list[bool]] = {
        "page": [],
        "query": [],
        "results": [],
        "history": [],
        "saved": [],
    }
    subscriptions = []

    marker = "OBSERVER_PAYLOAD_SECRET"

    def raising_observer(_: str) -> None:
        raise RuntimeError(marker)

    def coherence_observer(owner: str) -> object:
        return lambda _: observed[owner].append(
            _page_restore_state(destination, destination_store) == expected
        )

    for owner, vm in (
        ("page", destination),
        ("query", destination.query),
        ("results", destination.results),
        ("history", destination.history),
        ("saved", destination.saved),
    ):
        subscriptions.append(vm.on_property_changed.subscribe(raising_observer))
        subscriptions.append(vm.on_property_changed.subscribe(coherence_observer(owner)))

    try:
        await destination.restore_snapshot(snapshot)
    finally:
        for subscription in subscriptions:
            subscription.dispose()

    assert _page_restore_state(destination, destination_store) == expected
    assert all(values and all(values) for values in observed.values())
    assert marker not in caplog.text


@pytest.mark.asyncio
async def test_snapshot_shared_hub_notification_is_value_free_and_bounded(
    caplog: pytest.LogCaptureFixture,
) -> None:
    client = PageClient()
    source = make_page_vm(client)
    await source.setup()
    await source.select_workgroup("analysts")
    await source.select_view("history")
    snapshot = source.export_snapshot()

    hub: MessageHub[Message] = MessageHub()
    destination = make_page_vm(client, hub=hub)
    await destination.setup()
    marker = "HOSTILE_SHARED_HUB_OBSERVER_MARKER"
    delivered: list[Message] = []

    def fail(_: Message) -> None:
        raise RuntimeError(marker)

    failing = hub.messages.subscribe(fail)
    remaining = hub.messages.subscribe(delivered.append)
    caplog.clear()
    try:
        await destination.restore_snapshot(snapshot)
    finally:
        failing.dispose()
        remaining.dispose()

    assert destination.export_snapshot() == snapshot
    assert 1 <= len(delivered) <= 64
    assert marker not in caplog.text
    assert all(record.exc_info is None for record in caplog.records)


def test_page_disposal_completes_with_throwing_terminal_observers(
    caplog: pytest.LogCaptureFixture,
) -> None:
    page = make_page_vm(PageClient())
    marker = "HOSTILE_DISPOSAL_OBSERVER_MARKER"
    completed: list[str] = []

    def fail() -> None:
        raise RuntimeError(marker)

    for name, vm in (
        ("page", page),
        ("query", page.query),
        ("results", page.results),
        ("history", page.history),
        ("saved", page.saved),
        ("exports", page.exports),
        ("completion", page.completion),
        ("authoring", page.authoring),
    ):
        vm.on_property_changed.subscribe(on_completed=fail)
        vm.on_property_changed.subscribe(on_completed=lambda owner=name: completed.append(owner))

    page.dispose()

    # Collaborators go first, newest first, before the page members they read.
    assert completed[:3] == ["exports", "completion", "authoring"]
    assert completed[3:] == ["saved", "history", "results", "query", "page"]
    assert all(
        vm.status is ConstructionStatus.DISPOSED
        for vm in (
            page,
            page.query,
            page.results,
            page.history,
            page.saved,
            page.authoring,
            page.completion,
            page.exports,
        )
    )
    assert marker not in caplog.text


@pytest.mark.asyncio
async def test_page_closed_admission_refuses_open_complete_and_prepare(tmp_path) -> None:
    page = make_page_vm(PageClient())
    path = tmp_path / "query.sql"
    path.write_text("SELECT 2")

    async def confirm(_message: str) -> bool:
        return True

    page.close_input_admission()

    assert not await page.authoring.open_sql(path, confirm=confirm)
    assert await page.completion.complete(0) is None
    assert await page.exports.prepare(scope="loaded", format="csv", path=tmp_path / "r") is None


@pytest.mark.asyncio
async def test_history_restore_cancellation_is_atomic() -> None:
    client = PageClient()
    source = make_page_vm(client)
    await source.setup()
    await source.select_workgroup("analysts")
    await source.select_view("history")
    await source.select_history_execution("history-analysts")
    snapshot = source.export_snapshot()

    store = ServiceSelectionStore()
    destination = make_page_vm(client, selection_store=store)
    await destination.setup()
    before = _page_restore_state(destination, store)
    client.block_history_for = "analysts"
    restoring = asyncio.create_task(destination.restore_snapshot(snapshot))
    await client.history_started.wait()

    restoring.cancel()
    with pytest.raises(asyncio.CancelledError):
        await restoring

    assert _page_restore_state(destination, store) == before


@pytest.mark.asyncio
async def test_history_restore_provider_failure_is_atomic() -> None:
    client = PageClient()
    source = make_page_vm(client)
    await source.setup()
    await source.select_workgroup("analysts")
    await source.select_view("history")
    await source.select_history_execution("history-analysts")
    snapshot = source.export_snapshot()

    store = ServiceSelectionStore()
    destination = make_page_vm(client, selection_store=store)
    await destination.setup()
    before = _page_restore_state(destination, store)
    client.history_error = ProviderError("HISTORY_RESTORE_SECRET")

    with pytest.raises(ValueError, match=r"^Athena snapshot context is unavailable$"):
        await destination.restore_snapshot(snapshot)

    assert _page_restore_state(destination, store) == before


@pytest.mark.asyncio
async def test_query_becoming_active_rejects_snapshot_restore_atomically() -> None:
    client = PageClient()
    source = make_page_vm(client)
    await source.setup()
    await source.select_workgroup("analysts")
    await source.select_view("history")
    await source.select_history_execution("history-analysts")
    snapshot = source.export_snapshot()

    store = ServiceSelectionStore()
    destination = make_page_vm(client, selection_store=store)
    await destination.setup()
    client.block_history_for = "analysts"
    restoring = asyncio.create_task(destination.restore_snapshot(snapshot))
    await client.history_started.wait()
    client.block_results = True
    destination.query.set_sql("SELECT 1")
    execution = asyncio.create_task(destination.query.execute())
    await client.results_started.wait()
    before = _page_restore_state(destination, store)
    client.release_history.set()
    try:
        with pytest.raises(ValueError, match=r"^Athena snapshot restore is unavailable$"):
            await restoring
        assert _page_restore_state(destination, store) == before
    finally:
        client.release_results.set()
        await execution


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["cancel", "provider"])
async def test_saved_restore_failure_is_atomic(failure: str) -> None:
    client = PageClient()
    source = make_page_vm(client)
    await source.setup()
    await source.select_workgroup("analysts")
    await source.select_view("saved")
    await source.select_prepared_statement("prepared-1")
    snapshot = source.export_snapshot()

    store = ServiceSelectionStore()
    destination = make_page_vm(client, selection_store=store)
    await destination.setup()
    before = _page_restore_state(destination, store)
    if failure == "cancel":
        client.block_prepared_detail = True
    else:
        client.prepared_detail_error = ProviderError("SAVED_RESTORE_SECRET")
    client.prepared_detail_started.clear()
    restoring = asyncio.create_task(destination.restore_snapshot(snapshot))
    await client.prepared_detail_started.wait()

    if failure == "cancel":
        restoring.cancel()
        with pytest.raises(asyncio.CancelledError):
            await restoring
    else:
        with pytest.raises(ValueError, match=r"^Athena snapshot context is unavailable$"):
            await restoring

    assert _page_restore_state(destination, store) == before


@pytest.mark.asyncio
async def test_page_snapshot_rejection_is_value_free_for_arbitrary_and_exact_payloads(
    tmp_path: Path,
) -> None:
    marker = "PAGE_SNAPSHOT_PAYLOAD_SECRET"

    class HostileSnapshot:
        def __repr__(self) -> str:
            return marker

    page = make_page_vm(PageClient())
    await page.setup()
    exact = replace(page.export_snapshot(), active_view=marker)  # type: ignore[arg-type]
    assert repr(exact) == "AthenaPageSnapshot()"

    for index, payload in enumerate((HostileSnapshot(), exact)):
        destination = make_page_vm(PageClient())
        await destination.setup()
        error_text, trace, crash = await _snapshot_failure_artifacts(
            destination,
            payload,
            tmp_path / f"crash-{index}",
        )

        assert error_text == "Athena snapshot is invalid"
        assert marker not in trace
        assert marker not in crash


@pytest.mark.asyncio
async def test_page_snapshot_restores_context_from_later_discovery_pages() -> None:
    class PagedContextClient(PageClient):
        def __init__(self) -> None:
            super().__init__()
            self.catalogs["analysts"] = [
                AthenaCatalogSummary("federated", "LAMBDA", None),
                AthenaCatalogSummary("AwsDataCatalog", "LAMBDA", None),
            ]
            self.databases[("analysts", "federated")] = ["remote"]
            self.databases[("analysts", "AwsDataCatalog")] = ["staging", "events"]

        async def list_workgroups_page(
            self,
            *,
            start_token: str | None = None,
        ) -> tuple[list[AthenaWorkgroupSummary], str | None]:
            self.workgroup_calls.append(start_token)
            if start_token is None:
                return [self.workgroups[0]], "workgroups-next"
            return [self.workgroups[1]], None

        async def list_catalogs_page(
            self,
            *,
            workgroup: str | None = None,
            start_token: str | None = None,
        ) -> tuple[list[AthenaCatalogSummary], str | None]:
            assert workgroup is not None
            self.catalog_calls.append((workgroup, start_token))
            rows = self.catalogs[workgroup]
            if workgroup != "analysts":
                return list(rows), None
            if start_token is None:
                return [rows[0]], "catalogs-next"
            return [rows[1]], None

        async def list_databases_page(
            self,
            catalog: str,
            *,
            workgroup: str | None = None,
            start_token: str | None = None,
        ) -> tuple[list[DatabaseSummary], str | None]:
            assert workgroup is not None
            self.database_calls.append((workgroup, catalog, start_token))
            names = self.databases[(workgroup, catalog)]
            if (workgroup, catalog) != ("analysts", "AwsDataCatalog"):
                selected_names = names
                token = None
            elif start_token is None:
                selected_names = names[:1]
                token = "databases-next"
            else:
                selected_names = names[1:]
                token = None
            return [
                DatabaseSummary(
                    DatabaseRef(
                        catalog,
                        name,
                        self.connection_name,
                        self.region,
                    ),
                    None,
                    None,
                    None,
                )
                for name in selected_names
            ], token

    client = PagedContextClient()
    store = ServiceSelectionStore()
    source = make_page_vm(client, selection_store=store)
    await source.setup()
    await source.load_more_workgroups()
    await source.select_workgroup("analysts")
    await source.load_more_catalogs()
    await source.select_catalog("AwsDataCatalog")
    await source.load_more_databases()
    await source.select_database("events")
    await source.select_view("history")
    await source.select_view("saved")
    for pager, items in (
        (source._workgroup_pager, source.workgroups),  # type: ignore[attr-defined]
        (source._catalog_pager, source.catalogs),  # type: ignore[attr-defined]
        (source._database_pager, source.databases),  # type: ignore[attr-defined]
        (source.history._pager, source.history.items),  # type: ignore[attr-defined]
        (source.saved._named_pager, source.saved.named_queries),  # type: ignore[attr-defined]
        (source.saved._prepared_pager, source.saved.prepared_statements),  # type: ignore[attr-defined]
    ):
        seed_token_pager(pager, items, None, limit_reached=True)
    snapshot = source.export_snapshot()
    assert source.context == QueryContext(
        "analytics",
        "us-west-2",
        "analysts",
        "AwsDataCatalog",
        "events",
    )

    # Setup restores a remembered workgroup from a later page, so remember another one:
    # the snapshot must then move the destination to the source's context.
    store.set(SelectionScope("athena", "analytics", "us-west-2"), "workgroup", "primary")
    destination = make_page_vm(client, selection_store=store)
    await destination.setup()
    assert destination.context.workgroup == "primary"

    await destination.restore_snapshot(snapshot)

    assert destination.context == source.context
    assert destination.query.context == source.context
    assert destination.export_snapshot() == snapshot


@pytest.mark.asyncio
async def test_open_saved_query_copies_sql_without_execution() -> None:
    client = PageClient()
    store = ServiceSelectionStore()
    scope = SelectionScope("athena", "analytics", "us-west-2")
    store.set(scope, "workgroup", "analysts")
    store.set(scope, "active_view", "saved")
    page = make_page_vm(client, selection_store=store)
    await page.setup()
    await page.saved.select_named_query("named-1")

    await page.open_saved_in_editor()

    assert page.active_view == "query"
    assert page.query.sql == "SELECT count(*) FROM events"
    assert client.start_calls == []
    assert "SELECT count(*) FROM events" not in repr(page)


@pytest.mark.asyncio
async def test_selection_restore_is_validated_and_scoped_by_connection_region() -> None:
    store = ServiceSelectionStore()
    scope = SelectionScope("athena", "analytics", "us-west-2")
    store.set(scope, "workgroup", "analysts")
    store.set(scope, "catalog", "deleted")
    store.set(scope, "database", "deleted")
    first = make_page_vm(PageClient(), selection_store=store)

    await first.setup()

    assert first.context.workgroup == "analysts"
    assert first.context.catalog == "AwsDataCatalog"
    assert first.context.database == "events"
    assert store.get(scope, "catalog") == "AwsDataCatalog"
    assert store.get(scope, "database") == "events"

    other = PageClient(connection_name="analytics", region="us-east-1")
    second = make_page_vm(other, selection_store=store)
    await second.setup()

    assert second.context.workgroup == "primary"
    assert store.get(SelectionScope("athena", "analytics", "us-east-1"), "workgroup") == ("primary")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("level", "state_attribute", "has_more_attribute"),
    [
        ("workgroup", "workgroups_state", "has_more_workgroups"),
        ("catalog", "catalogs_state", "has_more_catalogs"),
        ("database", "databases_state", "has_more_databases"),
    ],
)
@pytest.mark.parametrize(
    ("error", "expected_state"),
    [
        (PermissionDeniedError("denied"), PaneState.FORBIDDEN),
        (ThrottledError("throttled"), PaneState.ERROR),
        (ProviderUnreachableError("transport"), PaneState.UNREACHABLE),
        (ProviderError("request failed"), PaneState.ERROR),
    ],
)
async def test_transient_context_errors_preserve_all_persisted_selections(
    level: str,
    state_attribute: str,
    has_more_attribute: str,
    error: ProviderError,
    expected_state: PaneState,
) -> None:
    client = PageClient()
    setattr(client, f"{level}_error", error)
    store = ServiceSelectionStore()
    scope = SelectionScope("athena", "analytics", "us-west-2")
    expected = {
        "workgroup": "analysts",
        "catalog": "AwsDataCatalog",
        "database": "events",
    }
    for key, value in expected.items():
        store.set(scope, key, value)
    page = make_page_vm(client, selection_store=store)

    await page.setup()

    assert getattr(page, state_attribute) is expected_state
    assert not getattr(page, has_more_attribute)
    assert {key: store.get(scope, key) for key in expected} == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("empty_level", ["workgroup", "catalog", "database"])
async def test_successful_empty_context_page_clears_only_confirmed_absence(
    empty_level: str,
) -> None:
    client = PageClient()
    if empty_level == "workgroup":
        client.workgroups = []
    elif empty_level == "catalog":
        client.catalogs["analysts"] = []
    else:
        client.databases[("analysts", "AwsDataCatalog")] = []
    store = ServiceSelectionStore()
    scope = SelectionScope("athena", "analytics", "us-west-2")
    for key, value in (
        ("workgroup", "analysts"),
        ("catalog", "AwsDataCatalog"),
        ("database", "events"),
    ):
        store.set(scope, key, value)
    page = make_page_vm(client, selection_store=store)

    await page.setup()

    if empty_level == "workgroup":
        assert store.get(scope, "workgroup") is None
        assert store.get(scope, "catalog") is None
        assert store.get(scope, "database") is None
    elif empty_level == "catalog":
        assert store.get(scope, "workgroup") == "analysts"
        assert store.get(scope, "catalog") is None
        assert store.get(scope, "database") is None
    else:
        assert store.get(scope, "workgroup") == "analysts"
        assert store.get(scope, "catalog") == "AwsDataCatalog"
        assert store.get(scope, "database") is None


class _OneRowPageClient(PageClient):
    """Lists one context row per page, so a remembered choice can sit on a later page."""

    def __init__(self) -> None:
        super().__init__()
        self.catalogs["analysts"].append(AthenaCatalogSummary("federated", "LAMBDA", None))
        self.databases[("analysts", "federated")] = ["raw", "curated"]
        self.failing_token: str | None = None

    def _page(self, rows: list, start_token: str | None) -> tuple[list, str | None]:
        if start_token is not None and start_token == self.failing_token:
            raise ProviderError("listing failed")
        index = int(start_token or 0)
        return rows[index : index + 1], (str(index + 1) if index + 1 < len(rows) else None)

    async def list_workgroups_page(self, *, start_token=None):  # type: ignore[no-untyped-def]
        self.workgroup_calls.append(start_token)
        return self._page(list(self.workgroups), start_token)

    async def list_catalogs_page(self, *, workgroup=None, start_token=None):  # type: ignore[no-untyped-def]
        assert workgroup is not None
        self.catalog_calls.append((workgroup, start_token))
        return self._page(list(self.catalogs[workgroup]), start_token)

    async def list_databases_page(self, catalog, *, workgroup=None, start_token=None):  # type: ignore[no-untyped-def]
        rows, _ = await super().list_databases_page(
            catalog, workgroup=workgroup, start_token=start_token
        )
        return self._page(rows, start_token)


@pytest.mark.asyncio
async def test_remembered_context_on_a_later_page_is_restored_and_kept() -> None:
    """A remembered workgroup, catalog or database past the first page was treated as removed.

    The first row was selected and the remembered choice overwritten.
    """
    client = _OneRowPageClient()
    store = ServiceSelectionStore()
    scope = SelectionScope("athena", "analytics", "us-west-2")
    expected = {"workgroup": "analysts", "catalog": "federated", "database": "curated"}
    for key, value in expected.items():
        store.set(scope, key, value)
    page = make_page_vm(client, selection_store=store)

    await page.setup()

    assert (page.context.workgroup, page.context.catalog, page.context.database) == (
        "analysts",
        "federated",
        "curated",
    )
    assert {key: store.get(scope, key) for key in expected} == expected


@pytest.mark.asyncio
async def test_a_failed_later_context_page_keeps_the_remembered_workgroup() -> None:
    client = _OneRowPageClient()
    client.failing_token = "1"
    store = ServiceSelectionStore()
    scope = SelectionScope("athena", "analytics", "us-west-2")
    store.set(scope, "workgroup", "analysts")
    page = make_page_vm(client, selection_store=store)

    await page.setup()

    assert page.context.workgroup == ""
    assert page.workgroups_error_text is not None
    assert store.get(scope, "workgroup") == "analysts"


@pytest.mark.asyncio
async def test_a_remembered_workgroup_absent_from_every_page_falls_back() -> None:
    client = _OneRowPageClient()
    store = ServiceSelectionStore()
    scope = SelectionScope("athena", "analytics", "us-west-2")
    store.set(scope, "workgroup", "deleted")
    page = make_page_vm(client, selection_store=store)

    await page.setup()

    assert page.context.workgroup == "primary"
    assert store.get(scope, "workgroup") == "primary"
    assert client.workgroup_calls == [None, "1"]


@pytest.mark.asyncio
async def test_a_remembered_database_beyond_the_discovery_bound_falls_back_to_the_first_row() -> (
    None
):
    """Discovery that stops at its page bound cannot confirm the remembered database.

    It must still leave a usable context: the first row, as before discovery existed,
    instead of a catalog with no database and no message.
    """
    client = _OneRowPageClient()
    client.databases[("analysts", "federated")] = [f"db{index:03d}" for index in range(100)]
    store = ServiceSelectionStore()
    scope = SelectionScope("athena", "analytics", "us-west-2")
    for key, value in {"workgroup": "analysts", "catalog": "federated", "database": "gone"}.items():
        store.set(scope, key, value)
    page = make_page_vm(client, selection_store=store)

    await page.setup()

    assert (page.context.workgroup, page.context.catalog, page.context.database) == (
        "analysts",
        "federated",
        "db000",
    )


@pytest.mark.asyncio
async def test_a_user_catalog_switch_reads_only_the_first_database_page() -> None:
    """A switch the user makes picks from what is loaded; it does not page for a stale choice."""
    client = _OneRowPageClient()
    client.databases[("analysts", "federated")] = [f"db{index:03d}" for index in range(10)]
    store = ServiceSelectionStore()
    scope = SelectionScope("athena", "analytics", "us-west-2")
    for key, value in {"workgroup": "analysts", "catalog": "AwsDataCatalog"}.items():
        store.set(scope, key, value)
    page = make_page_vm(client, selection_store=store)
    await page.setup()
    store.set(scope, "database", "db009")
    await page.load_more_catalogs()
    client.database_calls.clear()

    await page.select_catalog("federated")

    assert client.database_calls == [("analysts", "federated", None)]


@pytest.mark.asyncio
async def test_a_user_workgroup_switch_reads_only_the_first_catalog_page() -> None:
    client = _OneRowPageClient()
    store = ServiceSelectionStore()
    scope = SelectionScope("athena", "analytics", "us-west-2")
    page = make_page_vm(client, selection_store=store)
    await page.setup()
    await page.load_more_workgroups()
    store.set(scope, "catalog", "federated")
    client.catalog_calls.clear()

    await page.select_workgroup("analysts")

    assert client.catalog_calls == [("analysts", None)]
    assert page.context.catalog == "AwsDataCatalog"


@pytest.mark.asyncio
async def test_a_refresh_fallback_for_a_removed_workgroup_reads_one_catalog_page() -> None:
    client = _OneRowPageClient()
    page = make_page_vm(client)
    await page.setup()
    assert page.context.catalog == "AwsDataCatalog"
    client.catalogs["analysts"] = [
        AthenaCatalogSummary("federated", "LAMBDA", None),
        AthenaCatalogSummary("AwsDataCatalog", "LAMBDA", None),
    ]
    client.workgroups = [client.workgroups[1]]
    client.catalog_calls.clear()

    await page.refresh_query_context()

    assert client.catalog_calls == [("analysts", None)]
    assert (page.context.workgroup, page.context.catalog) == ("analysts", "federated")


@pytest.mark.asyncio
async def test_a_refresh_fallback_for_a_removed_catalog_reads_one_database_page() -> None:
    client = _OneRowPageClient()
    page = make_page_vm(client)
    await page.setup()
    assert page.context.database == "default"
    client.catalogs["primary"] = [AthenaCatalogSummary("federated", "LAMBDA", None)]
    client.databases[("primary", "federated")] = ["remote", "default"]
    client.database_calls.clear()

    await page.refresh_query_context()

    assert client.database_calls == [("primary", "federated", None)]
    assert (page.context.catalog, page.context.database) == ("federated", "remote")


@pytest.mark.asyncio
async def test_workgroup_change_cannot_publish_a_late_catalog_page() -> None:
    client = PageClient()
    page = make_page_vm(client)
    await page.setup()
    client.block_catalog_for = "analysts"

    old_change = asyncio.create_task(page.select_workgroup("analysts"))
    await client.catalog_started.wait()
    client.block_catalog_for = None
    await page.select_workgroup("primary")
    client.release_catalog.set()
    await old_change

    assert page.context.workgroup == "primary"
    assert tuple(catalog.name for catalog in page.catalogs) == (
        "AwsDataCatalog",
        "federated",
    )
    assert page.context.database == "default"


@pytest.mark.asyncio
async def test_context_load_more_exposes_busy_state_without_reloading_page_one() -> None:
    client = PageClient()
    page = make_page_vm(client)
    await page.setup()
    seed_token_pager(
        page._catalog_pager,  # type: ignore[attr-defined]
        page.catalogs,
        "catalog-next",
    )
    client.block_catalog_for = "primary"

    loading = asyncio.create_task(page.load_more_catalogs())
    await client.catalog_started.wait()

    assert page.is_loading_more_catalogs
    assert client.catalog_calls[-1] == ("primary", "catalog-next")
    assert client.catalog_calls.count(("primary", None)) == 1

    client.release_catalog.set()
    await loading

    assert not page.is_loading_more_catalogs


def test_retired_context_worker_cannot_clear_current_busy_state() -> None:
    page = make_page_vm(PageClient())
    old_worker = page._catalog_list.worker  # type: ignore[attr-defined]
    page._begin_loading_more("catalogs", old_worker)  # type: ignore[attr-defined]

    page._catalog_list.generation += 1  # type: ignore[attr-defined]
    page._replace_catalog_worker("primary")  # type: ignore[attr-defined]
    current_worker = page._catalog_list.worker  # type: ignore[attr-defined]
    page._begin_loading_more("catalogs", current_worker)  # type: ignore[attr-defined]
    page._finish_loading_more("catalogs", old_worker)  # type: ignore[attr-defined]

    assert page.is_loading_more_catalogs
    page._finish_loading_more("catalogs", current_worker)  # type: ignore[attr-defined]
    assert not page.is_loading_more_catalogs
    page.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error_attribute", "loader_name", "pager_attribute", "state_attribute", "text_attribute"),
    [
        (
            "workgroup_error",
            "load_more_workgroups",
            "_workgroup_pager",
            "workgroups_state",
            "workgroups_error_text",
        ),
        (
            "catalog_error",
            "load_more_catalogs",
            "_catalog_pager",
            "catalogs_state",
            "catalogs_error_text",
        ),
        (
            "database_error",
            "load_more_databases",
            "_database_pager",
            "databases_state",
            "databases_error_text",
        ),
    ],
)
async def test_context_load_more_retry_clears_stale_error(
    error_attribute: str,
    loader_name: str,
    pager_attribute: str,
    state_attribute: str,
    text_attribute: str,
) -> None:
    client = PageClient()
    page = make_page_vm(client)
    await page.setup()
    getattr(page, pager_attribute)._current_token = "retry-token"  # type: ignore[attr-defined]
    setattr(client, error_attribute, ProviderError("temporary failure"))

    await getattr(page, loader_name)()

    assert getattr(page, state_attribute) is PaneState.ERROR
    assert getattr(page, text_attribute) == "Athena context request failed"

    setattr(client, error_attribute, None)
    await getattr(page, loader_name)()

    assert getattr(page, state_attribute) is PaneState.IDLE
    assert getattr(page, text_attribute) is None


@pytest.mark.asyncio
async def test_context_change_during_history_result_load_cannot_switch_to_results() -> None:
    client = PageClient()
    client.block_results = True
    client.ignore_results_cancellation = True
    store = ServiceSelectionStore()
    scope = SelectionScope("athena", "analytics", "us-west-2")
    page = make_page_vm(client, selection_store=store)
    await page.setup()
    await page.select_view("history")
    assert page.history.selected_execution_id == "history-primary"

    opening = asyncio.create_task(page.open_history_results())
    await client.results_started.wait()
    await page.select_workgroup("analysts")
    try:
        await asyncio.wait_for(client.results_cancelled.wait(), timeout=EVENT_TIMEOUT_SECONDS)
    finally:
        client.release_results.set()
        await opening

    assert page.context.workgroup == "analysts"
    assert page.active_view == "history"
    assert store.get(scope, "active_view") == "history"
    assert page.results.rows == ()


@pytest.mark.asyncio
async def test_superseded_history_result_load_cannot_switch_to_results() -> None:
    """results.load returns normally when a reset supersedes it; the page then
    switched to an empty results view."""
    client = PageClient()
    client.block_results = True
    page = make_page_vm(client)
    await page.setup()
    await page.select_view("history")

    opening = asyncio.create_task(page.open_history_results())
    await client.results_started.wait()
    page.results.clear()
    client.release_results.set()
    await opening

    assert page.active_view == "history"


@pytest.mark.asyncio
async def test_a_second_context_load_more_keeps_the_first_one_busy() -> None:
    client = PageClient()
    page = make_page_vm(client)
    await page.setup()
    page._workgroup_pager._current_token = "next"  # type: ignore[attr-defined]
    started, release = asyncio.Event(), asyncio.Event()

    async def slow_page(*, start_token: str | None = None):
        started.set()
        await release.wait()
        return [], None

    client.list_workgroups_page = slow_page  # type: ignore[method-assign]
    first = asyncio.create_task(page.load_more_workgroups())
    await started.wait()
    assert page.is_loading_more_workgroups

    await page.load_more_workgroups()

    assert page.is_loading_more_workgroups
    release.set()
    await first
    assert not page.is_loading_more_workgroups


@pytest.mark.asyncio
async def test_cancelled_history_result_load_cannot_switch_to_results() -> None:
    client = PageClient()
    client.block_results = True
    client.ignore_results_cancellation = True
    store = ServiceSelectionStore()
    scope = SelectionScope("athena", "analytics", "us-west-2")
    page = make_page_vm(client, selection_store=store)
    await page.setup()
    await page.select_view("history")

    opening = asyncio.create_task(page.open_history_results())
    await client.results_started.wait()
    opening.cancel()
    try:
        await asyncio.wait_for(client.results_cancelled.wait(), timeout=EVENT_TIMEOUT_SECONDS)
    finally:
        client.release_results.set()
        await asyncio.gather(opening, return_exceptions=True)

    assert page.active_view == "history"
    assert store.get(scope, "active_view") == "history"


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal_state", ["dispose", "shutdown"])
async def test_late_prepared_selection_after_page_termination_preserves_page_and_saved_state(
    terminal_state: str,
) -> None:
    client = PageClient()
    client.block_prepared_detail = True
    client.ignore_prepared_detail_cancellation = True
    store = ServiceSelectionStore()
    scope = SelectionScope("athena", "analytics", "us-west-2")
    page = make_page_vm(client, selection_store=store)
    await page.setup()
    await page.select_workgroup("analysts")
    await page.select_view("saved")
    store.set(scope, "saved_query_id", "before-termination")

    selection = asyncio.create_task(page.select_prepared_statement("prepared-1"))
    await client.prepared_detail_started.wait()
    if terminal_state == "dispose":
        page.dispose()
        terminal = None
    else:
        terminal = asyncio.create_task(page.shutdown())
    try:
        await asyncio.wait_for(
            client.prepared_detail_cancelled.wait(), timeout=EVENT_TIMEOUT_SECONDS
        )
        snapshot = (
            page.context,
            page.active_view,
            page.query.context,
            page.saved.selected_query_id,
            page.saved.selected_prepared_statement,
            page.saved.detail_state,
            page.saved.detail_error_text,
            store.get(scope, "saved_query_id"),
        )
    finally:
        client.release_prepared_detail.set()
        await asyncio.gather(
            selection,
            *(task for task in (terminal,) if task is not None),
        )

    assert client.prepared_detail_cancelled.is_set()
    assert (
        page.context,
        page.active_view,
        page.query.context,
        page.saved.selected_query_id,
        page.saved.selected_prepared_statement,
        page.saved.detail_state,
        page.saved.detail_error_text,
        store.get(scope, "saved_query_id"),
    ) == snapshot
    assert store.get(scope, "saved_query_id") == "before-termination"


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal_state", ["shutdown", "dispose"])
@pytest.mark.parametrize(
    ("selector", "value"),
    [
        ("select_workgroup", "analysts"),
        ("select_catalog", "federated"),
        ("select_database", "default"),
    ],
)
async def test_context_selectors_are_noops_after_page_termination(
    terminal_state: str,
    selector: str,
    value: str,
) -> None:
    client = PageClient()
    store = ServiceSelectionStore()
    scope = SelectionScope("athena", "analytics", "us-west-2")
    page = make_page_vm(client, selection_store=store)
    await page.setup()
    context = page.context
    child_context = page.query.context
    stored = {
        key: store.get(scope, key) for key in ("active_view", "workgroup", "catalog", "database")
    }
    if terminal_state == "shutdown":
        await page.shutdown()
        context = page.context
        child_context = page.query.context
    else:
        page.dispose()

    await getattr(page, selector)(value)

    assert page.context == context
    assert page.query.context == child_context
    assert {
        key: store.get(scope, key) for key in ("active_view", "workgroup", "catalog", "database")
    } == stored


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal_state", ["shutdown", "dispose"])
async def test_all_other_public_mutators_are_noops_after_page_termination(
    terminal_state: str,
) -> None:
    client = PageClient()
    store = ServiceSelectionStore()
    scope = SelectionScope("athena", "analytics", "us-west-2")
    page = make_page_vm(client, selection_store=store)
    await page.setup()
    await page.select_view("history")
    if terminal_state == "shutdown":
        await page.shutdown()
    else:
        page.dispose()
    context = page.context
    child_context = page.query.context
    stored = {
        key: store.get(scope, key)
        for key in (
            "active_view",
            "workgroup",
            "catalog",
            "database",
            "history_execution_id",
            "saved_query_id",
        )
    }
    call_counts = (
        len(client.workgroup_calls),
        len(client.catalog_calls),
        len(client.database_calls),
        len(client.history_calls),
        len(client.named_calls),
        len(client.prepared_calls),
    )

    page.construct()
    await page.setup()
    await page.select_view("results")
    await page.load_more_workgroups()
    await page.load_more_catalogs()
    await page.load_more_databases()
    await page.select_history_execution("history-primary")
    await page.select_named_query("named-1")
    await page.select_prepared_statement("missing")
    await page.open_saved_in_editor()
    await page.open_history_results()
    await page.refresh_workgroups()
    await page.shutdown()

    assert page.context == context
    assert page.query.context == child_context
    assert {
        key: store.get(scope, key)
        for key in (
            "active_view",
            "workgroup",
            "catalog",
            "database",
            "history_execution_id",
            "saved_query_id",
        )
    } == stored
    assert (
        len(client.workgroup_calls),
        len(client.catalog_calls),
        len(client.database_calls),
        len(client.history_calls),
        len(client.named_calls),
        len(client.prepared_calls),
    ) == call_counts


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "token_field",
    ["workgroups_token", "catalogs_token", "databases_token"],
)
async def test_page_snapshot_rejects_empty_context_tokens_without_provider_calls(
    token_field: str,
) -> None:
    client = PageClient()
    page = make_page_vm(client)
    await page.setup()
    snapshot = page.export_snapshot()
    hostile = replace(
        snapshot,
        context_state=replace(snapshot.context_state, **{token_field: ""}),
    )
    before = _provider_call_counts(client)

    with pytest.raises(ValueError, match=r"^Athena snapshot is invalid$"):
        await page.restore_snapshot(hostile)

    assert _provider_call_counts(client) == before
    assert page.export_snapshot() == snapshot


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "violation",
    [
        "duplicate_workgroup",
        "mismatched_workgroup_detail",
        "duplicate_catalog",
        "duplicate_database",
        "foreign_database_profile",
        "foreign_database_region",
        "foreign_database_catalog",
    ],
)
async def test_page_snapshot_rejects_incoherent_context_identity_without_calls(
    violation: str,
) -> None:
    client = PageClient()
    page = make_page_vm(client)
    await page.setup()
    snapshot = page.export_snapshot()
    context_state = snapshot.context_state

    if violation == "duplicate_workgroup":
        context_state = replace(
            context_state,
            workgroups=(context_state.workgroups[0], *context_state.workgroups),
        )
    elif violation == "mismatched_workgroup_detail":
        context_state = replace(
            context_state,
            workgroup_detail=replace(
                context_state.workgroup_detail,
                summary=replace(
                    context_state.workgroup_detail.summary,
                    description="different summary",
                ),
            ),
        )
    elif violation == "duplicate_catalog":
        context_state = replace(
            context_state,
            catalogs=(context_state.catalogs[0], *context_state.catalogs),
        )
    elif violation == "duplicate_database":
        context_state = replace(
            context_state,
            databases=(context_state.databases[0], *context_state.databases),
        )
    else:
        field = {
            "foreign_database_profile": "connection_name",
            "foreign_database_region": "region",
            "foreign_database_catalog": "catalog_name",
        }[violation]
        context_state = replace(
            context_state,
            databases=(
                *context_state.databases,
                replace(
                    context_state.databases[0],
                    ref=replace(
                        context_state.databases[0].ref,
                        **{field: "FOREIGN_PROFILE_SECRET"},
                    ),
                ),
            ),
        )

    hostile = replace(snapshot, context_state=context_state)
    before = _provider_call_counts(client)

    with pytest.raises(ValueError, match=r"^Athena snapshot is invalid$"):
        await page.restore_snapshot(hostile)

    assert _provider_call_counts(client) == before
    assert page.export_snapshot() == snapshot
    assert "FOREIGN_PROFILE_SECRET" not in repr(hostile)


@pytest.mark.asyncio
async def test_page_snapshot_foreign_context_rejection_is_value_free(
    tmp_path: Path,
) -> None:
    marker = "FOREIGN_CONTEXT_SNAPSHOT_SECRET"
    page = make_page_vm(PageClient())
    await page.setup()
    snapshot = page.export_snapshot()
    database = snapshot.context_state.databases[0]
    hostile = replace(
        snapshot,
        context_state=replace(
            snapshot.context_state,
            databases=(
                database,
                replace(
                    database,
                    ref=replace(database.ref, connection_name=marker),
                ),
            ),
        ),
    )

    error_text, trace, crash = await _snapshot_failure_artifacts(
        page,
        hostile,
        tmp_path / "crash",
    )

    assert error_text == "Athena snapshot is invalid"
    assert marker not in trace
    assert marker not in crash


@pytest.mark.asyncio
async def test_shutdown_and_dispose_cascade_once_without_owning_store(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = OwnedSelectionStore()
    page = make_page_vm(PageClient(), selection_store=store)
    shutdown_calls = {"query": 0, "history": 0, "saved": 0}
    dispose_calls = {"query": 0, "history": 0, "saved": 0}

    for name in shutdown_calls:
        child = getattr(page, name)
        original_shutdown = child.shutdown
        original_dispose = child.dispose

        async def counted_shutdown(
            *,
            child_name: str = name,
            shutdown: object = original_shutdown,
        ) -> None:
            shutdown_calls[child_name] += 1
            await shutdown()  # type: ignore[operator]

        def counted_dispose(
            *,
            child_name: str = name,
            dispose: object = original_dispose,
        ) -> None:
            dispose_calls[child_name] += 1
            dispose()  # type: ignore[operator]

        monkeypatch.setattr(child, "shutdown", counted_shutdown)
        monkeypatch.setattr(child, "dispose", counted_dispose)

    await page.shutdown()
    await page.shutdown()
    page.dispose()
    page.dispose()

    assert set(shutdown_calls.values()) == {1}
    assert set(dispose_calls.values()) == {1}
    assert store.dispose_calls == 0
    assert page.status is ConstructionStatus.DISPOSED  # type: ignore[attr-defined]


async def test_history_results_do_not_break_the_snapshot_export() -> None:
    """Viewing History results must not poison the cross-service handoff.

    ``AthenaPageVM.results`` *is* ``AthenaPageVM.query.results``, so
    ``open_history_results`` loaded another execution's rows into the query
    VM's results without touching ``execution_ref``/``state``. Every branch of
    the structure check required those to agree, so from then on
    ``export_snapshot`` raised ``ValueError`` -- and ``app.py`` turned that into
    a permanent "finish the active Athena operation before switching services"
    refusal of the Athena->Glue handoff, with the S3 handoff silently
    degrading. The provenance flag says these rows are independent of this
    query's execution.
    """
    client = PageClient()
    page = make_page_vm(client)
    try:
        await page.setup()
        await page.select_view("history")
        await page.select_history_execution("history-primary")
        await page.open_history_results()

        assert page.results.execution_id == "history-primary"
        assert page.query.execution_ref is None, "no query was ever run"
        assert page.results.from_history is True

        snapshot = page.export_snapshot()
        assert snapshot.query.results.from_history is True

        # The provenance has to survive a rollback round trip, or the restored
        # page would fail its own next export.
        await page.restore_snapshot(snapshot)
        assert page.results.from_history is True
        assert page.results.execution_id == "history-primary"
        page.export_snapshot()
    finally:
        await page.shutdown()


async def test_a_page_that_never_used_history_keeps_the_strict_coupling() -> None:
    """The relaxation is scoped to history-sourced rows only."""
    client = PageClient()
    page = make_page_vm(client)
    try:
        await page.setup()
        snapshot = page.export_snapshot()
        assert snapshot.query.results.from_history is False
    finally:
        await page.shutdown()


@pytest.mark.asyncio
async def test_query_refresh_blocks_workgroup_newly_reported_disabled() -> None:
    client = PageClient()
    page = make_page_vm(client)
    try:
        await page.setup()
        page.query.set_sql("SELECT 1")
        assert page.query.execute_command.can_execute()
        client.workgroups[0] = replace(client.workgroups[0], state="DISABLED")
        client.workgroup_details["primary"] = replace(
            client.workgroup_details["primary"], summary=client.workgroups[0]
        )
        await page.refresh_query_context()
        assert not page.query.execute_command.can_execute()
        await page.query.execute_command.execute_async()
        assert client.start_calls == []
        assert page.query.sql == "SELECT 1"
    finally:
        await page.shutdown()
        page.dispose()


@pytest.mark.asyncio
async def test_notify_context_lists_with_kind_publishes_only_that_list() -> None:
    page = make_page_vm(PageClient())
    try:
        await page.setup()
        names: list[str] = []
        subscription = page.on_property_changed.subscribe(names.append)
        page._notify_context_lists("catalogs")
        subscription.dispose()
        assert names == ["catalogs", "has_more_catalogs", "catalogs_state", "catalogs_error_text"]
    finally:
        page.dispose()


@pytest.mark.asyncio
async def test_notify_context_lists_without_kind_publishes_all_names_in_order() -> None:
    page = make_page_vm(PageClient())
    try:
        await page.setup()
        names: list[str] = []
        subscription = page.on_property_changed.subscribe(names.append)
        page._notify_context_lists()
        subscription.dispose()
        assert names == [
            "workgroups",
            "catalogs",
            "databases",
            "has_more_workgroups",
            "has_more_catalogs",
            "has_more_databases",
            "workgroups_state",
            "catalogs_state",
            "databases_state",
            "workgroups_error_text",
            "catalogs_error_text",
            "databases_error_text",
        ]
    finally:
        page.dispose()


@pytest.mark.parametrize("kind", ["workgroups", "catalogs", "databases"])
def test_set_list_error_changes_only_its_own_kind(kind: str) -> None:
    page = make_page_vm(PageClient())
    others = [name for name in ("workgroups", "catalogs", "databases") if name != kind]
    before = {
        name: (getattr(page, f"{name}_state"), getattr(page, f"{name}_error_text"))
        for name in others
    }
    page._set_list_error(kind, PaneState.ERROR, "failed")  # type: ignore[attr-defined,arg-type]
    assert getattr(page, f"{kind}_state") is PaneState.ERROR
    assert getattr(page, f"{kind}_error_text") == "failed"
    for name in others:
        assert (getattr(page, f"{name}_state"), getattr(page, f"{name}_error_text")) == before[name]
    page.dispose()


def test_athena_page_vm_component_base() -> None:
    assert issubclass(AthenaPageVM, IsolatedComponentVM)


def test_athena_page_vm_lifecycle() -> None:
    page = make_page_vm(PageClient())
    page.construct()
    assert page.status is ConstructionStatus.CONSTRUCTED
    page.dispose()
    assert page.status is ConstructionStatus.DISPOSED
    page.dispose()
    assert page.status is ConstructionStatus.DISPOSED


def test_athena_page_vm_dispose_releases_all_after_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    page = make_page_vm(PageClient())
    page.construct()

    def fail() -> None:
        raise RuntimeError("saved failed")

    monkeypatch.setattr(page.saved, "dispose", fail)
    page.dispose()
    assert page.history.status is ConstructionStatus.DISPOSED
    assert page.query.status is ConstructionStatus.DISPOSED


def test_athena_page_vm_raising_subscriber() -> None:
    page = make_page_vm(PageClient())
    seen: list[str] = []

    def boom(_name: str) -> None:
        raise RuntimeError("subscriber failed")

    page.on_property_changed.subscribe(on_next=boom)
    page.on_property_changed.subscribe(on_next=seen.append)
    page._notify("context")
    assert "context" in seen
    page.dispose()


@pytest.mark.asyncio
async def test_snapshot_is_valid_for_a_catalog_with_no_databases() -> None:
    """A catalog with no databases leaves no database selected; its snapshot must export.

    The validity check required exactly one matching database even when none was
    selected, so the handoff dropped the Athena state for an empty catalog.
    """
    client = PageClient()
    client.catalogs["primary"] = [
        *client.catalogs["primary"],
        AthenaCatalogSummary("empty", "LAMBDA", None),
    ]
    client.databases[("primary", "empty")] = []
    page = make_page_vm(client)
    await page.setup()
    await page.select_catalog("empty")

    snapshot = page.export_snapshot()

    assert snapshot is not None
