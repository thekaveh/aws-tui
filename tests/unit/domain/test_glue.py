"""Contract tests for the paginated AWS Glue domain client."""

from __future__ import annotations

import asyncio
import traceback
from dataclasses import FrozenInstanceError, fields, is_dataclass
from datetime import UTC, datetime
from pathlib import Path
from traceback import TracebackException
from types import SimpleNamespace
from typing import cast
from unittest.mock import call, patch

import botocore.exceptions
import pytest

from aws_tui.domain.data_catalog import (
    Column,
    ColumnStatistics,
    DatabaseRef,
    DatabaseSummary,
    PartitionSummary,
    StorageDescriptor,
    TableDetail,
    TableFormat,
    TableRef,
    TableSummary,
    detect_table_format,
)
from aws_tui.domain.filesystem import (
    AuthRequiredError,
    NotFoundError,
    PermissionDeniedError,
    ProviderError,
    ProviderUnreachableError,
    ThrottledError,
    ValidationError,
)
from aws_tui.domain.glue import (
    GlueClient,
    GlueCrawlerDetail,
    GlueCrawlerMetrics,
    GlueCrawlerSummary,
    GlueJobRunSummary,
    GlueJobSummary,
    LakeFormationPermissionError,
    map_glue_error,
    raise_mapped_glue_error,
)
from aws_tui.infra.aws_session import AwsSession
from aws_tui.infra.connection_resolver import Connection
from aws_tui.infra.crash_dump import CrashDump
from tests.unit.domain._fake_aws_client import FakeAwsClient, FakeAwsSession

pytestmark = pytest.mark.unit

NOW = datetime(2026, 7, 25, 12, 0, tzinfo=UTC)
_PROVIDER_MESSAGE_SECRET = "GLUE_PROVIDER_MESSAGE_SECRET_7F4C2A9D"
_PROVIDER_RESPONSE_SECRET = "GLUE_PROVIDER_RESPONSE_SECRET_7F4C2A9D"
_PROVIDER_VALUE_SECRET = "GLUE_PROVIDER_VALUE_SECRET_7F4C2A9D"
_CRAWLER_CORE_SECRET = "GLUE_CRAWLER_CORE_SECRET_7F4C2A9D"
_CRAWLER_TAG_SECRET = "GLUE_CRAWLER_TAG_SECRET_7F4C2A9D"
_CRAWLER_METRICS_SECRET = "GLUE_CRAWLER_METRICS_SECRET_7F4C2A9D"
_CALLER_IDENTITY_SECRET = "GLUE_CALLER_IDENTITY_SECRET_7F4C2A9D"


class _SecretValue:
    def __str__(self) -> str:
        return _PROVIDER_VALUE_SECRET

    def __repr__(self) -> str:
        return _PROVIDER_VALUE_SECRET


class _UnformattableSecretValue:
    def __str__(self) -> str:
        raise AssertionError("raw provider values must not be formatted")

    def __repr__(self) -> str:
        return _PROVIDER_VALUE_SECRET


class _HostileResponseClientError(botocore.exceptions.ClientError):
    def __init__(self, operation: str, response_error: Exception) -> None:
        self.response_error = response_error
        super().__init__(
            {
                "Error": {
                    "Code": "AccessDeniedException",
                    "Message": _PROVIDER_MESSAGE_SECRET,
                },
                "ResponseMetadata": {"RequestId": _PROVIDER_RESPONSE_SECRET},
            },
            operation,
        )

    @property
    def response(self) -> object:
        raise self.response_error

    @response.setter
    def response(self, value: object) -> None:
        del value


def _connection(*, region: str = "us-east-1") -> Connection:
    return Connection(
        name="dev",
        kind="aws",
        region=region,
        source="profile",
        profile="dev",
    )


def _client(
    *,
    glue: FakeAwsClient | None = None,
    sts: FakeAwsClient | None = None,
    region: str = "us-east-1",
) -> tuple[GlueClient, FakeAwsClient, FakeAwsClient, FakeAwsSession]:
    glue = glue or FakeAwsClient()
    sts = sts or FakeAwsClient()
    session = FakeAwsSession({"glue": glue, "sts": sts})
    client = GlueClient(
        aws_session=cast(AwsSession, session),
        connection=_connection(region=region),
    )
    return client, glue, sts, session


def _client_error(
    code: str,
    message: str = "request failed",
    *,
    operation: str = "GetJobs",
    service: str | None = None,
) -> botocore.exceptions.ClientError:
    error: dict[str, str] = {"Code": code, "Message": message}
    if service is not None:
        error["Service"] = service
    return botocore.exceptions.ClientError(
        {
            "Error": error,
            "ResponseMetadata": {"HTTPStatusCode": 400},
        },
        operation,
    )


def _crawler(
    name: str = "events-crawler",
    *,
    state: str = "READY",
) -> dict[str, object]:
    return {
        "Name": name,
        "State": state,
        "Role": "arn:aws:iam::123456789012:role/GlueCrawler",
        "DatabaseName": "analytics",
        "Schedule": {"ScheduleExpression": "cron(0 2 * * ? *)"},
    }


def test_glue_records_are_frozen_slot_dataclasses_with_exact_fields() -> None:
    record_types = (
        GlueJobSummary,
        GlueJobRunSummary,
        GlueCrawlerSummary,
        GlueCrawlerMetrics,
        GlueCrawlerDetail,
    )
    assert all(is_dataclass(record_type) for record_type in record_types)
    assert all(hasattr(record_type, "__slots__") for record_type in record_types)
    assert [field.name for field in fields(GlueJobSummary)] == [
        "name",
        "description",
        "role",
        "glue_version",
        "command_name",
        "script_location",
        "worker_type",
        "worker_count",
        "timeout_minutes",
        "max_retries",
        "default_arguments",
    ]

    summary = GlueCrawlerSummary("crawler", "READY", "role", None, None)
    with pytest.raises(FrozenInstanceError):
        summary.state = "RUNNING"  # type: ignore[misc]


async def test_list_databases_page_maps_optional_fields_and_opaque_token() -> None:
    client, glue, _, _ = _client()
    glue.get_databases.return_value = {
        "DatabaseList": [
            {
                "Name": "analytics",
                "Description": "curated data",
                "LocationUri": "s3://lake/analytics/",
                "CreateTime": NOW,
            },
            {"Name": "scratch"},
        ],
        "NextToken": "page-2",
    }

    rows, token = await client.list_databases_page(start_token="opaque")

    assert rows == [
        DatabaseSummary(
            DatabaseRef("AwsDataCatalog", "analytics", "dev", "us-east-1"),
            "curated data",
            "s3://lake/analytics/",
            NOW,
        ),
        DatabaseSummary(
            DatabaseRef("AwsDataCatalog", "scratch", "dev", "us-east-1"),
            None,
            None,
            None,
        ),
    ]
    assert token == "page-2"
    glue.get_databases.assert_awaited_once_with(MaxResults=100, NextToken="opaque")


async def test_list_databases_page_omits_absent_token() -> None:
    client, glue, _, _ = _client()
    glue.get_databases.return_value = {"DatabaseList": []}

    await client.list_databases_page()

    glue.get_databases.assert_awaited_once_with(MaxResults=100)


async def test_list_databases_page_rejects_missing_required_database_list() -> None:
    client, glue, _, _ = _client()
    glue.get_databases.return_value = {}

    with pytest.raises(ValidationError, match="DatabaseList"):
        await client.list_databases_page()


async def test_list_tables_page_maps_context_and_next_token() -> None:
    client, glue, _, _ = _client()
    glue.get_tables.return_value = {
        "TableList": [
            {
                "Name": "events",
                "DatabaseName": "analytics",
                "Description": "curated events",
                "Owner": "data-platform",
                "TableType": "EXTERNAL_TABLE",
                "CreateTime": NOW,
                "UpdateTime": NOW,
            }
        ],
        "NextToken": "page-2",
    }

    rows, token = await client.list_tables_page("analytics")

    assert rows == [
        TableSummary(
            TableRef("AwsDataCatalog", "analytics", "events", "dev", "us-east-1"),
            "curated events",
            "data-platform",
            "EXTERNAL_TABLE",
            NOW,
            NOW,
        )
    ]
    assert token == "page-2"
    glue.get_tables.assert_awaited_once_with(DatabaseName="analytics", MaxResults=100)


async def test_list_tables_page_passes_token_without_none_keys() -> None:
    client, glue, _, _ = _client()
    glue.get_tables.return_value = {"TableList": []}

    await client.list_tables_page("analytics", start_token="opaque")

    glue.get_tables.assert_awaited_once_with(
        DatabaseName="analytics",
        MaxResults=100,
        NextToken="opaque",
    )


async def test_get_table_maps_columns_storage_redacted_parameters_and_iceberg_format() -> None:
    client, glue, _, _ = _client()
    ref = TableRef("AwsDataCatalog", "analytics", "events", "dev", "us-east-1")
    glue.get_table.return_value = {
        "Table": {
            "Name": "events",
            "DatabaseName": "analytics",
            "Description": "event stream",
            "Owner": "platform",
            "TableType": "EXTERNAL_TABLE",
            "CreateTime": NOW,
            "UpdateTime": NOW,
            "Parameters": {
                "write.format.default": "parquet",
                "table_type": "ICEBERG",
                "classification": "iceberg",
            },
            "StorageDescriptor": {
                "Columns": [
                    {"Name": "event_id", "Type": "string", "Comment": "identifier"},
                    {"Name": "payload"},
                ],
                "Location": "s3://lake/events/",
                "InputFormat": "input",
                "OutputFormat": "output",
                "Compressed": True,
                "NumberOfBuckets": 8,
                "SerdeInfo": {"SerializationLibrary": "serde"},
            },
            "PartitionKeys": [{"Name": "event_date", "Type": "date"}],
        }
    }

    detail = await client.get_table(ref)

    assert detail == TableDetail(
        summary=TableSummary(
            ref=ref,
            description="event stream",
            owner="platform",
            table_type="EXTERNAL_TABLE",
            created_at=NOW,
            updated_at=NOW,
        ),
        columns=(
            Column("event_id", "string", "identifier", False),
            Column("payload", "", None, False),
        ),
        partition_keys=(Column("event_date", "date", None, True),),
        storage=StorageDescriptor(
            "s3://lake/events/",
            "input",
            "output",
            "serde",
            True,
            8,
        ),
        classification="iceberg",
        table_format=TableFormat.ICEBERG,
        parameters=(
            ("classification", "[REDACTED]"),
            ("table_type", "[REDACTED]"),
            ("write.format.default", "[REDACTED]"),
        ),
    )
    glue.get_table.assert_awaited_once_with(DatabaseName="analytics", Name="events")


@pytest.mark.parametrize(
    ("parameters", "input_format", "table_type", "expected"),
    [
        ({"tableType": "ICEBERG"}, None, "EXTERNAL_TABLE", TableFormat.ICEBERG),
        ({"classification": "hudi"}, None, "EXTERNAL_TABLE", TableFormat.HUDI),
        ({"spark.sql.sources.provider": "delta"}, None, "EXTERNAL_TABLE", TableFormat.DELTA),
        ({"classification": "parquet"}, "parquet-input", "EXTERNAL_TABLE", TableFormat.HIVE),
        ({}, "view-input", "VIRTUAL_VIEW", TableFormat.OTHER),
        ({}, None, "UNKNOWN", TableFormat.OTHER),
    ],
)
async def test_get_table_detects_supported_formats(
    parameters: dict[str, str],
    input_format: str | None,
    table_type: str,
    expected: TableFormat,
) -> None:
    client, glue, _, _ = _client()
    glue.get_table.return_value = {
        "Table": {
            "Name": "events",
            "Parameters": parameters,
            "TableType": table_type,
            "StorageDescriptor": {"InputFormat": input_format},
        }
    }

    detail = await client.get_table(
        TableRef("AwsDataCatalog", "analytics", "events", "dev", "us-east-1")
    )

    assert detail.table_format is expected


async def test_get_table_calls_central_detector_exactly_once() -> None:
    client, glue, _, _ = _client()
    glue.get_table.return_value = {
        "Table": {
            "Name": "events",
            "TableType": " EXTERNAL_TABLE ",
            "Parameters": {"classification": " iceberg "},
            "StorageDescriptor": {"InputFormat": " parquet-input "},
        }
    }

    with patch(
        "aws_tui.domain.glue.detect_table_format",
        wraps=detect_table_format,
    ) as detector:
        detail = await client.get_table(
            TableRef("AwsDataCatalog", "analytics", "events", "dev", "us-east-1")
        )

    assert detail.table_format is TableFormat.ICEBERG
    detector.assert_called_once_with(
        parameters={"classification": " iceberg "},
        input_format=" parquet-input ",
        table_type=" EXTERNAL_TABLE ",
    )


async def test_get_table_ignores_malformed_optional_fields_for_a_view() -> None:
    client, glue, _, _ = _client()
    glue.get_table.return_value = {
        "Table": {
            "Name": "events_view",
            "TableType": " VIRTUAL_VIEW ",
            "Parameters": ["not-a-mapping"],
            "StorageDescriptor": {
                "InputFormat": {"not": "a string"},
                "Compressed": "not-a-bool",
                "NumberOfBuckets": True,
                "Columns": {"not": "a-list"},
                "SerdeInfo": "not-a-mapping",
            },
            "PartitionKeys": "not-a-list",
        }
    }

    detail = await client.get_table(
        TableRef("AwsDataCatalog", "analytics", "events_view", "dev", "us-east-1")
    )

    assert detail.table_format is TableFormat.OTHER
    assert detail.parameters == ()
    assert detail.storage.input_format is None
    assert detail.partition_keys == ()


@pytest.mark.parametrize(
    ("nested_fields", "field_name"),
    [
        ({"Parameters": {"classification": ["ICEBERG"]}}, "string map"),
        ({"Parameters": {1: "iceberg"}}, "string map"),
        ({"StorageDescriptor": {"Columns": ["not-a-mapping"]}}, "Columns"),
        ({"StorageDescriptor": {"Columns": [{}]}}, "Name"),
        (
            {
                "StorageDescriptor": {
                    "Columns": [{"Name": "valid"}, "not-a-mapping"],
                }
            },
            "Columns",
        ),
        ({"PartitionKeys": ["not-a-mapping"]}, "PartitionKeys"),
        ({"PartitionKeys": [{}]}, "Name"),
        (
            {
                "PartitionKeys": [
                    {"Name": "valid", "Type": "string"},
                    {"Name": 42},
                ]
            },
            "Name",
        ),
    ],
)
async def test_get_table_rejects_malformed_entries_in_recognized_nested_containers(
    nested_fields: dict[str, object],
    field_name: str,
) -> None:
    client, glue, _, _ = _client()
    table: dict[str, object] = {"Name": "events", "TableType": "EXTERNAL_TABLE"}
    table.update(nested_fields)
    glue.get_table.return_value = {"Table": table}

    with pytest.raises(
        ValidationError,
        match=rf"malformed Glue response: .*{field_name}",
    ):
        await client.get_table(
            TableRef("AwsDataCatalog", "analytics", "events", "dev", "us-east-1")
        )


async def test_get_table_accepts_empty_recognized_nested_containers() -> None:
    client, glue, _, _ = _client()
    glue.get_table.return_value = {
        "Table": {
            "Name": "events",
            "TableType": "EXTERNAL_TABLE",
            "Parameters": {},
            "StorageDescriptor": {"Columns": []},
            "PartitionKeys": [],
        }
    }

    detail = await client.get_table(
        TableRef("AwsDataCatalog", "analytics", "events", "dev", "us-east-1")
    )

    assert detail.parameters == ()
    assert detail.columns == ()
    assert detail.partition_keys == ()


async def test_list_partitions_page_maps_one_page_and_omits_optional_token() -> None:
    client, glue, _, _ = _client()
    ref = TableRef("AwsDataCatalog", "analytics", "events", "dev", "us-east-1")
    glue.get_partitions.return_value = {
        "Partitions": [
            {
                "Values": ["2026-07-25", "12"],
                "CreationTime": NOW,
                "LastAccessTime": NOW,
                "StorageDescriptor": {"Location": "s3://lake/events/date=2026-07-25/"},
            },
            {},
        ],
        "NextToken": "next-partitions",
    }

    rows, token = await client.list_partitions_page(ref)

    assert rows == [
        PartitionSummary(
            ("2026-07-25", "12"),
            NOW,
            NOW,
            "s3://lake/events/date=2026-07-25/",
        ),
        PartitionSummary((), None, None, None),
    ]
    assert token == "next-partitions"
    glue.get_partitions.assert_awaited_once_with(
        DatabaseName="analytics",
        TableName="events",
    )


async def test_list_partitions_page_passes_only_opaque_token_when_present() -> None:
    client, glue, _, _ = _client()
    glue.get_partitions.return_value = {"Partitions": []}
    ref = TableRef("AwsDataCatalog", "analytics", "events", "dev", "us-east-1")

    await client.list_partitions_page(ref, start_token="opaque")

    glue.get_partitions.assert_awaited_once_with(
        DatabaseName="analytics",
        TableName="events",
        NextToken="opaque",
    )


async def test_get_column_statistics_batches_at_glue_limit_and_maps_values() -> None:
    client, glue, _, _ = _client()
    ref = TableRef("AwsDataCatalog", "analytics", "events", "dev", "us-east-1")
    columns = tuple(f"column_{index}" for index in range(101))
    glue.get_column_statistics_for_table.side_effect = [
        {
            "ColumnStatisticsList": [
                {
                    "ColumnName": "column_0",
                    "ColumnType": "bigint",
                    "AnalyzedTime": NOW,
                    "StatisticsData": {
                        "Type": "LONG",
                        "LongColumnStatisticsData": {
                            "NumberOfNulls": 2,
                            "MaximumValue": 99,
                            "MinimumValue": 1,
                        },
                    },
                }
            ]
        },
        {
            "ColumnStatisticsList": [
                {
                    "ColumnName": "column_100",
                    "ColumnType": "boolean",
                    "AnalyzedTime": NOW,
                    "StatisticsData": {
                        "Type": "BOOLEAN",
                        "BooleanColumnStatisticsData": {
                            "NumberOfTrues": 8,
                            "NumberOfFalses": 1,
                            "NumberOfNulls": 0,
                        },
                    },
                }
            ]
        },
    ]

    result = (await client.get_column_statistics(ref, columns)).rows

    assert result == (
        ColumnStatistics(
            "column_0",
            "bigint",
            NOW,
            (
                ("MaximumValue", "99"),
                ("MinimumValue", "1"),
                ("NumberOfNulls", "2"),
            ),
        ),
        ColumnStatistics(
            "column_100",
            "boolean",
            NOW,
            (
                ("NumberOfFalses", "1"),
                ("NumberOfNulls", "0"),
                ("NumberOfTrues", "8"),
            ),
        ),
    )
    assert glue.get_column_statistics_for_table.await_args_list == [
        call(
            DatabaseName="analytics",
            TableName="events",
            ColumnNames=list(columns[:100]),
        ),
        call(
            DatabaseName="analytics",
            TableName="events",
            ColumnNames=["column_100"],
        ),
    ]


async def test_get_column_statistics_keeps_earlier_batches_when_a_later_one_is_throttled() -> None:
    client, glue, _, _ = _client()
    ref = TableRef("AwsDataCatalog", "analytics", "events", "dev", "us-east-1")
    columns = tuple(f"column_{index}" for index in range(101))
    glue.get_column_statistics_for_table.side_effect = [
        {
            "ColumnStatisticsList": [
                {
                    "ColumnName": "column_0",
                    "ColumnType": "bigint",
                    "AnalyzedTime": NOW,
                    "StatisticsData": {
                        "Type": "LONG",
                        "LongColumnStatisticsData": {"NumberOfNulls": 2},
                    },
                }
            ]
        },
        _client_error("ThrottlingException", operation="GetColumnStatisticsForTable"),
    ]

    result = await client.get_column_statistics(ref, columns)

    assert result.rows == (ColumnStatistics("column_0", "bigint", NOW, (("NumberOfNulls", "2"),)),)
    # The first batch returned one of its 100 columns, and the failed batch held the 101st.
    assert result.incomplete_reason == "100 of 101 columns could not be loaded"
    assert glue.get_column_statistics_for_table.await_count == 2


async def test_get_column_statistics_first_batch_throttle_still_raises() -> None:
    client, glue, _, _ = _client()
    ref = TableRef("AwsDataCatalog", "analytics", "events", "dev", "us-east-1")
    glue.get_column_statistics_for_table.side_effect = _client_error(
        "ThrottlingException", operation="GetColumnStatisticsForTable"
    )

    with pytest.raises(ThrottledError):
        await client.get_column_statistics(ref, ("column_0",))


async def test_get_column_statistics_with_no_columns_makes_no_request() -> None:
    client, glue, _, _ = _client()
    ref = TableRef("AwsDataCatalog", "analytics", "events", "dev", "us-east-1")

    assert (await client.get_column_statistics(ref, ())).rows == ()
    glue.get_column_statistics_for_table.assert_not_awaited()


async def test_get_column_statistics_accepts_empty_glue_column_type() -> None:
    client, glue, _, _ = _client()
    ref = TableRef("AwsDataCatalog", "analytics", "events", "dev", "us-east-1")
    glue.get_column_statistics_for_table.return_value = {
        "ColumnStatisticsList": [
            {
                "ColumnName": "untyped",
                "ColumnType": "",
                "AnalyzedTime": NOW,
                "StatisticsData": {
                    "Type": "STRING",
                    "StringColumnStatisticsData": {
                        "NumberOfNulls": 0,
                    },
                },
            }
        ],
    }

    result = (await client.get_column_statistics(ref, ("untyped",))).rows

    assert result == (
        ColumnStatistics(
            "untyped",
            "",
            NOW,
            (("NumberOfNulls", "0"),),
        ),
    )


@pytest.mark.parametrize("column_type", [None, 1, False, object()])
async def test_get_column_statistics_rejects_missing_or_non_string_column_type(
    column_type: object,
) -> None:
    client, glue, _, _ = _client()
    ref = TableRef("AwsDataCatalog", "analytics", "events", "dev", "us-east-1")
    item: dict[str, object] = {
        "ColumnName": "invalid",
        "AnalyzedTime": NOW,
        "StatisticsData": {
            "Type": "STRING",
            "StringColumnStatisticsData": {},
        },
    }
    if column_type is not None:
        item["ColumnType"] = column_type
    glue.get_column_statistics_for_table.return_value = {
        "ColumnStatisticsList": [item],
    }

    with pytest.raises(ValidationError):
        await client.get_column_statistics(ref, ("invalid",))


@pytest.mark.parametrize(
    ("statistics_type", "payload_key", "payload", "expected_values"),
    [
        (
            "BINARY",
            "BinaryColumnStatisticsData",
            {"MaximumLength": 8, "AverageLength": 2.5, "NumberOfNulls": 1},
            (
                ("AverageLength", "2.5"),
                ("MaximumLength", "8"),
                ("NumberOfNulls", "1"),
            ),
        ),
        (
            "DATE",
            "DateColumnStatisticsData",
            {"MaximumValue": NOW, "MinimumValue": NOW, "NumberOfNulls": 0},
            (
                ("MaximumValue", NOW.isoformat()),
                ("MinimumValue", NOW.isoformat()),
                ("NumberOfNulls", "0"),
            ),
        ),
        (
            "DECIMAL",
            "DecimalColumnStatisticsData",
            {
                "MaximumValue": {"UnscaledValue": b"\x7b", "Scale": 2},
                "MinimumValue": {"UnscaledValue": b"\x01", "Scale": 2},
            },
            (
                ("MaximumValue", """{"Scale":2,"UnscaledValue":"b'{'"}"""),
                ("MinimumValue", r"""{"Scale":2,"UnscaledValue":"b'\\x01'"}"""),
            ),
        ),
        (
            "DOUBLE",
            "DoubleColumnStatisticsData",
            {"MaximumValue": 9.5, "MinimumValue": -1.25, "NumberOfNulls": 2},
            (
                ("MaximumValue", "9.5"),
                ("MinimumValue", "-1.25"),
                ("NumberOfNulls", "2"),
            ),
        ),
        (
            "STRING",
            "StringColumnStatisticsData",
            {
                "MaximumLength": 12,
                "AverageLength": 4.25,
                "NumberOfDistinctValues": 7,
            },
            (
                ("AverageLength", "4.25"),
                ("MaximumLength", "12"),
                ("NumberOfDistinctValues", "7"),
            ),
        ),
    ],
)
async def test_get_column_statistics_maps_supported_payload_variants(
    statistics_type: str,
    payload_key: str,
    payload: dict[str, object],
    expected_values: tuple[tuple[str, str], ...],
) -> None:
    client, glue, _, _ = _client()
    ref = TableRef("AwsDataCatalog", "analytics", "events", "dev", "us-east-1")
    glue.get_column_statistics_for_table.return_value = {
        "ColumnStatisticsList": [
            {
                "ColumnName": "value",
                "ColumnType": "source-type",
                "AnalyzedTime": NOW,
                "StatisticsData": {
                    "Type": statistics_type,
                    payload_key: payload,
                },
            }
        ],
    }

    result = (await client.get_column_statistics(ref, ("value",))).rows

    assert result == (
        ColumnStatistics(
            "value",
            "source-type",
            NOW,
            expected_values,
        ),
    )


async def test_get_column_statistics_surfaces_redacted_per_column_errors() -> None:
    client, glue, _, _ = _client()
    ref = TableRef("AwsDataCatalog", "analytics", "events", "dev", "us-east-1")
    glue.get_column_statistics_for_table.return_value = {
        "ColumnStatisticsList": [],
        "Errors": [
            {
                "ColumnName": "secret_column",
                "Error": {
                    "ErrorCode": "AccessDeniedException",
                    "ErrorMessage": "denied token=column-secret",
                },
            }
        ],
    }

    with pytest.raises(PermissionDeniedError) as exc_info:
        await client.get_column_statistics(ref, ("secret_column",))

    assert "column-secret" not in str(exc_info.value)
    assert "[REDACTED]" in str(exc_info.value)


async def test_get_column_statistics_keeps_the_columns_that_succeeded() -> None:
    """``GetColumnStatisticsForTable`` is a partial-success API.

    ``ColumnStatisticsList`` carries the columns that were computed and
    ``Errors`` the ones that were not. The error used to be raised before the
    successful rows were collected, and from inside the 100-column batch loop --
    so one uncomputed or Lake-Formation-denied column discarded every other
    column's statistics and every remaining batch, and the pane rendered empty.
    """
    client, glue, _, _ = _client()
    ref = TableRef("AwsDataCatalog", "analytics", "events", "dev", "us-east-1")
    glue.get_column_statistics_for_table.return_value = {
        "ColumnStatisticsList": [
            {
                "ColumnName": "computed",
                "ColumnType": "string",
                "AnalyzedTime": NOW,
                "StatisticsData": {
                    "Type": "STRING",
                    "StringColumnStatisticsData": {"NumberOfNulls": 0},
                },
            }
        ],
        "Errors": [
            {
                "ColumnName": "secret_column",
                "Error": {
                    "ErrorCode": "AccessDeniedException",
                    "ErrorMessage": "denied token=column-secret",
                },
            }
        ],
    }

    result = await client.get_column_statistics(ref, ("computed", "secret_column"))

    assert [row.column_name for row in result.rows] == ["computed"]
    # The kept rows are not the whole set: the reason says so, and it does not echo the secret.
    assert result.incomplete_reason == "1 of 2 columns could not be loaded"
    assert "column-secret" not in result.incomplete_reason


async def test_get_column_statistics_still_raises_when_nothing_succeeded() -> None:
    """A total denial must stay an error, not render as "no statistics"."""
    client, glue, _, _ = _client()
    ref = TableRef("AwsDataCatalog", "analytics", "events", "dev", "us-east-1")
    glue.get_column_statistics_for_table.return_value = {
        "ColumnStatisticsList": [],
        "Errors": [
            {
                "ColumnName": "secret_column",
                "Error": {"ErrorCode": "AccessDeniedException", "ErrorMessage": "denied"},
            }
        ],
    }

    with pytest.raises(PermissionDeniedError):
        await client.get_column_statistics(ref, ("secret_column",))


async def test_list_jobs_page_maps_job_definitions_and_request() -> None:
    client, glue, _, _ = _client()
    glue.get_jobs.return_value = {
        "Jobs": [
            {
                "Name": "daily-etl",
                "Description": "daily load",
                "Role": "GlueJobRole",
                "GlueVersion": "5.0",
                "Command": {
                    "Name": "glueetl",
                    "ScriptLocation": "s3://jobs/daily.py",
                },
                "WorkerType": "G.2X",
                "NumberOfWorkers": 10,
                "Timeout": 60,
                "MaxRetries": 2,
                "DefaultArguments": {"--zeta": "last", "--alpha": "first"},
            }
        ],
        "NextToken": "jobs-2",
    }

    rows, token = await client.list_jobs_page()

    assert rows == [
        GlueJobSummary(
            "daily-etl",
            "daily load",
            "GlueJobRole",
            "5.0",
            "glueetl",
            "s3://jobs/daily.py",
            "G.2X",
            10,
            60,
            2,
            (("--alpha", "first"), ("--zeta", "last")),
        )
    ]
    assert token == "jobs-2"
    glue.get_jobs.assert_awaited_once_with(MaxResults=100)


async def test_list_job_runs_page_maps_states_and_omits_empty_filter() -> None:
    client, glue, _, _ = _client()
    glue.get_job_runs.return_value = {
        "JobRuns": [
            {
                "JobName": "daily-etl",
                "Id": "jr_1",
                "JobRunState": "SUCCEEDED",
                "Attempt": 1,
                "TriggerName": "daily",
                "StartedOn": NOW,
                "CompletedOn": NOW,
                "ExecutionTime": 42,
                "ExecutionClass": "STANDARD",
                "AllocatedCapacity": 10,
                "Arguments": {"--date": "2026-07-25"},
                "PredecessorRuns": [{"RunId": "jr_0"}],
                "ErrorMessage": None,
                "StateDetail": "complete",
                "LogGroupName": "/aws-glue/jobs",
            }
        ],
        "NextToken": "runs-2",
    }

    rows, token = await client.list_job_runs_page("daily-etl")

    assert rows == [
        GlueJobRunSummary(
            "daily-etl",
            "jr_1",
            "SUCCEEDED",
            1,
            "daily",
            NOW,
            NOW,
            42,
            "STANDARD",
            10,
            (("--date", "2026-07-25"),),
            ("jr_0",),
            None,
            "complete",
            "/aws-glue/jobs",
        )
    ]
    assert token == "runs-2"
    glue.get_job_runs.assert_awaited_once_with(JobName="daily-etl", MaxResults=200)


async def test_list_job_runs_page_passes_token_and_non_empty_states() -> None:
    client, glue, _, _ = _client()
    glue.meta = SimpleNamespace(
        service_model=SimpleNamespace(
            operation_model=lambda _name: SimpleNamespace(
                input_shape=SimpleNamespace(
                    members={
                        "JobName": object(),
                        "NextToken": object(),
                        "MaxResults": object(),
                        "States": object(),
                    }
                )
            )
        )
    )
    glue.get_job_runs.return_value = {"JobRuns": []}

    await client.list_job_runs_page(
        "daily-etl",
        start_token="opaque",
        states=("RUNNING", "FAILED"),
    )

    glue.get_job_runs.assert_awaited_once_with(
        JobName="daily-etl",
        MaxResults=200,
        NextToken="opaque",
        States=["RUNNING", "FAILED"],
    )


def _raise_malformed_service_model(_operation_name: str) -> object:
    raise ValueError("malformed service model")


@pytest.mark.parametrize(
    "service_model",
    [
        None,
        SimpleNamespace(
            operation_model=lambda _name: SimpleNamespace(input_shape=SimpleNamespace(members=None))
        ),
        SimpleNamespace(operation_model=_raise_malformed_service_model),
    ],
)
async def test_list_job_runs_page_filters_locally_without_explicit_states_capability(
    service_model: object | None,
) -> None:
    client, glue, _, _ = _client()
    if service_model is not None:
        glue.meta = SimpleNamespace(service_model=service_model)
    glue.get_job_runs.return_value = {
        "JobRuns": [
            {
                "Id": "running",
                "JobRunState": "RUNNING",
            },
            {
                "Id": "failed",
                "JobRunState": "FAILED",
            },
        ]
    }

    rows, _ = await client.list_job_runs_page("daily-etl", states=("RUNNING",))

    assert [row.run_id for row in rows] == ["running"]
    glue.get_job_runs.assert_awaited_once_with(JobName="daily-etl", MaxResults=200)


async def test_list_job_runs_page_filters_locally_when_membership_probe_raises() -> None:
    class HostileMembers(dict[str, object]):
        def __contains__(self, key: object) -> bool:
            del key
            raise RuntimeError("malformed shape membership")

    client, glue, _, _ = _client()
    glue.meta = SimpleNamespace(
        service_model=SimpleNamespace(
            operation_model=lambda _name: SimpleNamespace(
                input_shape=SimpleNamespace(
                    members=HostileMembers(
                        {
                            "JobName": object(),
                            "NextToken": object(),
                            "MaxResults": object(),
                        }
                    )
                )
            )
        )
    )
    glue.get_job_runs.return_value = {
        "JobRuns": [
            {
                "Id": "running",
                "JobRunState": "RUNNING",
            },
            {
                "Id": "failed",
                "JobRunState": "FAILED",
            },
        ]
    }

    rows, _ = await client.list_job_runs_page("daily-etl", states=("RUNNING",))

    assert [row.run_id for row in rows] == ["running"]
    glue.get_job_runs.assert_awaited_once_with(JobName="daily-etl", MaxResults=200)


async def test_list_job_runs_page_filters_locally_when_model_lacks_states() -> None:
    client, glue, _, _ = _client()
    glue.meta = SimpleNamespace(
        service_model=SimpleNamespace(
            operation_model=lambda _name: SimpleNamespace(
                input_shape=SimpleNamespace(
                    members={"JobName": object(), "NextToken": object(), "MaxResults": object()}
                )
            )
        )
    )
    glue.get_job_runs.return_value = {
        "JobRuns": [
            {
                "Id": "running",
                "JobRunState": "RUNNING",
            },
            {
                "Id": "failed",
                "JobRunState": "FAILED",
            },
        ]
    }

    rows, _ = await client.list_job_runs_page("daily-etl", states=("RUNNING",))

    assert [row.run_id for row in rows] == ["running"]
    glue.get_job_runs.assert_awaited_once_with(JobName="daily-etl", MaxResults=200)


async def test_list_crawlers_page_filters_state_locally() -> None:
    client, glue, _, _ = _client()
    glue.get_crawlers.return_value = {
        "Crawlers": [
            _crawler("ready", state="READY"),
            _crawler("running", state="RUNNING"),
        ],
        "NextToken": "crawlers-2",
    }

    rows, token = await client.list_crawlers_page(state="RUNNING")

    assert rows == [
        GlueCrawlerSummary(
            "running",
            "RUNNING",
            "arn:aws:iam::123456789012:role/GlueCrawler",
            "analytics",
            "cron(0 2 * * ? *)",
        )
    ]
    assert token == "crawlers-2"
    glue.get_crawlers.assert_awaited_once_with(MaxResults=100)


async def test_list_crawlers_page_passes_token_but_never_state() -> None:
    client, glue, _, _ = _client()
    glue.get_crawlers.return_value = {"Crawlers": []}

    await client.list_crawlers_page(start_token="opaque", state="READY")

    glue.get_crawlers.assert_awaited_once_with(MaxResults=100, NextToken="opaque")


async def test_get_crawler_metrics_maps_metrics_and_empty_response() -> None:
    client, glue, _, _ = _client()
    glue.get_crawler_metrics.side_effect = [
        {
            "CrawlerMetricsList": [
                {
                    "CrawlerName": "events-crawler",
                    "StillEstimating": True,
                    "TimeLeftSeconds": 12.5,
                    "MedianRuntimeSeconds": 44.25,
                    "TablesCreated": 2,
                    "TablesUpdated": 3,
                    "TablesDeleted": 1,
                }
            ]
        },
        {"CrawlerMetricsList": []},
    ]

    metrics = await client.get_crawler_metrics("events-crawler")
    missing = await client.get_crawler_metrics("missing")

    assert metrics == GlueCrawlerMetrics(
        "events-crawler",
        True,
        12.5,
        44.25,
        2,
        3,
        1,
    )
    assert missing is None
    assert glue.get_crawler_metrics.await_args_list == [
        call(CrawlerNameList=["events-crawler"]),
        call(CrawlerNameList=["missing"]),
    ]


@pytest.mark.parametrize(
    ("region", "identity_arn", "partition"),
    [
        ("us-east-1", "arn:aws:iam::123456789012:user/dev", "aws"),
        ("us-gov-west-1", "arn:aws-us-gov:iam::123456789012:user/dev", "aws-us-gov"),
        ("cn-north-1", "arn:aws-cn:iam::123456789012:user/dev", "aws-cn"),
    ],
)
async def test_get_crawler_combines_core_tags_metrics_and_partition_arn(
    region: str,
    identity_arn: str,
    partition: str,
) -> None:
    client, glue, sts, _ = _client(region=region)
    crawler = _crawler()
    crawler.update(
        {
            "Targets": {
                "S3Targets": [{"Path": "s3://lake/events/"}],
                "JdbcTargets": [{"Path": "analytics/events"}],
                "CatalogTargets": [{"DatabaseName": "source", "Tables": ["one", "two"]}],
                "IcebergTargets": [{"Paths": ["s3://iceberg/events/"]}],
            },
            "Classifiers": ["json"],
            "RecrawlPolicy": {"RecrawlBehavior": "CRAWL_NEW_FOLDERS_ONLY"},
            "SchemaChangePolicy": {
                "UpdateBehavior": "UPDATE_IN_DATABASE",
                "DeleteBehavior": "LOG",
            },
            "CrawlerSecurityConfiguration": "crawler-security",
            "LakeFormationConfiguration": {
                "AccountId": "999999999999",
                "UseLakeFormationCredentials": True,
            },
            "LastCrawl": {
                "Status": "SUCCEEDED",
                "StartTime": NOW,
                "ErrorMessage": None,
            },
        }
    )
    glue.get_crawler.return_value = {"Crawler": crawler}
    sts.get_caller_identity.return_value = {
        "Account": "123456789012",
        "Arn": identity_arn,
    }
    glue.get_tags.return_value = {"Tags": {"team": "platform", "env": "dev"}}
    glue.get_crawler_metrics.return_value = {
        "CrawlerMetricsList": [
            {
                "CrawlerName": "events-crawler",
                "StillEstimating": False,
                "LastRuntimeSeconds": 31.5,
                "MedianRuntimeSeconds": 30.0,
                "TablesCreated": 1,
                "TablesUpdated": 2,
                "TablesDeleted": 0,
            }
        ]
    }

    detail = await client.get_crawler("events-crawler")

    assert detail.summary.name == "events-crawler"
    assert detail.targets == (
        "s3://lake/events/",
        "analytics/events",
        "source/one",
        "source/two",
        "s3://iceberg/events/",
    )
    assert detail.classifiers == ("json",)
    assert detail.recrawl_behavior == "CRAWL_NEW_FOLDERS_ONLY"
    assert detail.schema_update_behavior == "UPDATE_IN_DATABASE"
    assert detail.schema_delete_behavior == "LOG"
    assert detail.security_configuration == "crawler-security"
    assert detail.lake_formation_account_id == "999999999999"
    assert detail.use_lake_formation_credentials is True
    assert detail.tags == (("env", "dev"), ("team", "platform"))
    assert detail.last_crawl_status == "SUCCEEDED"
    assert detail.last_crawl_started_at == NOW
    assert detail.last_crawl_duration_seconds == 31.5
    assert detail.metrics == GlueCrawlerMetrics(
        "events-crawler",
        False,
        None,
        30.0,
        1,
        2,
        0,
    )
    assert detail.supplemental_warnings == ()
    glue.get_crawler.assert_awaited_once_with(Name="events-crawler")
    sts.get_caller_identity.assert_awaited_once_with()
    glue.get_tags.assert_awaited_once_with(
        ResourceArn=(f"arn:{partition}:glue:{region}:123456789012:crawler/events-crawler")
    )


async def test_get_crawler_caches_sts_identity_across_detail_requests() -> None:
    client, glue, sts, _ = _client()
    glue.get_crawler.side_effect = [
        {"Crawler": _crawler("first")},
        {"Crawler": _crawler("second")},
    ]
    sts.get_caller_identity.return_value = {
        "Account": "123456789012",
        "Arn": "arn:aws:sts::123456789012:assumed-role/dev/session",
    }
    glue.get_tags.return_value = {"Tags": {}}
    glue.get_crawler_metrics.return_value = {"CrawlerMetricsList": []}

    await client.get_crawler("first")
    await client.get_crawler("second")

    sts.get_caller_identity.assert_awaited_once_with()
    assert glue.get_tags.await_args_list == [
        call(ResourceArn="arn:aws:glue:us-east-1:123456789012:crawler/first"),
        call(ResourceArn="arn:aws:glue:us-east-1:123456789012:crawler/second"),
    ]


async def test_get_crawler_keeps_core_detail_when_supplements_are_denied() -> None:
    client, glue, sts, _ = _client()
    glue.get_crawler.return_value = {"Crawler": _crawler()}
    sts.get_caller_identity.return_value = {
        "Account": "123456789012",
        "Arn": "arn:aws:iam::123456789012:user/dev",
    }
    glue.get_tags.side_effect = _client_error(
        "AccessDeniedException",
        "tags denied token=tags-secret",
        operation="GetTags",
    )
    glue.get_crawler_metrics.side_effect = _client_error(
        "AccessDeniedException",
        "metrics denied password=metrics-secret",
        operation="GetCrawlerMetrics",
    )

    detail = await client.get_crawler("events-crawler")

    assert detail.summary.name == "events-crawler"
    assert detail.tags == ()
    assert detail.metrics is None
    assert len(detail.supplemental_warnings) == 2
    assert "tags unavailable" in detail.supplemental_warnings[0].lower()
    assert "crawler metrics unavailable" in detail.supplemental_warnings[1].lower()
    assert "tags-secret" not in repr(detail.supplemental_warnings)
    assert "metrics-secret" not in repr(detail.supplemental_warnings)
    assert "[REDACTED]" in repr(detail.supplemental_warnings)


@pytest.mark.parametrize(
    ("method_name", "error"),
    [
        ("get_tags", botocore.exceptions.NoCredentialsError()),
        (
            "get_crawler_metrics",
            botocore.exceptions.EndpointConnectionError(endpoint_url="https://glue.example.test"),
        ),
    ],
)
async def test_get_crawler_propagates_non_permission_supplement_failures(
    method_name: str,
    error: BaseException,
) -> None:
    client, glue, sts, _ = _client()
    glue.get_crawler.return_value = {"Crawler": _crawler()}
    sts.get_caller_identity.return_value = {
        "Account": "123456789012",
        "Arn": "arn:aws:iam::123456789012:user/dev",
    }
    glue.get_tags.return_value = {"Tags": {}}
    glue.get_crawler_metrics.return_value = {"CrawlerMetricsList": []}
    getattr(glue, method_name).side_effect = error

    expected = AuthRequiredError if method_name == "get_tags" else ProviderUnreachableError
    with pytest.raises(expected):
        await client.get_crawler("events-crawler")


async def test_get_crawler_resolves_identity_once_for_concurrent_first_requests() -> None:
    client, glue, sts, _ = _client()
    identity_started = asyncio.Event()
    release_identity = asyncio.Event()

    async def _identity() -> dict[str, str]:
        identity_started.set()
        await release_identity.wait()
        return {
            "Account": "123456789012",
            "Arn": "arn:aws:iam::123456789012:user/dev",
        }

    glue.get_crawler.return_value = {"Crawler": _crawler()}
    glue.get_tags.return_value = {"Tags": {}}
    glue.get_crawler_metrics.return_value = {"CrawlerMetricsList": []}
    sts.get_caller_identity.side_effect = _identity

    first = asyncio.create_task(client.get_crawler("first"))
    await identity_started.wait()
    second = asyncio.create_task(client.get_crawler("second"))
    await asyncio.sleep(0)
    release_identity.set()
    await asyncio.gather(first, second)

    sts.get_caller_identity.assert_awaited_once_with()


@pytest.mark.parametrize(
    ("error", "expected_type"),
    [
        (botocore.exceptions.NoCredentialsError(), AuthRequiredError),
        (
            botocore.exceptions.PartialCredentialsError(
                provider="env",
                cred_var="AWS_SECRET_ACCESS_KEY",
            ),
            AuthRequiredError,
        ),
        (botocore.exceptions.UnauthorizedSSOTokenError(), AuthRequiredError),
        (
            botocore.exceptions.SSOTokenLoadError(error_msg="bad token cache"),
            AuthRequiredError,
        ),
        (
            botocore.exceptions.EndpointConnectionError(endpoint_url="https://glue.example.test"),
            ProviderUnreachableError,
        ),
        (_client_error("AccessDeniedException", "denied"), PermissionDeniedError),
        (_client_error("ThrottlingException", "slow down"), ThrottledError),
        (_client_error("EntityNotFoundException", "missing"), NotFoundError),
        (_client_error("InvalidInputException", "bad input"), ValidationError),
        (_client_error("InternalServiceException", "service failed"), ProviderError),
        (
            botocore.exceptions.ParamValidationError(report="invalid parameter"),
            ValidationError,
        ),
        (KeyError("Name"), ValidationError),
    ],
)
def test_map_glue_error_uses_canonical_provider_errors(
    error: BaseException,
    expected_type: type[ProviderError],
) -> None:
    mapped = map_glue_error(error)

    assert isinstance(mapped, expected_type)


@pytest.mark.parametrize("region", ["us_east_1", "eu-west-1 "])
def test_map_glue_error_reports_an_invalid_configured_region(region: str) -> None:
    """Botocore raises this when it builds the client, before any Glue request."""
    mapped = map_glue_error(botocore.exceptions.InvalidRegionError(region_name=region))

    assert isinstance(mapped, ValidationError)
    assert str(mapped) == "the configured AWS region is not valid"


def test_map_glue_error_redacts_visible_messages() -> None:
    mapped = map_glue_error(
        _client_error(
            "AccessDeniedException",
            "denied token=super-secret",
        )
    )

    assert isinstance(mapped, PermissionDeniedError)
    assert str(mapped) == "Glue access denied"


async def test_get_table_error_hides_provider_payload_and_raw_response() -> None:
    client, glue, _, _ = _client()
    glue.get_table.side_effect = _client_error(
        "AccessDeniedException",
        "PROVIDER_TEXT_SECRET raw boto response",
    )

    with pytest.raises(PermissionDeniedError) as exc_info:
        await client.get_table(
            TableRef("AwsDataCatalog", "analytics", "events", "dev", "us-east-1")
        )

    rendered = "".join(TracebackException.from_exception(exc_info.value).format())
    assert "PROVIDER_TEXT_SECRET" not in str(exc_info.value)
    assert "PROVIDER_TEXT_SECRET" not in rendered


async def _invoke_glue_client_method(client: GlueClient, method: str) -> None:
    ref = TableRef("AwsDataCatalog", "analytics", "events", "dev", "us-east-1")
    if method == "list_databases_page":
        await client.list_databases_page()
    elif method == "list_tables_page":
        await client.list_tables_page("analytics")
    elif method == "get_table":
        await client.get_table(ref)
    elif method == "list_partitions_page":
        await client.list_partitions_page(ref)
    elif method == "get_column_statistics":
        await client.get_column_statistics(ref, ("event_id",))
    elif method == "list_jobs_page":
        await client.list_jobs_page()
    elif method == "list_job_runs_page":
        await client.list_job_runs_page("daily-etl")
    elif method == "list_crawlers_page":
        await client.list_crawlers_page()
    elif method == "get_crawler":
        await client.get_crawler("events-crawler")
    else:
        await client.get_crawler_metrics("events-crawler")


async def _capture_glue_provider_error(client: GlueClient, method: str) -> ProviderError:
    caught: ProviderError | None = None
    try:
        await _invoke_glue_client_method(client, method)
    except ProviderError as error:
        caught = error
    assert caught is not None
    return caught


def _privacy_client_error(operation: str) -> botocore.exceptions.ClientError:
    return botocore.exceptions.ClientError(
        {
            "Error": {
                "Code": "AccessDeniedException",
                "Message": _PROVIDER_MESSAGE_SECRET,
            },
            "ResponseMetadata": {
                "HTTPStatusCode": 403,
                "RequestId": _PROVIDER_RESPONSE_SECRET,
                "HTTPHeaders": {"x-provider-secret": _PROVIDER_RESPONSE_SECRET},
            },
        },
        operation,
    )


def _malformed_client_error_response(shape: str) -> object:
    value = _UnformattableSecretValue()
    if shape == "response":
        return value
    if shape == "error":
        return {"Error": value}
    return {
        "Error": {
            "Code": value,
            "Message": value,
            "Service": value,
            "ServiceName": value,
        }
    }


def _malformed_client_error(operation: str, *, shape: str) -> botocore.exceptions.ClientError:
    error = _privacy_client_error(operation)
    error.response = cast(dict[str, object], _malformed_client_error_response(shape))
    return error


def _response_streaming_error() -> botocore.exceptions.ResponseStreamingError:
    return botocore.exceptions.ResponseStreamingError(error=_PROVIDER_VALUE_SECRET)


def _hostile_response_client_error(
    operation: str,
    response_error_type: type[Exception],
) -> _HostileResponseClientError:
    return _HostileResponseClientError(
        operation,
        response_error_type(_PROVIDER_RESPONSE_SECRET),
    )


def _assert_mapped_error_has_no_raw_provider_references(
    error: ProviderError,
    *,
    crash_dir: Path,
    secrets: tuple[str, ...] = (
        _PROVIDER_MESSAGE_SECRET,
        _PROVIDER_RESPONSE_SECRET,
    ),
    raw_objects: tuple[object, ...] = (),
) -> None:
    pending: list[BaseException] = [error]
    seen: set[int] = set()
    exception_graph: list[BaseException] = []
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        exception_graph.append(current)
        pending.extend(
            linked for linked in (current.__context__, current.__cause__) if linked is not None
        )
        pending.extend(item for item in current.args if isinstance(item, BaseException))

    assert not any(isinstance(item, botocore.exceptions.ClientError) for item in exception_graph)
    assert error.__context__ is None
    assert error.__cause__ is None

    traceback_locals: list[object] = []
    tb = error.__traceback__
    while tb is not None:
        traceback_locals.extend(tb.tb_frame.f_locals.values())
        for value in tb.tb_frame.f_locals.values():
            if isinstance(value, BaseException):
                assert not isinstance(value, botocore.exceptions.ClientError)
            elif isinstance(value, dict):
                assert not any(
                    isinstance(item, botocore.exceptions.ClientError)
                    for item in (*value.keys(), *value.values())
                )
            elif isinstance(value, list | tuple | set | frozenset):
                assert not any(isinstance(item, botocore.exceptions.ClientError) for item in value)
        tb = tb.tb_next
    for raw_object in raw_objects:
        assert all(value is not raw_object for value in traceback_locals)

    rendered_with_locals = "".join(
        TracebackException.from_exception(error, capture_locals=True).format()
    )
    crash_compatible = "".join(traceback.format_exception(type(error), error, error.__traceback__))
    crash_path = CrashDump(base_dir=crash_dir).write(exc=error)
    crash_text = crash_path.read_text(encoding="utf-8")
    visible = "\n".join(
        (
            str(error),
            repr(error),
            repr(error.args),
            "\n".join(
                f"{type(item).__name__}: {item!s} {item!r} {item.args!r}"
                for item in exception_graph
            ),
            rendered_with_locals,
            crash_compatible,
            crash_text,
        )
    )
    for secret in secrets:
        assert secret not in visible


def test_raise_mapped_glue_error_severs_active_exception_scope(tmp_path: Path) -> None:
    try:
        raise _privacy_client_error("GetTable")
    except Exception as exc:
        with pytest.raises(PermissionDeniedError) as raised:
            raise_mapped_glue_error(exc)

    _assert_mapped_error_has_no_raw_provider_references(
        raised.value,
        crash_dir=tmp_path / "raise_mapped_glue_error",
    )


@pytest.mark.parametrize(
    ("client_method", "boto_method"),
    [
        ("list_databases_page", "get_databases"),
        ("list_tables_page", "get_tables"),
        ("get_table", "get_table"),
        ("list_partitions_page", "get_partitions"),
        ("get_column_statistics", "get_column_statistics_for_table"),
        ("list_jobs_page", "get_jobs"),
        ("list_job_runs_page", "get_job_runs"),
        ("list_crawlers_page", "get_crawlers"),
        ("get_crawler", "get_crawler"),
        ("get_crawler_metrics", "get_crawler_metrics"),
    ],
)
async def test_every_glue_client_method_severs_raw_client_error_references(
    client_method: str,
    boto_method: str,
    tmp_path: Path,
) -> None:
    client, glue, _, _ = _client()
    raw_error = _privacy_client_error(boto_method)
    getattr(glue, boto_method).side_effect = raw_error

    raised = await _capture_glue_provider_error(client, client_method)

    assert isinstance(raised, PermissionDeniedError)
    _assert_mapped_error_has_no_raw_provider_references(
        raised,
        crash_dir=tmp_path / client_method,
        raw_objects=(raw_error, raw_error.response),
    )


@pytest.mark.parametrize("supplement", ["tags", "metrics"])
async def test_get_crawler_supplement_failures_sever_raw_client_error_references(
    supplement: str,
    tmp_path: Path,
) -> None:
    client, glue, sts, _ = _client()
    glue.get_crawler.return_value = {"Crawler": _crawler()}
    sts.get_caller_identity.return_value = {
        "Account": "123456789012",
        "Arn": "arn:aws:iam::123456789012:user/dev",
    }
    glue.get_tags.return_value = {"Tags": {}}
    glue.get_crawler_metrics.return_value = {"CrawlerMetricsList": []}
    boto_method = "get_tags" if supplement == "tags" else "get_crawler_metrics"
    raw_error = _privacy_client_error(boto_method)
    raw_error.response["Error"]["Code"] = "InternalServiceException"
    getattr(glue, boto_method).side_effect = raw_error

    raised = await _capture_glue_provider_error(client, "get_crawler")

    _assert_mapped_error_has_no_raw_provider_references(
        raised,
        crash_dir=tmp_path / supplement,
        raw_objects=(raw_error, raw_error.response),
    )


@pytest.mark.parametrize("shape", ["response", "error", "indicators"])
async def test_public_method_sanitizes_malformed_client_error_shapes(
    shape: str,
    tmp_path: Path,
) -> None:
    client, glue, _, _ = _client()
    raw_error = _malformed_client_error("GetJobs", shape=shape)
    raw_response = raw_error.response
    glue.get_jobs.side_effect = raw_error

    raised = await _capture_glue_provider_error(client, "list_jobs_page")

    assert type(raised) is ProviderError
    assert str(raised) == "Glue request failed"
    _assert_mapped_error_has_no_raw_provider_references(
        raised,
        crash_dir=tmp_path / f"malformed-client-error-{shape}",
        secrets=(_PROVIDER_MESSAGE_SECRET, _PROVIDER_RESPONSE_SECRET, _PROVIDER_VALUE_SECRET),
        raw_objects=(raw_error, raw_response),
    )


@pytest.mark.parametrize("shape", ["response", "error", "indicators"])
@pytest.mark.parametrize(
    ("supplement", "boto_method"),
    [
        ("caller_identity", "get_caller_identity"),
        ("metrics", "get_crawler_metrics"),
    ],
)
async def test_crawler_sts_and_metrics_sanitize_malformed_client_error_shapes(
    supplement: str,
    boto_method: str,
    shape: str,
    tmp_path: Path,
) -> None:
    client, glue, sts, _ = _client()
    glue.get_crawler.return_value = {"Crawler": _crawler()}
    sts.get_caller_identity.return_value = {
        "Account": "123456789012",
        "Arn": "arn:aws:iam::123456789012:user/dev",
    }
    glue.get_tags.return_value = {"Tags": {}}
    glue.get_crawler_metrics.return_value = {"CrawlerMetricsList": []}
    raw_error = _malformed_client_error(boto_method, shape=shape)
    raw_response = raw_error.response
    target = sts if supplement == "caller_identity" else glue
    getattr(target, boto_method).side_effect = raw_error

    raised = await _capture_glue_provider_error(client, "get_crawler")

    assert type(raised) is ProviderError
    assert str(raised) == "Glue request failed"
    _assert_mapped_error_has_no_raw_provider_references(
        raised,
        crash_dir=tmp_path / f"malformed-{supplement}-client-error-{shape}",
        secrets=(_PROVIDER_MESSAGE_SECRET, _PROVIDER_RESPONSE_SECRET, _PROVIDER_VALUE_SECRET),
        raw_objects=(raw_error, raw_response),
    )


@pytest.mark.parametrize(
    ("client_method", "supplement"),
    [
        ("list_jobs_page", None),
        ("get_crawler", "caller_identity"),
        ("get_crawler", "metrics"),
    ],
)
async def test_streaming_transport_errors_are_unreachable_at_public_and_crawler_boundaries(
    client_method: str,
    supplement: str | None,
    tmp_path: Path,
) -> None:
    client, glue, sts, _ = _client()
    raw_error = _response_streaming_error()
    if supplement is None:
        glue.get_jobs.side_effect = raw_error
    else:
        glue.get_crawler.return_value = {"Crawler": _crawler()}
        sts.get_caller_identity.return_value = {
            "Account": "123456789012",
            "Arn": "arn:aws:iam::123456789012:user/dev",
        }
        glue.get_tags.return_value = {"Tags": {}}
        glue.get_crawler_metrics.return_value = {"CrawlerMetricsList": []}
        target = sts if supplement == "caller_identity" else glue
        boto_method = (
            "get_caller_identity" if supplement == "caller_identity" else "get_crawler_metrics"
        )
        getattr(target, boto_method).side_effect = raw_error

    raised = await _capture_glue_provider_error(client, client_method)

    assert type(raised) is ProviderUnreachableError
    assert str(raised) == "Glue endpoint unavailable"
    _assert_mapped_error_has_no_raw_provider_references(
        raised,
        crash_dir=tmp_path / f"residual-botocore-{supplement or 'public'}",
        secrets=(_PROVIDER_VALUE_SECRET,),
        raw_objects=(raw_error,),
    )


@pytest.mark.parametrize("response_error_type", [AssertionError, RuntimeError])
@pytest.mark.parametrize(
    ("client_method", "supplement"),
    [
        ("list_jobs_page", None),
        ("get_crawler", "caller_identity"),
        ("get_crawler", "metrics"),
    ],
)
async def test_hostile_client_error_response_attribute_is_sanitized_at_public_and_crawler_boundaries(
    client_method: str,
    supplement: str | None,
    response_error_type: type[Exception],
    tmp_path: Path,
) -> None:
    client, glue, sts, _ = _client()
    boto_method = "get_jobs"
    if supplement is not None:
        glue.get_crawler.return_value = {"Crawler": _crawler()}
        sts.get_caller_identity.return_value = {
            "Account": "123456789012",
            "Arn": "arn:aws:iam::123456789012:user/dev",
        }
        glue.get_tags.return_value = {"Tags": {}}
        glue.get_crawler_metrics.return_value = {"CrawlerMetricsList": []}
        boto_method = (
            "get_caller_identity" if supplement == "caller_identity" else "get_crawler_metrics"
        )
    raw_error = _hostile_response_client_error(boto_method, response_error_type)
    target = sts if supplement == "caller_identity" else glue
    getattr(target, boto_method).side_effect = raw_error

    raised = await _capture_glue_provider_error(client, client_method)

    assert type(raised) is ProviderError
    assert str(raised) == "Glue request failed"
    _assert_mapped_error_has_no_raw_provider_references(
        raised,
        crash_dir=tmp_path
        / f"hostile-response-{supplement or 'public'}-{response_error_type.__name__}",
        secrets=(_PROVIDER_MESSAGE_SECRET, _PROVIDER_RESPONSE_SECRET),
        raw_objects=(raw_error, raw_error.response_error),
    )


def _response_with_secret(**fields: object) -> dict[str, object]:
    return {
        **fields,
        "ResponseMetadata": {"ProviderSecret": _PROVIDER_RESPONSE_SECRET},
    }


def _configure_malformed_public_response(
    client_method: str,
    glue: FakeAwsClient,
    sts: FakeAwsClient,
) -> tuple[str, tuple[object, ...]]:
    secret_value = _SecretValue()
    if client_method == "list_databases_page":
        row: dict[str, object] = {"ProviderSecret": _PROVIDER_VALUE_SECRET}
        rows: list[object] = [row]
        response = _response_with_secret(DatabaseList=rows)
        glue.get_databases.return_value = response
        return "Name", (response, rows, row)
    if client_method == "list_tables_page":
        rows = [secret_value]
        response = _response_with_secret(TableList=rows)
        glue.get_tables.return_value = response
        return "TableList", (response, rows, secret_value)
    if client_method == "get_table":
        response = _response_with_secret(Table=secret_value)
        glue.get_table.return_value = response
        return "Table", (response, secret_value)
    if client_method == "list_partitions_page":
        row = {"Values": [secret_value]}
        rows = [row]
        response = _response_with_secret(Partitions=rows)
        glue.get_partitions.return_value = response
        return "Values", (response, rows, row, secret_value)
    if client_method == "get_column_statistics":
        statistics_data = {"Type": _PROVIDER_VALUE_SECRET}
        row = {"ColumnName": "event_id", "StatisticsData": statistics_data}
        rows = [row]
        response = _response_with_secret(ColumnStatisticsList=rows)
        glue.get_column_statistics_for_table.return_value = response
        return "StatisticsData.Type", (response, rows, row, statistics_data)
    if client_method == "list_jobs_page":
        row = {
            "Name": "daily-etl",
            "Role": "role",
            "Command": {"Name": "glueetl"},
            "Timeout": secret_value,
        }
        rows = [row]
        response = _response_with_secret(Jobs=rows)
        glue.get_jobs.return_value = response
        return "Timeout", (response, rows, row, secret_value)
    if client_method == "list_job_runs_page":
        row = {
            "Id": "jr_1",
            "JobRunState": "RUNNING",
            "StartedOn": secret_value,
        }
        rows = [row]
        response = _response_with_secret(JobRuns=rows)
        glue.get_job_runs.return_value = response
        return "StartedOn", (response, rows, row, secret_value)
    if client_method == "list_crawlers_page":
        row = {
            "Name": secret_value,
            "State": "READY",
            "Role": "role",
        }
        rows = [row]
        response = _response_with_secret(Crawlers=rows)
        glue.get_crawlers.return_value = response
        return "Name", (response, rows, row, secret_value)
    if client_method == "get_crawler":
        crawler = {
            **_crawler(),
            "RecrawlPolicy": secret_value,
            "ProviderSecret": _CRAWLER_CORE_SECRET,
        }
        response = _response_with_secret(Crawler=crawler)
        caller_identity = {
            "Account": "123456789012",
            "Arn": "arn:aws:iam::123456789012:user/dev",
        }
        tags = {"Tags": {}}
        metrics = {"CrawlerMetricsList": []}
        glue.get_crawler.return_value = response
        sts.get_caller_identity.return_value = caller_identity
        glue.get_tags.return_value = tags
        glue.get_crawler_metrics.return_value = metrics
        return "RecrawlPolicy", (
            response,
            crawler,
            caller_identity,
            tags,
            metrics,
            secret_value,
        )
    row = {"CrawlerName": "events-crawler", "TimeLeftSeconds": secret_value}
    rows = [row]
    response = _response_with_secret(CrawlerMetricsList=rows)
    glue.get_crawler_metrics.return_value = response
    return "TimeLeftSeconds", (response, rows, row, secret_value)


@pytest.mark.parametrize(
    "client_method",
    [
        "list_databases_page",
        "list_tables_page",
        "get_table",
        "list_partitions_page",
        "get_column_statistics",
        "list_jobs_page",
        "list_job_runs_page",
        "list_crawlers_page",
        "get_crawler",
        "get_crawler_metrics",
    ],
)
async def test_every_public_method_isolates_malformed_provider_responses(
    client_method: str,
    tmp_path: Path,
) -> None:
    client, glue, sts, _ = _client()
    field, raw_objects = _configure_malformed_public_response(client_method, glue, sts)

    raised = await _capture_glue_provider_error(client, client_method)

    assert isinstance(raised, ValidationError)
    assert field in str(raised)
    _assert_mapped_error_has_no_raw_provider_references(
        raised,
        crash_dir=tmp_path / f"malformed-{client_method}",
        secrets=(
            _PROVIDER_RESPONSE_SECRET,
            _PROVIDER_VALUE_SECRET,
            _CRAWLER_CORE_SECRET,
        ),
        raw_objects=raw_objects,
    )


@pytest.mark.parametrize(
    ("supplement", "expected_field"),
    [
        ("tags", "string map"),
        ("metrics", "TimeLeftSeconds"),
        ("caller_identity", "Arn"),
    ],
)
async def test_crawler_supplement_mapping_isolates_all_provider_objects(
    supplement: str,
    expected_field: str,
    tmp_path: Path,
) -> None:
    client, glue, sts, _ = _client()
    crawler = {**_crawler(), "ProviderSecret": _CRAWLER_CORE_SECRET}
    crawler_response = _response_with_secret(Crawler=crawler)
    caller_identity = {
        "Account": "123456789012",
        "Arn": "arn:aws:iam::123456789012:user/dev",
        "ProviderSecret": _CALLER_IDENTITY_SECRET,
    }
    tags = {"Tags": {"team": _CRAWLER_TAG_SECRET}}
    metric = {
        "CrawlerName": "events-crawler",
        "ProviderSecret": _CRAWLER_METRICS_SECRET,
    }
    metrics_rows = [metric]
    metrics = {"CrawlerMetricsList": metrics_rows}
    glue.get_crawler.return_value = crawler_response
    sts.get_caller_identity.return_value = caller_identity
    glue.get_tags.return_value = tags
    glue.get_crawler_metrics.return_value = metrics

    secret_value = _SecretValue()
    if supplement == "tags":
        tags["Tags"] = {"team": secret_value}
    elif supplement == "metrics":
        metric["TimeLeftSeconds"] = secret_value
    else:
        caller_identity["Arn"] = _CALLER_IDENTITY_SECRET

    raised = await _capture_glue_provider_error(client, "get_crawler")

    assert isinstance(raised, ValidationError)
    assert expected_field in str(raised)
    _assert_mapped_error_has_no_raw_provider_references(
        raised,
        crash_dir=tmp_path / f"crawler-{supplement}",
        secrets=(
            _PROVIDER_VALUE_SECRET,
            _PROVIDER_RESPONSE_SECRET,
            _CRAWLER_CORE_SECRET,
            _CRAWLER_TAG_SECRET,
            _CRAWLER_METRICS_SECRET,
            _CALLER_IDENTITY_SECRET,
        ),
        raw_objects=(
            crawler_response,
            crawler,
            caller_identity,
            tags,
            metrics,
            metrics_rows,
            metric,
            secret_value,
        ),
    )


@pytest.mark.parametrize(
    ("error", "message"),
    [
        (KeyError(_SecretValue()), "malformed Glue response: required field is missing"),
        (TypeError(_PROVIDER_VALUE_SECRET), "malformed Glue response: field has invalid type"),
        (ValueError(_PROVIDER_VALUE_SECRET), "malformed Glue response: field has invalid value"),
    ],
)
def test_map_glue_error_never_copies_builtin_exception_values(
    error: BaseException,
    message: str,
) -> None:
    mapped = map_glue_error(error)

    assert isinstance(mapped, ValidationError)
    assert str(mapped) == message
    assert _PROVIDER_VALUE_SECRET not in repr(mapped)
    assert _PROVIDER_VALUE_SECRET not in repr(mapped.args)


@pytest.mark.parametrize(
    "error",
    [
        _client_error(
            "AccessDeniedException",
            "Insufficient Lake Formation permission on analytics",
        ),
        _client_error(
            "AccessDeniedException",
            "access denied",
            service="lakeformation",
        ),
    ],
)
def test_lake_formation_access_denied_maps_to_specialized_error(
    error: botocore.exceptions.ClientError,
) -> None:
    mapped = map_glue_error(error)

    assert isinstance(mapped, LakeFormationPermissionError)
    assert isinstance(mapped, PermissionDeniedError)


async def test_list_jobs_page_maps_access_denied_from_aws_call() -> None:
    client, glue, _, _ = _client()
    glue.get_jobs.side_effect = _client_error("AccessDeniedException", "denied")

    with pytest.raises(PermissionDeniedError, match="denied"):
        await client.list_jobs_page()


async def test_missing_required_wire_field_maps_to_validation_error() -> None:
    client, glue, _, _ = _client()
    glue.get_jobs.return_value = {
        "Jobs": [
            {
                "Name": "missing-role",
                "Command": {"Name": "glueetl"},
            }
        ]
    }

    with pytest.raises(ValidationError, match="malformed Glue response"):
        await client.list_jobs_page()


@pytest.mark.parametrize("error_type", [RuntimeError, TypeError])
async def test_unrelated_programming_error_is_not_rewritten(
    error_type: type[Exception],
) -> None:
    client, glue, _, _ = _client()
    sentinel = error_type("test sentinel")
    original_traceback: list[object] = []

    async def _raise_unknown(**_kwargs: object) -> None:
        try:
            raise sentinel
        except Exception as exc:
            original_traceback.append(exc.__traceback__)
            raise

    glue.get_jobs.side_effect = _raise_unknown

    with pytest.raises(error_type, match="test sentinel") as raised:
        await client.list_jobs_page()

    assert raised.value is sentinel
    assert raised.value.__context__ is None
    assert raised.value.__cause__ is None
    traceback_nodes: list[object] = []
    frame_names: list[str] = []
    tb = raised.value.__traceback__
    while tb is not None:
        traceback_nodes.append(tb)
        frame_names.append(tb.tb_frame.f_code.co_name)
        tb = tb.tb_next
    assert original_traceback[0] in traceback_nodes
    assert "_raise_unknown" in frame_names


async def test_list_jobs_page_forwards_the_continuation_token() -> None:
    """The Jobs paginator was the only Glue paginator without a paging test.

    Its siblings (databases, tables, partitions, job runs, crawlers) all pin
    that `start_token` becomes `NextToken`; dropping it here survived the whole
    suite while the Jobs pane silently re-fetched page 1 forever — a workspace
    with more than 100 jobs could never show job 101.
    """
    client, glue, _, _ = _client()
    glue.get_jobs.return_value = {
        "Jobs": [
            {
                "Name": "job-on-page-2",
                "Role": "GlueJobRole",
                "Command": {"Name": "glueetl"},
            }
        ],
        "NextToken": "page-3",
    }

    rows, token = await client.list_jobs_page(start_token="page-2")

    assert [row.name for row in rows] == ["job-on-page-2"]
    assert token == "page-3"
    glue.get_jobs.assert_awaited_once_with(MaxResults=100, NextToken="page-2")


async def test_list_job_runs_page_never_sends_an_empty_states_filter() -> None:
    """An empty selection must omit `States`, even when the service supports it.

    The `bool(states)` operand guards against sending `States: []`, which real
    Glue rejects. The existing empty-filter test uses a stub WITHOUT the
    capability in its service model, so the `_supports_request_parameter`
    operand masked the mutation — `bool(states)` -> True survived. This stub
    advertises the parameter, so only the emptiness check stands.
    """
    client, glue, _, _ = _client()
    glue.meta = SimpleNamespace(
        service_model=SimpleNamespace(
            operation_model=lambda _name: SimpleNamespace(
                input_shape=SimpleNamespace(
                    members={
                        "JobName": object(),
                        "NextToken": object(),
                        "MaxResults": object(),
                        "States": object(),
                    }
                )
            )
        )
    )
    glue.get_job_runs.return_value = {"JobRuns": []}

    await client.list_job_runs_page("daily-etl", states=())

    glue.get_job_runs.assert_awaited_once_with(JobName="daily-etl", MaxResults=200)


async def test_list_crawlers_page_without_a_state_filter_returns_every_row() -> None:
    """`state=None` means unfiltered, not `state == None`.

    Forcing the `is not None` check True filtered every row against `None`, so
    the crawler list rendered empty whenever no state filter was selected — the
    pane's default view. The existing tests always pass a state.
    """
    client, glue, _, _ = _client()
    glue.get_crawlers.return_value = {
        "Crawlers": [
            _crawler("ready", state="READY"),
            _crawler("running", state="RUNNING"),
        ],
    }

    rows, token = await client.list_crawlers_page()

    assert [row.name for row in rows] == ["ready", "running"], (
        "the unfiltered crawler list dropped rows"
    )
    assert token is None


def test_crawler_targets_include_every_target_family() -> None:
    """Delta Lake targets were the one family with no coverage.

    `CatalogTargets`, `IcebergTargets` and `HudiTargets` were all pinned;
    dropping the `DeltaTables` extension survived the whole suite, so a
    crawler's Delta Lake paths silently vanished from the detail pane.
    """
    from aws_tui.domain.glue import _crawler_targets

    targets = _crawler_targets(
        {
            "S3Targets": [{"Path": "s3://a/b"}],
            "DeltaTargets": [{"DeltaTables": ["s3://lake/delta1", "s3://lake/delta2"]}],
            "IcebergTargets": [{"Paths": ["s3://lake/ice1"]}],
            "HudiTargets": [{"Paths": ["s3://lake/hudi1"]}],
        }
    )

    assert "s3://lake/delta1" in targets
    assert "s3://lake/delta2" in targets
    assert "s3://lake/ice1" in targets
    assert "s3://lake/hudi1" in targets
    assert "s3://a/b" in targets


async def test_a_successful_response_that_omits_columns_says_they_have_no_statistics() -> None:
    """A response with rows for part of the request and no error was reported as complete."""
    client, glue, _, _ = _client()
    ref = TableRef("AwsDataCatalog", "analytics", "events", "dev", "us-east-1")
    glue.get_column_statistics_for_table.return_value = {
        "ColumnStatisticsList": [
            {
                "ColumnName": "computed",
                "ColumnType": "string",
                "AnalyzedTime": NOW,
                "StatisticsData": {
                    "Type": "STRING",
                    "StringColumnStatisticsData": {"NumberOfNulls": 0},
                },
            }
        ],
    }

    result = await client.get_column_statistics(ref, ("computed", "not_returned"))

    assert [row.column_name for row in result.rows] == ["computed"]
    assert result.incomplete_reason == "1 of 2 columns have no statistics"
