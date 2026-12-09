"""Which Athena execution owns an output location, shared by the history and results models."""

from __future__ import annotations

from aws_tui.domain.query import QueryContext, QueryExecutionDetail


def execution_identity_belongs_to(
    detail: QueryExecutionDetail,
    expected: QueryContext,
) -> bool:
    # The S3 output is identified by the connection, region and workgroup that ran it. The
    # database is not part of that identity: an execution from another database in the same
    # workgroup still owns its output location.
    ref = detail.summary.ref
    return (
        ref.connection_name == detail.context.connection_name
        and ref.region == detail.context.region
        and ref.workgroup == detail.context.workgroup
        and (detail.context.connection_name, detail.context.region, detail.context.workgroup)
        == (expected.connection_name, expected.region, expected.workgroup)
    )
