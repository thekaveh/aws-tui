"""Deterministic, profile-local Amazon Athena client for demo mode."""

from __future__ import annotations

import csv
import hmac
import io
import secrets
import unicodedata
from collections.abc import AsyncIterator, Iterable, Sequence
from dataclasses import dataclass, field, fields, is_dataclass, replace
from datetime import datetime
from enum import Enum
from hashlib import sha256
from typing import Protocol, TypeVar

from aws_tui.demo._bounded_log import BoundedCallLog
from aws_tui.demo.clock import DEMO_NOW
from aws_tui.domain.athena import (
    AthenaCatalogSummary,
    AthenaWorkgroupDetail,
    AthenaWorkgroupSummary,
    ResultArtifactChangedError,
    ResultArtifactLimitError,
    ResultConfigurationRequiredError,
)
from aws_tui.domain.data_catalog import (
    Column,
    DatabaseRef,
    DatabaseSummary,
    TableRef,
    TableSummary,
)
from aws_tui.domain.filesystem import (
    FileSystemProvider,
    NotFoundError,
    PathRef,
    PermissionDeniedError,
    ValidationError,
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
from aws_tui.domain.s3_uri import parse_s3_uri
from aws_tui.domain.sql_authoring import CompletionTable
from aws_tui.domain.sql_policy import ReadOnlySqlPolicy

T = TypeVar("T")
_STARTED_STATES = (QueryState.QUEUED, QueryState.RUNNING, QueryState.SUCCEEDED)
_TERMINAL_STATES = frozenset(
    {
        QueryState.SUCCEEDED,
        QueryState.FAILED,
        QueryState.CANCELLED,
    }
)


@dataclass(frozen=True, slots=True)
class AthenaCall:
    """Recorded fake invocation whose sensitive arguments stay out of reprs."""

    method: str
    arguments: tuple[object, ...] = field(repr=False)


@dataclass(frozen=True, slots=True)
class _IdempotentQuery:
    request_fingerprint: bytes = field(repr=False)
    execution_id: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class _SeededQueryResult:
    pages: tuple[ResultPage, ...] = field(repr=False)


@dataclass(frozen=True, slots=True)
class _ListTokenRecord:
    scope: tuple[str | None, ...]
    offset: int
    page_size: int
    collection_fingerprint: bytes = field(repr=False)


class _Digest(Protocol):
    def update(self, data: bytes, /) -> None: ...


class _ListTokenCodec:
    """Instance-owned opaque pagination tokens for deterministic demo lists."""

    def __init__(self) -> None:
        self._key = secrets.token_bytes(32)

    def page(
        self,
        rows: Sequence[T],
        *,
        scope: tuple[str | None, ...],
        start_token: str | None,
        page_size: int,
        fingerprint_rows: Iterable[object] | None = None,
    ) -> tuple[list[T], str | None]:
        if type(page_size) is not int or page_size <= 0:
            raise ValidationError("invalid Athena page size")
        collection_fingerprint = _collection_fingerprint(
            rows if fingerprint_rows is None else fingerprint_rows
        )
        if start_token is None:
            offset = 0
        else:
            offset = self._offset_for(
                start_token,
                scope=scope,
                page_size=page_size,
                collection_fingerprint=collection_fingerprint,
            )
            if offset >= len(rows):
                raise ValidationError("invalid Athena pagination token")
        page = list(rows[offset : offset + page_size])
        next_offset = offset + page_size
        if next_offset >= len(rows):
            return page, None
        return page, self._encode(
            _ListTokenRecord(
                scope,
                next_offset,
                page_size,
                collection_fingerprint,
            )
        )

    def _offset_for(
        self,
        token: str,
        *,
        scope: tuple[str | None, ...],
        page_size: int,
        collection_fingerprint: bytes,
    ) -> int:
        if (
            type(token) is not str
            or len(token) != 64
            or not token.isascii()
            or token != token.lower()
            or any(char not in "0123456789abcdef" for char in token)
        ):
            raise ValidationError("invalid Athena pagination token")
        token_bytes = bytes.fromhex(token)
        masked_offset = token_bytes[:8]
        record = _ListTokenRecord(
            scope,
            0,
            page_size,
            collection_fingerprint,
        )
        binding = self._binding(record)
        expected_signature = hmac.digest(
            self._key,
            b"token" + binding + masked_offset,
            "sha256",
        )[:24]
        if not hmac.compare_digest(token_bytes[8:], expected_signature):
            raise ValidationError("invalid Athena pagination token")
        mask = hmac.digest(self._key, b"offset" + binding, "sha256")[:8]
        return int.from_bytes(
            bytes(left ^ right for left, right in zip(masked_offset, mask, strict=True)),
            "big",
        )

    def _encode(self, record: _ListTokenRecord) -> str:
        binding = self._binding(record)
        offset = record.offset.to_bytes(8, "big")
        mask = hmac.digest(self._key, b"offset" + binding, "sha256")[:8]
        masked_offset = bytes(left ^ right for left, right in zip(offset, mask, strict=True))
        signature = hmac.digest(
            self._key,
            b"token" + binding + masked_offset,
            "sha256",
        )[:24]
        return (masked_offset + signature).hex()

    @staticmethod
    def _binding(record: _ListTokenRecord) -> bytes:
        return (
            _fingerprint(
                *record.scope,
                str(record.page_size),
            )
            + record.collection_fingerprint
        )


class InMemoryAthena:
    """In-memory implementation of the paginated Athena client surface."""

    def __init__(
        self,
        *,
        connection_name: str,
        region: str,
        storage_namespace: str | None = None,
        result_store: FileSystemProvider | None = None,
    ) -> None:
        self.connection_name = connection_name
        self.region = region
        self.storage_namespace = storage_namespace or connection_name
        self._result_store = result_store
        self.page_size = 100
        self.calls: BoundedCallLog[AthenaCall] = BoundedCallLog()
        self.workgroups: list[AthenaWorkgroupSummary] = []
        self.workgroup_details: dict[str, AthenaWorkgroupDetail] = {}
        self.catalogs: dict[str, list[AthenaCatalogSummary]] = {}
        self.databases: dict[tuple[str, str], list[DatabaseSummary]] = {}
        self.tables: dict[tuple[str, str, str], list[TableSummary]] = {}
        self.table_columns: dict[tuple[str, str, str, str], tuple[Column, ...]] = {}
        self.history: dict[str, list[str]] = {}
        self.query_executions: dict[str, QueryExecutionDetail] = {}
        self.result_pages: dict[tuple[str, str | None], ResultPage] = {}
        self._result_page_order: dict[str, tuple[ResultPage, ...]] = {}
        self.result_errors: dict[str, Exception] = {}
        self.named_queries: dict[str, NamedQuery] = {}
        self.named_query_ids: dict[str, list[str]] = {}
        self.prepared_statements: dict[tuple[str, str], PreparedStatement] = {}
        self.prepared_names: dict[str, list[str]] = {}
        self.access_error: PermissionDeniedError | None = None
        self._sql_policy = ReadOnlySqlPolicy()
        self._list_tokens = _ListTokenCodec()
        self._request_tokens: dict[bytes, _IdempotentQuery] = {}
        self._started_state_indexes: dict[str, int] = {}
        self._active_app_started: set[str] = set()
        self._published_result_ids: set[str] = set()
        self._seeded_query_results: dict[
            tuple[str, tuple[str, str, str, str, str]],
            _SeededQueryResult,
        ] = {}
        self._next_execution_number = 1

    def add_workgroup(
        self,
        name: str,
        *,
        output_location: str | None,
        managed_results: bool = False,
        enforce_workgroup_configuration: bool = True,
        state: str = "ENABLED",
    ) -> AthenaWorkgroupDetail:
        if state not in {"ENABLED", "DISABLED"}:
            raise ValueError("invalid demo Athena workgroup state")
        summary = AthenaWorkgroupSummary(
            name,
            state,
            f"{name} demo workgroup",
            None,
        )
        detail = AthenaWorkgroupDetail(
            summary,
            output_location,
            enforce_workgroup_configuration,
            True,
            100_000_000,
            "Athena engine version 3",
            managed_results,
        )
        self.workgroups.append(summary)
        self.workgroup_details[name] = detail
        self.catalogs.setdefault(name, [])
        self.history.setdefault(name, [])
        self.named_query_ids.setdefault(name, [])
        self.prepared_names.setdefault(name, [])
        return detail

    def add_catalog(self, workgroup: str, name: str) -> AthenaCatalogSummary:
        catalog = AthenaCatalogSummary(
            name,
            "GLUE",
            f"{name} demo catalog",
        )
        self.catalogs.setdefault(workgroup, []).append(catalog)
        return catalog

    def add_database(
        self,
        workgroup: str,
        catalog: str,
        name: str,
    ) -> DatabaseSummary:
        database = DatabaseSummary(
            DatabaseRef(catalog, name, self.connection_name, self.region),
            f"{name} demo database",
            f"s3://{self.storage_namespace}/{name}/",
            None,
        )
        self.databases.setdefault((workgroup, catalog), []).append(database)
        return database

    def add_table(
        self,
        workgroup: str,
        catalog: str,
        database: str,
        name: str,
        *,
        columns: tuple[Column, ...] = (),
    ) -> TableSummary:
        table = TableSummary(
            TableRef(
                catalog,
                database,
                name,
                self.connection_name,
                self.region,
            ),
            f"{name} demo table",
            "data-platform",
            "EXTERNAL_TABLE",
            None,
            None,
        )
        self.tables.setdefault((workgroup, catalog, database), []).append(table)
        self.table_columns[(workgroup, catalog, database, name)] = columns
        return table

    def add_query_result(
        self,
        sql: str,
        context: QueryContext,
        *,
        columns: tuple[ResultColumn, ...],
        rows: tuple[tuple[str | None, ...], ...],
    ) -> None:
        """Register one exact read-only query response for a profile-local context."""
        if (
            context.connection_name != self.connection_name
            or context.region != self.region
            or not context.workgroup
            or not context.catalog
            or not context.database
        ):
            raise ValueError("seeded query context does not match fake")
        normalized_sql = self._sql_policy.validate(sql)
        if not columns or any(len(row) != len(columns) for row in rows):
            raise ValueError("seeded query result shape is invalid")
        if type(self.page_size) is not int or self.page_size <= 0:
            raise ValueError("seeded query page size is invalid")
        key = (normalized_sql, context.cache_key)
        if key in self._seeded_query_results:
            raise ValueError("seeded query result already exists")
        pages = tuple(
            ResultPage(columns, rows[offset : offset + self.page_size], None)
            for offset in range(0, max(len(rows), 1), self.page_size)
        )
        self._seeded_query_results[key] = _SeededQueryResult(pages)

    def add_query_execution(
        self,
        detail: QueryExecutionDetail,
        *,
        result_pages: Sequence[ResultPage] = (),
        result_error: Exception | None = None,
    ) -> None:
        ref = detail.summary.ref
        if (
            ref.connection_name != self.connection_name
            or ref.region != self.region
            or detail.context.connection_name != self.connection_name
            or detail.context.region != self.region
            or detail.context.workgroup != ref.workgroup
        ):
            raise ValueError("query execution identity does not match fake")
        self.query_executions[ref.execution_id] = detail
        self.history.setdefault(ref.workgroup, []).append(ref.execution_id)
        if result_error is not None:
            self.result_errors[ref.execution_id] = result_error
        self._install_result_pages(ref.execution_id, result_pages)

    def add_named_query(self, query: NamedQuery) -> None:
        self.named_queries[query.query_id] = query
        self.named_query_ids.setdefault(query.workgroup, []).append(query.query_id)

    def add_prepared_statement(self, statement: PreparedStatement) -> None:
        key = (statement.workgroup, statement.name)
        self.prepared_statements[key] = statement
        self.prepared_names.setdefault(statement.workgroup, []).append(statement.name)

    async def list_workgroups_page(
        self,
        *,
        start_token: str | None = None,
    ) -> tuple[list[AthenaWorkgroupSummary], str | None]:
        if not _valid_optional_text(start_token):
            start_token = None
            raise ValidationError("invalid Athena pagination token") from None
        self._record("list_workgroups_page", start_token)
        self._raise_if_denied()
        return self._list_tokens.page(
            self.workgroups,
            scope=("list_workgroups_page",),
            start_token=start_token,
            page_size=self.page_size,
        )

    async def get_workgroup(self, name: str) -> AthenaWorkgroupDetail:
        self._record("get_workgroup", name)
        self._raise_if_denied()
        try:
            return self.workgroup_details[name]
        except KeyError:
            raise NotFoundError("Athena workgroup not found") from None

    async def list_catalogs_page(
        self,
        *,
        workgroup: str | None = None,
        start_token: str | None = None,
    ) -> tuple[list[AthenaCatalogSummary], str | None]:
        if not _valid_optional_text(workgroup):
            workgroup = None
            start_token = None
            raise ValidationError("invalid Athena list request") from None
        if not _valid_optional_text(start_token):
            workgroup = None
            start_token = None
            raise ValidationError("invalid Athena pagination token") from None
        self._record("list_catalogs_page", workgroup, start_token)
        self._raise_if_denied()
        rows = self.catalogs.get(workgroup or "", [])
        return self._list_tokens.page(
            rows,
            scope=("list_catalogs_page", workgroup),
            start_token=start_token,
            page_size=self.page_size,
        )

    async def list_databases_page(
        self,
        catalog: str,
        *,
        workgroup: str | None = None,
        start_token: str | None = None,
    ) -> tuple[list[DatabaseSummary], str | None]:
        if not _valid_required_text(catalog) or not _valid_optional_text(workgroup):
            catalog = ""
            workgroup = None
            start_token = None
            raise ValidationError("invalid Athena list request") from None
        if not _valid_optional_text(start_token):
            catalog = ""
            workgroup = None
            start_token = None
            raise ValidationError("invalid Athena pagination token") from None
        self._record("list_databases_page", catalog, workgroup, start_token)
        self._raise_if_denied()
        rows = self.databases.get((workgroup or "", catalog), [])
        return self._list_tokens.page(
            rows,
            scope=("list_databases_page", catalog, workgroup),
            start_token=start_token,
            page_size=self.page_size,
        )

    async def list_tables_page(
        self,
        catalog: str,
        database: str,
        *,
        workgroup: str | None = None,
        start_token: str | None = None,
    ) -> tuple[list[TableSummary], str | None]:
        if (
            not _valid_required_text(catalog)
            or not _valid_required_text(database)
            or not _valid_optional_text(workgroup)
        ):
            catalog = ""
            database = ""
            workgroup = None
            start_token = None
            raise ValidationError("invalid Athena list request") from None
        if not _valid_optional_text(start_token):
            catalog = ""
            database = ""
            workgroup = None
            start_token = None
            raise ValidationError("invalid Athena pagination token") from None
        self._record(
            "list_tables_page",
            catalog,
            database,
            workgroup,
            start_token,
        )
        self._raise_if_denied()
        rows = self.tables.get((workgroup or "", catalog, database), [])
        return self._list_tokens.page(
            rows,
            scope=("list_tables_page", catalog, database, workgroup),
            start_token=start_token,
            page_size=self.page_size,
        )

    async def get_table_columns(
        self,
        catalog: str,
        database: str,
        table: str,
        *,
        workgroup: str | None = None,
    ) -> CompletionTable:
        if not all(
            _valid_required_text(value) for value in (catalog, database, table)
        ) or not _valid_optional_text(workgroup):
            raise ValidationError("invalid Athena metadata request")
        self._record("get_table_columns", catalog, database, table, workgroup)
        self._raise_if_denied()
        key = (workgroup or "", catalog, database, table)
        if key not in self.table_columns:
            raise NotFoundError("table metadata unavailable")
        return CompletionTable(
            TableRef(catalog, database, table, self.connection_name, self.region),
            self.table_columns[key],
        )

    async def list_query_executions_page(
        self,
        workgroup: str,
        *,
        start_token: str | None = None,
    ) -> tuple[list[QueryExecutionRef], str | None]:
        if not _valid_required_text(workgroup):
            workgroup = ""
            start_token = None
            raise ValidationError("invalid Athena list request") from None
        if not _valid_optional_text(start_token):
            workgroup = ""
            start_token = None
            raise ValidationError("invalid Athena pagination token") from None
        self._record("list_query_executions_page", workgroup, start_token)
        self._raise_if_denied()
        history = self.history.get(workgroup, [])
        ids, token = self._list_tokens.page(
            history,
            scope=("list_query_executions_page", workgroup),
            start_token=start_token,
            page_size=self.page_size,
            fingerprint_rows=(
                self.query_executions[execution_id].summary for execution_id in history
            ),
        )
        return [self.query_executions[execution_id].summary.ref for execution_id in ids], token

    async def get_query_execution(
        self,
        execution_id: str,
    ) -> QueryExecutionDetail:
        self._record("get_query_execution", execution_id)
        self._raise_if_denied()
        try:
            detail = self.query_executions[execution_id]
        except KeyError:
            raise NotFoundError("Athena query execution not found") from None
        state_index = self._started_state_indexes.get(execution_id)
        if state_index is None:
            if detail.summary.state is QueryState.SUCCEEDED:
                await self._publish_result_object(detail)
            return detail
        state = _STARTED_STATES[state_index]
        now = DEMO_NOW
        updated = replace(
            detail,
            summary=replace(
                detail.summary,
                state=state,
                completed_at=now if state in _TERMINAL_STATES else None,
            ),
        )
        if state is QueryState.SUCCEEDED:
            await self._publish_result_object(updated)
        self.query_executions[execution_id] = updated
        if state_index + 1 < len(_STARTED_STATES):
            self._started_state_indexes[execution_id] = state_index + 1
        else:
            self._active_app_started.discard(execution_id)
            self._started_state_indexes.pop(execution_id, None)
        return updated

    async def get_query_executions(
        self,
        execution_ids: list[str],
    ) -> tuple[QueryExecutionDetail, ...]:
        self._record("get_query_executions", tuple(execution_ids))
        return tuple(
            [await self.get_query_execution(execution_id) for execution_id in execution_ids]
        )

    async def get_query_runtime_statistics(
        self,
        execution_id: str,
    ) -> QueryStatistics:
        self._record("get_query_runtime_statistics", execution_id)
        detail = await self._query_execution_without_record(execution_id)
        return detail.statistics

    async def start_query(
        self,
        sql: str,
        context: QueryContext,
        *,
        request_token: str,
        output_location: str | None = None,
        result_reuse_max_age_minutes: int | None = None,
    ) -> QueryExecutionRef:
        if result_reuse_max_age_minutes is None:
            self._record("start_query", sql, context, request_token, output_location)
        else:
            self._record(
                "start_query",
                sql,
                context,
                request_token,
                output_location,
                result_reuse_max_age_minutes,
            )
        self._raise_if_denied()
        argument_error = self._start_argument_error(
            context,
            request_token=request_token,
            output_location=output_location,
            result_reuse_max_age_minutes=result_reuse_max_age_minutes,
        )
        if argument_error is not None:
            context = QueryContext("", "", "", "", "")
            request_token = ""
            output_location = None
            raise ValidationError(argument_error) from None
        if type(sql) is not str:
            raise ValidationError("Athena SQL is invalid")
        normalized_sql = self._sql_policy.validate(sql)
        seeded = self._seeded_query_results.get((normalized_sql, context.cache_key))
        if seeded is None:
            raise ValidationError("Athena demo query fixture is unavailable")
        token_fingerprint = _fingerprint(request_token)
        request_fingerprint = _fingerprint(
            normalized_sql,
            *context.cache_key,
            output_location,
        )
        if result_reuse_max_age_minutes is not None:
            request_fingerprint += _fingerprint(str(result_reuse_max_age_minutes))
        known = self._request_tokens.get(token_fingerprint)
        if known is not None:
            if known.request_fingerprint != request_fingerprint:
                raise ValidationError(
                    "Athena request token was reused with different query parameters"
                )
            return self.query_executions[known.execution_id].summary.ref
        workgroup = self.workgroup_details[context.workgroup]
        result_root = (
            workgroup.output_location
            if workgroup.enforce_workgroup_configuration
            else output_location or workgroup.output_location
        )
        if result_root is None and not workgroup.managed_query_results_enabled:
            raise ResultConfigurationRequiredError("Athena result configuration is required")
        execution_id = f"{self.connection_name}-app-{self._next_execution_number:04d}"
        self._next_execution_number += 1
        ref = QueryExecutionRef(
            execution_id,
            self.connection_name,
            self.region,
            context.workgroup,
        )
        detail = QueryExecutionDetail(
            QueryExecutionSummary(
                ref,
                QueryState.QUEUED,
                DEMO_NOW,
                None,
                "DML",
            ),
            None,
            context,
            QueryStatistics(18, 2, 3, 1, 128, False),
            _started_output_location(result_root, execution_id),
            "Athena engine version 3",
            None,
        )
        self.query_executions[execution_id] = detail
        self.history.setdefault(context.workgroup, []).insert(0, execution_id)
        self._install_result_pages(execution_id, seeded.pages)
        self._request_tokens[token_fingerprint] = _IdempotentQuery(
            request_fingerprint,
            execution_id,
        )
        self._started_state_indexes[execution_id] = 0
        self._active_app_started.add(execution_id)
        return ref

    async def stop_query(self, execution_id: str) -> None:
        self._record("stop_query", execution_id)
        self._raise_if_denied()
        if execution_id not in self._active_app_started:
            raise ValidationError("query is not an active app-started query")
        detail = self.query_executions[execution_id]
        self.query_executions[execution_id] = replace(
            detail,
            summary=replace(
                detail.summary,
                state=QueryState.CANCELLED,
                completed_at=DEMO_NOW,
            ),
            state_reason="Cancelled from the demo query page",
        )
        self._active_app_started.remove(execution_id)
        self._started_state_indexes.pop(execution_id, None)

    async def get_results_page(
        self,
        execution_id: str,
        *,
        start_token: str | None = None,
    ) -> ResultPage:
        self._record("get_results_page", execution_id, start_token)
        self._raise_if_denied()
        if type(execution_id) is not str or not execution_id:
            raise ValidationError("Athena query execution is invalid")
        if execution_id not in self.query_executions:
            raise NotFoundError("Athena query results not found")
        if start_token is not None and (
            type(start_token) is not str
            or not start_token
            or len(start_token) > 64
            or (execution_id, start_token) not in self.result_pages
        ):
            raise ValidationError("invalid Athena result pagination token")
        error = self.result_errors.get(execution_id)
        if error is not None:
            raise error
        try:
            return self.result_pages[(execution_id, start_token)]
        except KeyError:
            raise NotFoundError("Athena query results not found") from None

    async def iter_result_artifact(
        self,
        expected: QueryExecutionDetail,
        *,
        max_bytes: int,
        chunk_bytes: int = 64 * 1024,
    ) -> AsyncIterator[bytes]:
        self._raise_if_denied()
        actual = await self.get_query_execution(expected.summary.ref.execution_id)
        location = parse_s3_uri(actual.output_location)
        if (
            type(max_bytes) is not int
            or max_bytes < 0
            or type(chunk_bytes) is not int
            or not 1 <= chunk_bytes <= 64 * 1024
            or actual.summary.ref != expected.summary.ref
            or actual.context != expected.context
            or actual.output_location != expected.output_location
            or actual.managed_query_results_enabled != expected.managed_query_results_enabled
            or actual.managed_query_results_enabled
            or actual.summary.state is not QueryState.SUCCEEDED
            or actual.summary.statement_type != "DML"
            or location is None
            or not location.path.endswith(".csv")
            or self._result_store is None
        ):
            raise ValidationError("Original demo CSV is unavailable or export settings changed")
        path = PathRef((location.bucket, *location.path.removeprefix("/").split("/")))
        entry = await self._result_store.stat(path)
        if entry.size is None:
            raise ValidationError("Original demo result metadata is invalid")
        if entry.size > max_bytes:
            raise ResultArtifactLimitError()
        source = await self._result_store.read_stream(path, chunk_size=chunk_bytes)
        received = 0
        try:
            async for chunk in source:
                received += len(chunk)
                if received > max_bytes:
                    raise ResultArtifactLimitError()
                if received > entry.size:
                    raise ResultArtifactChangedError()
                yield chunk
        finally:
            close = getattr(source, "aclose", None)
            if close is not None:
                await close()
        if received != entry.size:
            raise ResultArtifactChangedError()

    async def list_named_queries_page(
        self,
        workgroup: str,
        *,
        start_token: str | None = None,
    ) -> tuple[list[str], str | None]:
        if not _valid_required_text(workgroup):
            workgroup = ""
            start_token = None
            raise ValidationError("invalid Athena list request") from None
        if not _valid_optional_text(start_token):
            workgroup = ""
            start_token = None
            raise ValidationError("invalid Athena pagination token") from None
        self._record("list_named_queries_page", workgroup, start_token)
        self._raise_if_denied()
        return self._list_tokens.page(
            self.named_query_ids.get(workgroup, []),
            scope=("list_named_queries_page", workgroup),
            start_token=start_token,
            page_size=self.page_size,
        )

    async def get_named_queries(self, ids: list[str]) -> tuple[NamedQuery, ...]:
        self._record("get_named_queries", tuple(ids))
        self._raise_if_denied()
        return tuple(
            self.named_queries[query_id] for query_id in ids if query_id in self.named_queries
        )

    async def list_prepared_statements_page(
        self,
        workgroup: str,
        *,
        start_token: str | None = None,
    ) -> tuple[list[PreparedStatementSummary], str | None]:
        if not _valid_required_text(workgroup):
            workgroup = ""
            start_token = None
            raise ValidationError("invalid Athena list request") from None
        if not _valid_optional_text(start_token):
            workgroup = ""
            start_token = None
            raise ValidationError("invalid Athena pagination token") from None
        self._record("list_prepared_statements_page", workgroup, start_token)
        self._raise_if_denied()
        names = self.prepared_names.get(workgroup, [])
        listed, token = self._list_tokens.page(
            names,
            scope=("list_prepared_statements_page", workgroup),
            start_token=start_token,
            page_size=self.page_size,
            fingerprint_rows=(
                PreparedStatementSummary(
                    name,
                    self.prepared_statements[(workgroup, name)].last_modified_at,
                )
                for name in names
            ),
        )
        return [
            PreparedStatementSummary(
                name,
                self.prepared_statements[(workgroup, name)].last_modified_at,
            )
            for name in listed
        ], token

    async def get_prepared_statement(
        self,
        name: str,
        workgroup: str,
    ) -> PreparedStatement:
        self._record("get_prepared_statement", name, workgroup)
        self._raise_if_denied()
        try:
            return self.prepared_statements[(workgroup, name)]
        except KeyError:
            raise NotFoundError("Athena prepared statement not found") from None

    async def _query_execution_without_record(
        self,
        execution_id: str,
    ) -> QueryExecutionDetail:
        self._raise_if_denied()
        try:
            return self.query_executions[execution_id]
        except KeyError:
            raise NotFoundError("Athena query execution not found") from None

    async def _publish_result_object(self, detail: QueryExecutionDetail) -> None:
        execution_id = detail.summary.ref.execution_id
        if self._result_store is None or execution_id in self._published_result_ids:
            return
        location = parse_s3_uri(detail.output_location)
        if location is None:
            return
        key = location.path.removeprefix("/")
        if not key or key.endswith("/"):
            return
        path = PathRef((location.bucket, *key.split("/")))
        await self._result_store.mkdir(path.parent())
        pages = self._result_page_order.get(execution_id)
        if not pages:
            return
        body = serialize_result_pages_csv(pages)

        async def chunks() -> AsyncIterator[bytes]:
            yield body

        await self._result_store.write_stream(
            path,
            chunks(),
            total_size=len(body),
        )
        self._published_result_ids.add(execution_id)

    def _install_result_pages(
        self,
        execution_id: str,
        pages: Sequence[ResultPage],
    ) -> None:
        normalized = tuple(pages)
        if not normalized:
            return
        columns = normalized[0].columns
        if any(page.columns != columns for page in normalized):
            raise ValueError("query result pages have inconsistent columns")
        installed: list[ResultPage] = []
        for index, page in enumerate(normalized):
            token = None if index == 0 else _result_token(execution_id, index)
            next_token = (
                _result_token(execution_id, index + 1) if index + 1 < len(normalized) else None
            )
            installed_page = replace(page, next_token=next_token)
            self.result_pages[(execution_id, token)] = installed_page
            installed.append(installed_page)
        self._result_page_order[execution_id] = tuple(installed)

    def _start_argument_error(
        self,
        context: QueryContext,
        *,
        request_token: str,
        output_location: str | None,
        result_reuse_max_age_minutes: int | None,
    ) -> str | None:
        if type(context) is not QueryContext or any(
            not _valid_required_text(value) for value in context.cache_key
        ):
            return "Athena query context is invalid"
        if context.connection_name != self.connection_name or context.region != self.region:
            return "query context does not match Athena connection"
        workgroup = self.workgroup_details.get(context.workgroup)
        if workgroup is None or workgroup.summary.state != "ENABLED":
            return "Athena query context is unavailable"
        if result_reuse_max_age_minutes is not None:
            if (
                type(result_reuse_max_age_minutes) is not int
                or not 0 <= result_reuse_max_age_minutes <= 10_080
            ):
                return "result reuse age must be an integer from 0 to 10080 minutes"
            if output_location is not None:
                return "result reuse cannot use a caller output location"
            if workgroup.summary.name != context.workgroup:
                return "result reuse requires the selected enabled workgroup"
            if workgroup.managed_query_results_enabled:
                return "result reuse is unavailable for managed query results"
        if not any(
            catalog.name == context.catalog for catalog in self.catalogs.get(context.workgroup, ())
        ):
            return "Athena query context is unavailable"
        if not any(
            database.ref.database_name == context.database
            for database in self.databases.get(
                (context.workgroup, context.catalog),
                (),
            )
        ):
            return "Athena query context is unavailable"
        if (
            not _valid_required_text(request_token)
            or not 32 <= len(request_token) <= 128
            or any(unicodedata.category(char) == "Cc" for char in request_token)
        ):
            return "Athena request token is invalid"
        if output_location is not None:
            location = (
                parse_s3_uri(output_location)
                if _valid_required_text(output_location) and output_location.startswith("s3://")
                else None
            )
            if (
                location is None
                or not location.path.startswith("/")
                or location.path.startswith("//")
                or not location.path.strip("/")
            ):
                return "Athena output location is invalid"
        return None

    def _raise_if_denied(self) -> None:
        if self.access_error is not None:
            raise self.access_error

    def _record(self, method: str, *arguments: object) -> None:
        self.calls.append(AthenaCall(method, arguments))


def _started_output_location(
    result_root: str | None,
    execution_id: str,
) -> str | None:
    if result_root is None:
        return None
    return f"{result_root.rstrip('/')}/{execution_id}.csv"


def _valid_required_text(value: object) -> bool:
    return type(value) is str and bool(value) and _strict_utf8(value) is not None


def _valid_optional_text(value: object) -> bool:
    return value is None or (type(value) is str and _strict_utf8(value) is not None)


def _strict_utf8(value: str) -> bytes | None:
    if any(_is_unicode_noncharacter(char) for char in value):
        return None
    try:
        return value.encode("utf-8", errors="strict")
    except UnicodeEncodeError:
        return None


def _is_unicode_noncharacter(char: str) -> bool:
    codepoint = ord(char)
    return 0xFDD0 <= codepoint <= 0xFDEF or codepoint & 0xFFFF in {0xFFFE, 0xFFFF}


def _fingerprint(*values: str | None) -> bytes:
    digest = sha256()
    for value in values:
        if value is None:
            encoded = b""
        else:
            encoded_or_none = _strict_utf8(value)
            if encoded_or_none is None:
                value = None
                values = ()
                raise ValidationError("invalid Athena fingerprint input") from None
            encoded = encoded_or_none
        digest.update(b"\x00" if value is None else b"\x01")
        digest.update(len(encoded).to_bytes(8, "big"))
        digest.update(encoded)
    return digest.digest()


def _collection_fingerprint(rows: Iterable[object]) -> bytes:
    digest = sha256()
    digest.update(b"athena-list-v1")
    count = 0
    for row in rows:
        if not _update_stable_digest(digest, row):
            row = None
            rows = ()
            raise ValidationError("invalid Athena list data") from None
        count += 1
    digest.update(count.to_bytes(8, "big"))
    return digest.digest()


def _update_stable_digest(digest: _Digest, value: object) -> bool:
    if value is None:
        digest.update(b"n")
        return True
    if type(value) is bool:
        digest.update(b"b1" if value else b"b0")
        return True
    if type(value) is int:
        encoded = str(value).encode("ascii")
        digest.update(b"i" + len(encoded).to_bytes(8, "big") + encoded)
        return True
    if type(value) is str:
        text_encoded = _strict_utf8(value)
        if text_encoded is None:
            return False
        digest.update(b"s" + len(text_encoded).to_bytes(8, "big") + text_encoded)
        return True
    if type(value) is datetime:
        encoded = value.isoformat().encode("ascii")
        digest.update(b"d" + len(encoded).to_bytes(8, "big") + encoded)
        return True
    if isinstance(value, Enum):
        enum_name = f"{type(value).__module__}.{type(value).__qualname__}"
        return _update_stable_digest(digest, ("enum", enum_name, value.value))
    if is_dataclass(value) and not isinstance(value, type):
        class_name = f"{type(value).__module__}.{type(value).__qualname__}"
        digest.update(b"c")
        if not _update_stable_digest(digest, class_name):
            return False
        dataclass_fields = fields(value)
        digest.update(len(dataclass_fields).to_bytes(8, "big"))
        for item in dataclass_fields:
            if not _update_stable_digest(digest, item.name):
                return False
            if not _update_stable_digest(digest, getattr(value, item.name)):
                return False
        return True
    if isinstance(value, (tuple, list)):
        digest.update(b"t" if isinstance(value, tuple) else b"l")
        digest.update(len(value).to_bytes(8, "big"))
        return all(_update_stable_digest(digest, item) for item in value)
    return False


def _result_token(execution_id: str, page_index: int) -> str:
    return sha256(f"{execution_id}\0{page_index}".encode()).hexdigest()


def serialize_result_pages_csv(pages: Sequence[ResultPage]) -> bytes:
    """Serialize complete Athena result pages as one deterministic CSV artifact."""
    if not pages:
        raise ValueError("Athena result pages are required")
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, lineterminator="\r\n")
    writer.writerow(column.name for column in pages[0].columns)
    for page in pages:
        for row in page.rows:
            writer.writerow("" if value is None else value for value in row)
    return buffer.getvalue().encode("utf-8")


__all__ = ["AthenaCall", "InMemoryAthena", "serialize_result_pages_csv"]
