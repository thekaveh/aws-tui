"""Tests for immutable Iceberg metadata values."""

from __future__ import annotations

import contextlib
from dataclasses import FrozenInstanceError, fields, is_dataclass
from datetime import UTC, datetime
from pathlib import Path
from traceback import TracebackException
from typing import get_type_hints

import pytest

from aws_tui.domain.athena_runner import (
    AthenaQueryCancelledError,
    BoundedQueryResult,
)
from aws_tui.domain.data_catalog import TableRef
from aws_tui.domain.filesystem import ValidationError
from aws_tui.domain.iceberg import (
    IcebergDataFile,
    IcebergHistoryEntry,
    IcebergInspector,
    IcebergManifest,
    IcebergMetadataShapeError,
    IcebergPartition,
    IcebergPartitionSpec,
    IcebergReference,
    IcebergSnapshot,
    _partition_field_names,
    quote_athena_identifier,
)
from aws_tui.domain.query import (
    QueryContext,
    QueryExecutionDetail,
    QueryExecutionRef,
    QueryExecutionSummary,
    QueryState,
    QueryStatistics,
    ResultColumn,
)
from aws_tui.infra.crash_dump import CrashDump

pytestmark = pytest.mark.unit

NOW = datetime(2026, 7, 26, tzinfo=UTC)
CONTEXT = QueryContext(
    "dev",
    "us-east-1",
    "primary",
    "AwsDataCatalog",
    "analytics",
)
TABLE = TableRef(
    "AwsDataCatalog",
    "analytics",
    "order-events",
    "dev",
    "us-east-1",
)


def _query_result(
    columns: tuple[str, ...],
    rows: tuple[tuple[str | None, ...], ...],
) -> BoundedQueryResult:
    ref = QueryExecutionRef("metadata-query", "dev", "us-east-1", "primary")
    detail = QueryExecutionDetail(
        QueryExecutionSummary(ref, QueryState.SUCCEEDED, NOW, NOW, "DML"),
        None,
        CONTEXT,
        QueryStatistics(None, None, None, None, None, False),
        None,
        "Athena engine version 3",
        None,
    )
    return BoundedQueryResult(
        detail,
        tuple(ResultColumn(name, "varchar", "NULLABLE") for name in columns),
        rows,
    )


class RecordingRunner:
    def __init__(
        self,
        result: BoundedQueryResult | None = None,
        *,
        error: Exception | None = None,
    ) -> None:
        self.result = result or _query_result((), ())
        self.error = error
        self.calls: list[tuple[str, QueryContext, str, int]] = []

    async def run(
        self,
        sql: str,
        context: QueryContext,
        *,
        request_token: str,
        max_rows: int,
    ) -> BoundedQueryResult:
        self.calls.append((sql, context, request_token, max_rows))
        if self.error is not None:
            raise self.error
        return self.result

    @property
    def sql(self) -> str:
        return self.calls[-1][0]


def test_iceberg_snapshot_is_frozen_and_keeps_summary() -> None:
    snapshot = IcebergSnapshot(
        snapshot_id=42,
        parent_id=41,
        committed_at=NOW,
        operation="append",
        manifest_list="s3://lake/table/metadata/snap-42.avro",
        summary=(("added-records", "100"),),
    )

    assert snapshot.snapshot_id == 42
    assert snapshot.summary == (("added-records", "100"),)
    assert "s3://lake/table/metadata/snap-42.avro" not in repr(snapshot)
    assert "added-records" not in repr(snapshot)
    with pytest.raises(FrozenInstanceError):
        snapshot.operation = "overwrite"  # type: ignore[misc]


def test_partition_spec_preserves_dynamic_partition_columns() -> None:
    spec = IcebergPartitionSpec(("event_date", "region_bucket"))

    assert spec.field_names == ("event_date", "region_bucket")


def test_iceberg_records_are_frozen_slot_dataclasses_with_exact_fields() -> None:
    records = (
        IcebergSnapshot,
        IcebergHistoryEntry,
        IcebergManifest,
        IcebergDataFile,
        IcebergPartitionSpec,
        IcebergPartition,
        IcebergReference,
    )

    assert all(is_dataclass(record) for record in records)
    assert all(record.__dataclass_params__.frozen for record in records)
    assert all(hasattr(record, "__slots__") for record in records)
    assert [field.name for field in fields(IcebergSnapshot)] == [
        "committed_at",
        "snapshot_id",
        "parent_id",
        "operation",
        "manifest_list",
        "summary",
    ]
    assert [field.name for field in fields(IcebergHistoryEntry)] == [
        "made_current_at",
        "snapshot_id",
        "parent_id",
        "is_current_ancestor",
    ]
    assert [field.name for field in fields(IcebergManifest)] == [
        "path",
        "length",
        "partition_spec_id",
        "added_snapshot_id",
        "added_data_files_count",
        "existing_data_files_count",
        "deleted_data_files_count",
        "partition_summaries",
    ]
    assert [field.name for field in fields(IcebergDataFile)] == [
        "content",
        "file_path",
        "file_format",
        "spec_id",
        "partition",
        "record_count",
        "file_size_in_bytes",
        "equality_ids",
        "sort_order_id",
    ]
    assert [field.name for field in fields(IcebergPartitionSpec)] == ["field_names"]
    assert [field.name for field in fields(IcebergPartition)] == [
        "values",
        "record_count",
        "file_count",
        "total_data_file_size_in_bytes",
        "position_delete_record_count",
        "position_delete_file_count",
        "equality_delete_record_count",
        "equality_delete_file_count",
        "last_updated_at",
        "last_updated_snapshot_id",
    ]
    assert [field.name for field in fields(IcebergReference)] == [
        "name",
        "ref_type",
        "snapshot_id",
        "max_reference_age_in_ms",
        "min_snapshots_to_keep",
        "max_snapshot_age_in_ms",
    ]
    assert list(get_type_hints(IcebergSnapshot).items()) == [
        ("committed_at", datetime),
        ("snapshot_id", int),
        ("parent_id", int | None),
        ("operation", str),
        ("manifest_list", str),
        ("summary", tuple[tuple[str, str], ...]),
    ]
    assert list(get_type_hints(IcebergHistoryEntry).items()) == [
        ("made_current_at", datetime),
        ("snapshot_id", int),
        ("parent_id", int | None),
        ("is_current_ancestor", bool),
    ]
    assert list(get_type_hints(IcebergManifest).items()) == [
        ("path", str),
        ("length", int),
        ("partition_spec_id", int),
        ("added_snapshot_id", int),
        ("added_data_files_count", int),
        ("existing_data_files_count", int),
        ("deleted_data_files_count", int),
        ("partition_summaries", str | None),
    ]
    assert list(get_type_hints(IcebergDataFile).items()) == [
        ("content", int),
        ("file_path", str),
        ("file_format", str),
        ("spec_id", int),
        ("partition", str | None),
        ("record_count", int),
        ("file_size_in_bytes", int),
        ("equality_ids", str | None),
        ("sort_order_id", int | None),
    ]
    assert list(get_type_hints(IcebergPartitionSpec).items()) == [("field_names", tuple[str, ...])]
    assert list(get_type_hints(IcebergPartition).items()) == [
        ("values", tuple[tuple[str, str | None], ...]),
        ("record_count", int),
        ("file_count", int),
        ("total_data_file_size_in_bytes", int),
        ("position_delete_record_count", int | None),
        ("position_delete_file_count", int | None),
        ("equality_delete_record_count", int | None),
        ("equality_delete_file_count", int | None),
        ("last_updated_at", datetime | None),
        ("last_updated_snapshot_id", int | None),
    ]
    assert list(get_type_hints(IcebergReference).items()) == [
        ("name", str),
        ("ref_type", str),
        ("snapshot_id", int),
        ("max_reference_age_in_ms", int | None),
        ("min_snapshots_to_keep", int | None),
        ("max_snapshot_age_in_ms", int | None),
    ]


def test_iceberg_public_contract_exports_exact_record_set() -> None:
    from aws_tui.domain import iceberg

    assert iceberg.__all__ == [
        "IcebergCoverage",
        "IcebergDataFile",
        "IcebergHistoryEntry",
        "IcebergInspection",
        "IcebergInspector",
        "IcebergManifest",
        "IcebergMetadataShapeError",
        "IcebergPartition",
        "IcebergPartitionSpec",
        "IcebergReference",
        "IcebergSnapshot",
        "quote_athena_identifier",
    ]


def test_iceberg_metadata_paths_and_complex_values_do_not_enter_reprs() -> None:
    manifest = IcebergManifest(
        path="s3://lake/metadata/manifest-secret.avro",
        length=1,
        partition_spec_id=2,
        added_snapshot_id=42,
        added_data_files_count=3,
        existing_data_files_count=4,
        deleted_data_files_count=5,
        partition_summaries="PARTITION_SUMMARY_SECRET",
    )
    data_file = IcebergDataFile(
        content=0,
        file_path="s3://lake/data/file-secret.parquet",
        file_format="PARQUET",
        spec_id=2,
        partition="PARTITION_SECRET",
        record_count=10,
        file_size_in_bytes=100,
        equality_ids="EQUALITY_IDS_SECRET",
        sort_order_id=None,
    )
    partition = IcebergPartition(
        values=(("region", "PARTITION_VALUE_SECRET"),),
        record_count=10,
        file_count=1,
        total_data_file_size_in_bytes=100,
        position_delete_record_count=None,
        position_delete_file_count=None,
        equality_delete_record_count=None,
        equality_delete_file_count=None,
        last_updated_at=NOW,
        last_updated_snapshot_id=42,
    )

    rendered = repr((manifest, data_file, partition))
    for marker in (
        "manifest-secret",
        "PARTITION_SUMMARY_SECRET",
        "file-secret",
        "PARTITION_SECRET",
        "EQUALITY_IDS_SECRET",
        "PARTITION_VALUE_SECRET",
    ):
        assert marker not in rendered


def test_quote_athena_identifier_doubles_hostile_quotes() -> None:
    assert quote_athena_identifier('catalog"name') == '"catalog""name"'


@pytest.mark.asyncio
async def test_inspector_quotes_every_hostile_table_identifier_component() -> None:
    columns = (
        "committed_at",
        "snapshot_id",
        "parent_id",
        "operation",
        "manifest_list",
        "summary",
    )
    runner = RecordingRunner(_query_result(columns, ()))
    context = QueryContext(
        'dev"profile',
        "us-east-1",
        "primary",
        'catalog"name',
        'database"name',
    )
    table = TableRef(
        'catalog"name',
        'database"name',
        'table"name',
        'dev"profile',
        "us-east-1",
    )

    await IcebergInspector(runner=runner, context=context).list_snapshots(table)

    assert 'FROM "catalog""name"."database""name"."table""name$snapshots"' in runner.sql


@pytest.mark.asyncio
async def test_inspector_quotes_identifiers_and_maps_snapshots() -> None:
    runner = RecordingRunner(
        _query_result(
            (
                "committed_at",
                "snapshot_id",
                "parent_id",
                "operation",
                "manifest_list",
                "summary",
            ),
            (
                (
                    "2026-07-26 12:30:00+00:00",
                    "42",
                    "41",
                    "append",
                    "s3://lake/metadata/snap-42.avro",
                    "{added-records=100, owner=analytics}",
                ),
            ),
        )
    )
    inspector = IcebergInspector(runner=runner, context=CONTEXT)

    rows = await inspector.list_snapshots(TABLE)

    assert runner.sql == (
        "SELECT committed_at, snapshot_id, parent_id, operation, manifest_list, summary "
        'FROM "AwsDataCatalog"."analytics"."order-events$snapshots" '
        "ORDER BY committed_at DESC LIMIT 101"
    )
    assert rows.rows == (
        IcebergSnapshot(
            committed_at=datetime(2026, 7, 26, 12, 30, tzinfo=UTC),
            snapshot_id=42,
            parent_id=41,
            operation="append",
            manifest_list="s3://lake/metadata/snap-42.avro",
            summary=(("added-records", "100"), ("owner", "analytics")),
        ),
    )
    assert runner.calls[0][3] == 101
    assert "order-events" not in runner.calls[0][2]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "suffix", "projection", "order_by", "limit"),
    [
        (
            "list_history",
            "history",
            "made_current_at, snapshot_id, parent_id, is_current_ancestor",
            "made_current_at DESC",
            100,
        ),
        (
            "list_manifests",
            "manifests",
            (
                "path, length, partition_spec_id, added_snapshot_id, "
                "added_data_files_count, existing_data_files_count, "
                "deleted_data_files_count, partition_summaries"
            ),
            "added_snapshot_id DESC, path",
            500,
        ),
        (
            "list_files",
            "files",
            (
                "content, file_path, file_format, spec_id, record_count, "
                "file_size_in_bytes, equality_ids, sort_order_id"
            ),
            "file_path",
            1000,
        ),
        (
            "list_refs",
            "refs",
            (
                "name, type, snapshot_id, max_reference_age_in_ms, "
                "min_snapshots_to_keep, max_snapshot_age_in_ms"
            ),
            "name",
            100,
        ),
    ],
)
async def test_inspector_uses_exact_projection_order_and_hard_limit(
    method: str,
    suffix: str,
    projection: str,
    order_by: str,
    limit: int,
) -> None:
    runner = RecordingRunner(
        _query_result(
            tuple(column.strip() for column in projection.split(",")),
            (),
        )
    )
    inspector = IcebergInspector(runner=runner, context=CONTEXT)

    assert (await getattr(inspector, method)(TABLE)).rows == ()

    assert runner.sql == (
        f"SELECT {projection} "
        f'FROM "AwsDataCatalog"."analytics"."order-events${suffix}" '
        f"ORDER BY {order_by} LIMIT {limit + 1}"
    )
    assert runner.calls[0][3] == limit + 1


@pytest.mark.asyncio
async def test_inspector_maps_history_manifests_files_and_refs_strictly() -> None:
    cases = (
        (
            "list_history",
            _query_result(
                ("made_current_at", "snapshot_id", "parent_id", "is_current_ancestor"),
                (("2026-07-26 00:00:00.000 UTC", "42", None, "true"),),
            ),
            IcebergHistoryEntry(NOW, 42, None, True),
        ),
        (
            "list_manifests",
            _query_result(
                (
                    "path",
                    "length",
                    "partition_spec_id",
                    "added_snapshot_id",
                    "added_data_files_count",
                    "existing_data_files_count",
                    "deleted_data_files_count",
                    "partition_summaries",
                ),
                (("s3://lake/m.avro", "10", "2", "42", "3", "4", "5", "summary"),),
            ),
            IcebergManifest("s3://lake/m.avro", 10, 2, 42, 3, 4, 5, "summary"),
        ),
        (
            "list_files",
            _query_result(
                (
                    "content",
                    "file_path",
                    "file_format",
                    "spec_id",
                    "record_count",
                    "file_size_in_bytes",
                    "equality_ids",
                    "sort_order_id",
                ),
                (("0", "s3://lake/f.parquet", "PARQUET", "2", "7", "8", None, None),),
            ),
            IcebergDataFile(0, "s3://lake/f.parquet", "PARQUET", 2, None, 7, 8, None, None),
        ),
        (
            "list_refs",
            _query_result(
                (
                    "name",
                    "type",
                    "snapshot_id",
                    "max_reference_age_in_ms",
                    "min_snapshots_to_keep",
                    "max_snapshot_age_in_ms",
                ),
                (("main", "BRANCH", "42", None, "2", "86400000"),),
            ),
            IcebergReference("main", "BRANCH", 42, None, 2, 86400000),
        ),
    )

    for method, result, expected in cases:
        inspector = IcebergInspector(runner=RecordingRunner(result), context=CONTEXT)
        assert (await getattr(inspector, method)(TABLE)).rows == (expected,)


@pytest.mark.asyncio
async def test_files_of_an_unpartitioned_table_are_read_without_a_partition_column() -> None:
    """The files query selected ``partition``, which ``$files`` has only for a partitioned table.

    On an unpartitioned table Athena rejects a query for a column that is not
    there, so the Files pane showed an error for every unpartitioned table.
    """
    columns = (
        "content",
        "file_path",
        "file_format",
        "spec_id",
        "record_count",
        "file_size_in_bytes",
        "equality_ids",
        "sort_order_id",
    )
    runner = RecordingRunner(
        _query_result(
            columns, (("0", "s3://lake/f.parquet", "PARQUET", "0", "7", "8", None, None),)
        )
    )

    files = await IcebergInspector(runner=runner, context=CONTEXT).list_files(TABLE)

    assert "partition" not in runner.sql
    assert files.rows == (
        IcebergDataFile(0, "s3://lake/f.parquet", "PARQUET", 0, None, 7, 8, None, None),
    )


_PARTITION_COLUMNS = (
    "partition",
    "spec_id",
    "record_count",
    "file_count",
    "total_data_file_size_in_bytes",
    "position_delete_record_count",
    "position_delete_file_count",
    "equality_delete_record_count",
    "equality_delete_file_count",
    "last_updated_at",
    "last_updated_snapshot_id",
)


@pytest.mark.asyncio
async def test_partitions_derive_dynamic_spec_and_validate_fixed_metrics() -> None:
    result = _query_result(
        _PARTITION_COLUMNS,
        (
            (
                "{event_date=2026-07-26, region_bucket=7}",
                "3",
                "10",
                "2",
                "1024",
                None,
                "0",
                None,
                "0",
                "2026-07-26T00:00:00Z",
                "42",
            ),
        ),
    )
    result = BoundedQueryResult(
        result.detail,
        (
            ResultColumn(
                "partition",
                "row(event_date date, region_bucket integer)",
                "NULLABLE",
            ),
            *result.columns[1:],
        ),
        result.rows,
    )
    runner = RecordingRunner(result)
    inspector = IcebergInspector(runner=runner, context=CONTEXT)

    rows = await inspector.list_partitions(TABLE)

    assert rows.rows == (
        IcebergPartition(
            values=(("event_date", "2026-07-26"), ("region_bucket", "7")),
            record_count=10,
            file_count=2,
            total_data_file_size_in_bytes=1024,
            position_delete_record_count=None,
            position_delete_file_count=0,
            equality_delete_record_count=None,
            equality_delete_file_count=0,
            last_updated_at=NOW,
            last_updated_snapshot_id=42,
        ),
    )
    assert runner.calls[0][0].endswith(
        'FROM "AwsDataCatalog"."analytics"."order-events$partitions" LIMIT 501'
    )
    assert all(call[3] == 501 for call in runner.calls)


@pytest.mark.asyncio
async def test_partitions_accept_official_iceberg_positional_struct_rendering() -> None:
    result = _query_result(
        _PARTITION_COLUMNS,
        (
            (
                "{2026-07-26, 7}",
                "3",
                "10",
                "2",
                "1024",
                None,
                "0",
                None,
                "0",
                "2026-07-26T00:00:00Z",
                "42",
            ),
        ),
    )
    result = BoundedQueryResult(
        result.detail,
        (
            ResultColumn(
                "partition",
                "row(event_date date, region_bucket integer)",
                "NULLABLE",
            ),
            *result.columns[1:],
        ),
        result.rows,
    )

    rows = await IcebergInspector(
        runner=RecordingRunner(result),
        context=CONTEXT,
    ).list_partitions(TABLE)

    assert rows.rows[0].values == (
        ("event_date", "2026-07-26"),
        ("region_bucket", "7"),
    )


@pytest.mark.asyncio
async def test_unpartitioned_table_omits_partition_and_spec_id() -> None:
    columns = tuple(
        column for column in _PARTITION_COLUMNS if column not in {"partition", "spec_id"}
    )
    result = _query_result(
        columns,
        (
            (
                "10",
                "2",
                "1024",
                None,
                "0",
                None,
                "0",
                "2026-07-26T00:00:00Z",
                "42",
            ),
        ),
    )
    inspector = IcebergInspector(runner=RecordingRunner(result), context=CONTEXT)

    assert (await inspector.list_partitions(TABLE)).rows == (
        IcebergPartition(
            values=(),
            record_count=10,
            file_count=2,
            total_data_file_size_in_bytes=1024,
            position_delete_record_count=None,
            position_delete_file_count=0,
            equality_delete_record_count=None,
            equality_delete_file_count=0,
            last_updated_at=NOW,
            last_updated_snapshot_id=42,
        ),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("partition_type", "partition_value"),
    [
        ("varchar", "{event_date=2026-07-26}"),
        ("row(event_date date, region_bucket integer)", "{event_date=2026-07-26}"),
        (
            "row(event_date date, region_bucket integer)",
            "{wrong_name=2026-07-26, region_bucket=7}",
        ),
        ("row(event_date date)", "RESULT_VALUE_SECRET"),
    ],
)
async def test_partitions_fail_closed_on_malformed_struct_metadata(
    partition_type: str,
    partition_value: str,
) -> None:
    result = _query_result(
        _PARTITION_COLUMNS,
        (
            (
                partition_value,
                "3",
                "10",
                "2",
                "1024",
                None,
                "0",
                None,
                "0",
                "2026-07-26T00:00:00Z",
                "42",
            ),
        ),
    )
    result = BoundedQueryResult(
        result.detail,
        (
            ResultColumn("partition", partition_type, "NULLABLE"),
            *result.columns[1:],
        ),
        result.rows,
    )

    with pytest.raises(IcebergMetadataShapeError):
        await IcebergInspector(
            runner=RecordingRunner(result),
            context=CONTEXT,
        ).list_partitions(TABLE)


@pytest.mark.asyncio
async def test_partitions_validate_spec_id_without_exposing_it_as_a_partition_field() -> None:
    result = _query_result(
        _PARTITION_COLUMNS,
        (
            (
                "{event_date=2026-07-26}",
                "not-an-integer",
                "10",
                "2",
                "1024",
                None,
                "0",
                None,
                "0",
                "2026-07-26T00:00:00Z",
                "42",
            ),
        ),
    )
    result = BoundedQueryResult(
        result.detail,
        (
            ResultColumn("partition", "row(event_date date)", "NULLABLE"),
            *result.columns[1:],
        ),
        result.rows,
    )

    with pytest.raises(IcebergMetadataShapeError):
        await IcebergInspector(
            runner=RecordingRunner(result),
            context=CONTEXT,
        ).list_partitions(TABLE)


@pytest.mark.asyncio
async def test_partitions_reject_missing_fixed_metric_column() -> None:
    columns = tuple(column for column in _PARTITION_COLUMNS if column != "last_updated_snapshot_id")
    runner = RecordingRunner(_query_result(columns, (tuple("1" for _ in columns),)))
    inspector = IcebergInspector(runner=runner, context=CONTEXT)

    with pytest.raises(
        IcebergMetadataShapeError,
        match="last_updated_snapshot_id",
    ):
        await inspector.list_partitions(TABLE)


@pytest.mark.asyncio
async def test_inspector_rejects_missing_columns_and_invalid_typed_values() -> None:
    missing = RecordingRunner(
        _query_result(
            ("snapshot_id",),
            (("42",),),
        )
    )
    invalid = RecordingRunner(
        _query_result(
            (
                "committed_at",
                "snapshot_id",
                "parent_id",
                "operation",
                "manifest_list",
                "summary",
            ),
            (("not-a-date", "forty-two", None, "append", "path", "{}"),),
        )
    )

    with pytest.raises(IcebergMetadataShapeError, match="committed_at"):
        await IcebergInspector(runner=missing, context=CONTEXT).list_snapshots(TABLE)
    with pytest.raises(IcebergMetadataShapeError, match="metadata value"):
        await IcebergInspector(runner=invalid, context=CONTEXT).list_snapshots(TABLE)


@pytest.mark.asyncio
async def test_metadata_shape_failure_excludes_result_values_from_crash_surfaces(
    tmp_path: Path,
) -> None:
    marker = "RESULT_ROW_SECRET_7F4C2A9D"
    runner = RecordingRunner(
        _query_result(
            (
                "committed_at",
                "snapshot_id",
                "parent_id",
                "operation",
                "manifest_list",
                "summary",
            ),
            (("not-a-date", marker, None, "append", marker, "{}"),),
        )
    )

    with pytest.raises(IcebergMetadataShapeError) as raised:
        await IcebergInspector(runner=runner, context=CONTEXT).list_snapshots(TABLE)

    production_traceback = raised.value.__traceback__
    while (
        production_traceback is not None
        and "/src/aws_tui/" not in production_traceback.tb_frame.f_code.co_filename
    ):
        production_traceback = production_traceback.tb_next
    error = raised.value.with_traceback(production_traceback)
    captured = "".join(
        TracebackException.from_exception(
            error,
            capture_locals=True,
        ).format()
    )
    crash_path = CrashDump(base_dir=tmp_path / "crash").write(exc=error)
    assert marker not in captured
    assert marker not in crash_path.read_text(encoding="utf-8")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field",
    ["connection_name", "region", "catalog_name", "database_name"],
)
async def test_inspector_rejects_each_cross_context_table_identity_without_query(
    field: str,
) -> None:
    runner = RecordingRunner()
    inspector = IcebergInspector(runner=runner, context=CONTEXT)
    values = {
        "catalog_name": TABLE.catalog_name,
        "database_name": TABLE.database_name,
        "table_name": TABLE.table_name,
        "connection_name": TABLE.connection_name,
        "region": TABLE.region,
    }
    values[field] = f"other-{field}"
    other = TableRef(**values)

    with pytest.raises(ValidationError, match="active query context"):
        await inspector.list_snapshots(other)

    assert runner.calls == []


@pytest.mark.asyncio
async def test_inspector_propagates_runner_cancellation_without_retry() -> None:
    runner = RecordingRunner(error=AthenaQueryCancelledError("Athena query was cancelled"))
    inspector = IcebergInspector(runner=runner, context=CONTEXT)

    with pytest.raises(AthenaQueryCancelledError):
        await inspector.list_snapshots(TABLE)

    assert len(runner.calls) == 1


@pytest.mark.parametrize(
    ("foreign", "why"),
    [
        (
            TableRef("OtherCatalog", "analytics", "order-events", "dev", "us-east-1"),
            "catalog",
        ),
        (TableRef("AwsDataCatalog", "finance", "payroll", "dev", "us-east-1"), "database"),
        (
            TableRef("AwsDataCatalog", "analytics", "order-events", "other", "us-east-1"),
            "connection",
        ),
        (
            TableRef("AwsDataCatalog", "analytics", "order-events", "dev", "eu-west-1"),
            "region",
        ),
    ],
)
@pytest.mark.parametrize("method", ["list_partitions"])
@pytest.mark.asyncio
async def test_partition_queries_reject_a_table_outside_the_active_context(
    foreign: TableRef, why: str, method: str
) -> None:
    """`_partition_result` guards its input; that guard was pinned by nothing.

    `_inspect`'s identical `_validate_table` call IS covered, so the protection
    looked tested. Deleting the one in `_partition_result` left the whole repo
    suite green while a foreign `TableRef` built and submitted
    `SELECT * FROM "AwsDataCatalog"."finance"."payroll$partitions" LIMIT 501`
    through the CURRENT connection's workgroup — reading another catalog's
    metadata under this connection's credentials.
    """
    runner = RecordingRunner(_query_result(("a",), ()))
    inspector = IcebergInspector(runner=runner, context=CONTEXT)

    with pytest.raises(ValidationError):
        await getattr(inspector, method)(foreign)

    assert runner.calls == [], f"a query was submitted for a foreign {why}: {runner.calls!r}"


@pytest.mark.parametrize("method", ["list_partitions"])
@pytest.mark.asyncio
async def test_partition_queries_submit_for_a_table_in_the_active_context(method: str) -> None:
    """Positive control: the guard must not reject the legitimate case.

    Asserts only that the guard let the call through to a submitted query —
    row-shape mapping is a separate concern with its own tests, so a mapper
    error here is tolerated on purpose.
    """
    runner = RecordingRunner(_query_result(("a",), ()))
    inspector = IcebergInspector(runner=runner, context=CONTEXT)

    with contextlib.suppress(IcebergMetadataShapeError):
        await getattr(inspector, method)(TABLE)

    assert runner.calls, "the guard rejected a table that matches the active context"
    assert "$partitions" in runner.sql


def test_a_deeply_nested_partition_struct_is_rejected_not_a_crash() -> None:
    """``RecursionError`` is not a ``SqlglotError`` and escaped the handler.

    ``sqlglot`` recurses over nested ``struct<...>``, so a sufficiently nested
    type blew the stack past ``except (SqlglotError, TypeError, ValueError)``
    and out of the domain layer as an unhandled crash -- a crash dump where the
    surrounding code is written to surface a message. Same guard as
    ``sql_policy._parse``/``_tokenize``. Reaching it needs implausible Athena
    ``$partitions`` metadata, so this pins the hardening, not a live defect.
    """
    deeply_nested = "struct<a:" * 200 + "int" + ">" * 200

    with pytest.raises(IcebergMetadataShapeError, match="nested too deeply"):
        _partition_field_names(deeply_nested)


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [0, 99, 100, 101])
async def test_snapshot_coverage_boundary(count: int) -> None:
    from dataclasses import replace

    result = _query_result(
        ("committed_at", "snapshot_id", "parent_id", "operation", "manifest_list", "summary"),
        tuple(
            ("2026-07-26 00:00:00 UTC", str(i), None, "append", "s3://m", "{}")
            for i in range(count)
        ),
    )
    # Old bounded results have no exhaustion field; set evidence when available.
    if hasattr(result, "source_exhausted"):
        result = replace(result, source_exhausted=True)
    runner = RecordingRunner(result)
    inspected = await IcebergInspector(runner=runner, context=CONTEXT).list_snapshots(TABLE)
    assert inspected.coverage.status == ("truncated" if count > 100 else "complete")
    assert inspected.coverage.row_limit == 100
    assert inspected.coverage.collection == "snapshots"
    assert inspected.coverage.table_ref == TABLE
    assert len(inspected.rows) == min(count, 100)
    assert runner.calls[0][3] == 101
    assert runner.sql.endswith("LIMIT 101")


_COVERAGE_FIXTURES = {
    "snapshots": (
        100,
        "committed_at snapshot_id parent_id operation manifest_list summary",
        ("2026-07-26 00:00:00 UTC", "1", None, "append", "s3://m", "{}"),
    ),
    "history": (
        100,
        "made_current_at snapshot_id parent_id is_current_ancestor",
        ("2026-07-26 00:00:00 UTC", "1", None, "true"),
    ),
    "manifests": (
        500,
        "path length partition_spec_id added_snapshot_id added_data_files_count existing_data_files_count deleted_data_files_count partition_summaries",
        ("s3://m", "1", "0", "1", "1", "0", "0", None),
    ),
    "files": (
        1000,
        "content file_path file_format spec_id record_count file_size_in_bytes equality_ids sort_order_id",
        ("0", "s3://f", "PARQUET", "0", "1", "1", None, None),
    ),
    "partitions": (
        500,
        "record_count file_count total_data_file_size_in_bytes position_delete_record_count position_delete_file_count equality_delete_record_count equality_delete_file_count last_updated_at last_updated_snapshot_id",
        ("1", "1", "1", None, None, None, None, None, None),
    ),
    "refs": (
        100,
        "name type snapshot_id max_reference_age_in_ms min_snapshots_to_keep max_snapshot_age_in_ms",
        ("main", "BRANCH", "1", None, None, None),
    ),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("view", list(_COVERAGE_FIXTURES))
@pytest.mark.parametrize("offset", [-10000, -1, 0, 1])
async def test_all_collection_coverage_boundaries(view, offset) -> None:
    from dataclasses import replace

    cap, columns, row = _COVERAGE_FIXTURES[view]
    count = max(0, cap + offset)
    result = _query_result(tuple(columns.split()), (row,) * count)
    if hasattr(result, "source_exhausted"):
        result = replace(result, source_exhausted=True)
    runner = RecordingRunner(result)
    inspected = await getattr(IcebergInspector(runner=runner, context=CONTEXT), f"list_{view}")(
        TABLE
    )
    assert inspected.coverage.status == ("truncated" if count > cap else "complete")
    assert inspected.coverage.row_limit == cap
    assert inspected.coverage.collection == view
    assert inspected.coverage.table_ref == TABLE
    assert len(inspected.rows) == min(count, cap)
    assert runner.calls[0][3] == cap + 1
    assert runner.sql.endswith(f"LIMIT {cap + 1}")


@pytest.mark.asyncio
@pytest.mark.parametrize("view", list(_COVERAGE_FIXTURES))
async def test_missing_exhaustion_evidence_is_unknown(view) -> None:
    _, columns, row = _COVERAGE_FIXTURES[view]
    runner = RecordingRunner(_query_result(tuple(columns.split()), (row,)))
    inspected = await getattr(IcebergInspector(runner=runner, context=CONTEXT), f"list_{view}")(
        TABLE
    )
    assert inspected.coverage.status == "unknown"


@pytest.mark.asyncio
@pytest.mark.parametrize("view", list(_COVERAGE_FIXTURES))
async def test_sentinel_is_trimmed_before_mapping(view) -> None:
    cap, columns, row = _COVERAGE_FIXTURES[view]
    runner = RecordingRunner(_query_result(tuple(columns.split()), (row,) * cap + (("invalid",),)))
    inspected = await getattr(IcebergInspector(runner=runner, context=CONTEXT), f"list_{view}")(
        TABLE
    )
    assert inspected.coverage.status == "truncated"
    assert len(inspected.rows) == cap


@pytest.mark.asyncio
@pytest.mark.parametrize("view", list(_COVERAGE_FIXTURES))
async def test_inspector_rejects_over_bound_result(view) -> None:
    cap, columns, row = _COVERAGE_FIXTURES[view]
    runner = RecordingRunner(_query_result(tuple(columns.split()), (row,) * (cap + 2)))
    with pytest.raises(IcebergMetadataShapeError):
        await getattr(IcebergInspector(runner=runner, context=CONTEXT), f"list_{view}")(TABLE)


@pytest.mark.asyncio
@pytest.mark.parametrize("changes", [{"source_exhausted": "true"}, {"columns": None}, {"rows": []}])
async def test_inspector_rejects_malformed_bounded_evidence(changes) -> None:
    from dataclasses import replace

    _, columns, row = _COVERAGE_FIXTURES["snapshots"]
    result = replace(_query_result(tuple(columns.split()), (row,)), **changes)
    with pytest.raises(IcebergMetadataShapeError):
        await IcebergInspector(runner=RecordingRunner(result), context=CONTEXT).list_snapshots(
            TABLE
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("exhausted", [True, False, None])
async def test_exact_cap_needs_exhaustion_evidence_and_is_never_truncated(exhausted) -> None:
    from dataclasses import replace

    cap, columns, row = _COVERAGE_FIXTURES["snapshots"]
    result = replace(
        _query_result(tuple(columns.split()), (row,) * cap), source_exhausted=exhausted
    )
    inspected = await IcebergInspector(
        runner=RecordingRunner(result), context=CONTEXT
    ).list_snapshots(TABLE)
    assert inspected.coverage.status == ("complete" if exhausted is True else "unknown")


def test_coverage_and_inspection_are_frozen_slot_values() -> None:
    from aws_tui.domain.iceberg import IcebergCoverage, IcebergInspection

    coverage = IcebergCoverage("complete", 100, "snapshots", TABLE)
    inspection = IcebergInspection((), coverage)
    assert hasattr(coverage, "__slots__")
    assert hasattr(inspection, "__slots__")
    with pytest.raises(FrozenInstanceError):
        coverage.status = "unknown"
    with pytest.raises(FrozenInstanceError):
        inspection.rows = ()


def test_partition_values_with_an_apostrophe_or_an_empty_value_are_read() -> None:
    """A partition value with an apostrophe, or an empty one, failed the whole partition page.

    A quote opened a quoted section anywhere in a value, so ``O'Brien`` never closed; an empty
    value was refused. An apostrophe inside an unquoted value is a character, and an empty named
    value is a legal partition value.
    """
    from aws_tui.domain import iceberg

    assert iceberg._partition_values("{name=O'Brien}", ("name",)) == (("name", "O'Brien"),)
    assert iceberg._partition_values("{dt=}", ("dt",)) == (("dt", ""),)
    assert iceberg._partition_values("{dt='2024-01-01'}", ("dt",)) == (("dt", "'2024-01-01'"),)


@pytest.mark.parametrize(
    ("rendered", "expected"),
    [
        ("{name=Smith, John, region=7}", (("name", "Smith, John"), ("region", "7"))),
        ("{name=a(b, region=7}", (("name", "a(b"), ("region", "7"))),
        ("{name=x]y}z, region=)}", (("name", "x]y}z"), ("region", ")"))),
        ("{name=[1, 2], region={3}", (("name", "[1, 2]"), ("region", "{3"))),
        ("{name=a=b, c, region=null}", (("name", "a=b, c"), ("region", None))),
        ("{name=it's, \"quoted, region=}", (("name", "it's, \"quoted"), ("region", ""))),
    ],
)
def test_partition_value_with_a_comma_or_a_bracket_is_read(
    rendered: str, expected: tuple[tuple[str, str | None], ...]
) -> None:
    """One value with a comma or a bracket failed the whole partitions inspection.

    Athena renders the partition struct as ``{name=value, ...}`` without quoting the values,
    and the reader split it on commas and counted brackets. Partition values are scalars, so
    the reader now splits at the known field names instead.
    """
    from aws_tui.domain import iceberg

    assert iceberg._partition_values(rendered, ("name", "region")) == expected


def _partition_rows_result(partition_type: str, *rendered: str) -> BoundedQueryResult:
    result = _query_result(
        _PARTITION_COLUMNS,
        tuple(
            (
                value,
                "3",
                "10",
                "2",
                "1024",
                None,
                "0",
                None,
                "0",
                "2026-07-26T00:00:00Z",
                "42",
            )
            for value in rendered
        ),
    )
    return BoundedQueryResult(
        result.detail,
        (ResultColumn("partition", partition_type, "NULLABLE"), *result.columns[1:]),
        result.rows,
    )


@pytest.mark.asyncio
async def test_partitions_list_reads_a_value_with_a_comma_and_a_bracket() -> None:
    result = _partition_rows_result(
        "row(customer varchar, region_bucket integer)",
        "{customer=Smith, John (Ltd.), region_bucket=7}",
        "{customer=plain, region_bucket=8}",
    )

    rows = await IcebergInspector(runner=RecordingRunner(result), context=CONTEXT).list_partitions(
        TABLE
    )

    assert [row.values for row in rows.rows] == [
        (("customer", "Smith, John (Ltd.)"), ("region_bucket", "7")),
        (("customer", "plain"), ("region_bucket", "8")),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "rendered",
    [
        "{name=x}",
        "{region=7, name=x}",
        "{name=x region=7}",
        "{other=x, region=7}",
        "{x, y, z}",
        "{x, }",
    ],
)
async def test_partition_values_that_do_not_match_the_spec_still_fail_closed(
    rendered: str,
) -> None:
    result = _partition_rows_result("row(name varchar, region integer)", rendered)

    with pytest.raises(IcebergMetadataShapeError, match="invalid Iceberg metadata value"):
        await IcebergInspector(runner=RecordingRunner(result), context=CONTEXT).list_partitions(
            TABLE
        )
