from dataclasses import replace

import pytest

from aws_tui.demo.in_memory_athena import serialize_result_pages_csv
from aws_tui.demo.seeds import seeded_demo_athena, seeded_demo_fs
from aws_tui.domain.athena import ResultArtifactChangedError, ResultArtifactLimitError
from aws_tui.domain.filesystem import ValidationError


async def test_demo_original_artifact_reads_seeded_bytes_without_starting_sql():
    fs = seeded_demo_fs("demo-dev")
    client = seeded_demo_athena("demo-dev", result_store=fs)
    detail = await client.get_query_execution("q-dev-succeeded")
    expected = serialize_result_pages_csv(client._result_page_order["q-dev-succeeded"])
    chunks = [
        part async for part in client.iter_result_artifact(detail, max_bytes=10000, chunk_bytes=3)
    ]
    assert b"".join(chunks) == expected
    assert all(0 < len(chunk) <= 3 for chunk in chunks)
    assert not any(call.method == "start_query" for call in client.calls)


@pytest.mark.parametrize("reason", ["managed", "stale", "limit"])
async def test_demo_artifact_refuses_unsupported_changed_or_oversized_export(reason):
    client = seeded_demo_athena("demo-dev", result_store=seeded_demo_fs("demo-dev"))
    detail = await client.get_query_execution("q-dev-succeeded")
    if reason == "managed":
        detail = replace(detail, managed_query_results_enabled=True)
        client.query_executions["q-dev-succeeded"] = detail
    elif reason == "stale":
        detail = replace(detail, context=replace(detail.context, database="other"))
    with pytest.raises(ValidationError):
        _ = [
            part
            async for part in client.iter_result_artifact(
                detail, max_bytes=0 if reason == "limit" else 10000
            )
        ]


async def test_demo_artifact_over_the_export_limit_raises_the_limit_error():
    """The demo raised a bare ValidationError, so the export said "could not be completed"."""
    client = seeded_demo_athena("demo-dev", result_store=seeded_demo_fs("demo-dev"))
    detail = await client.get_query_execution("q-dev-succeeded")
    with pytest.raises(ResultArtifactLimitError):
        _ = [part async for part in client.iter_result_artifact(detail, max_bytes=1)]


class _MisreportedSizeStore:
    """Delegates to a demo file system but reports a stat size off by ``delta`` bytes."""

    def __init__(self, inner, delta):
        self._inner = inner
        self._delta = delta

    def __getattr__(self, name):
        return getattr(self._inner, name)

    async def stat(self, path):
        entry = await self._inner.stat(path)
        return replace(entry, size=entry.size + self._delta)


@pytest.mark.parametrize("delta", [-1, 1], ids=["longer", "shorter"])
async def test_demo_artifact_that_differs_from_its_stat_size_raises_the_changed_error(delta):
    """A stream longer or shorter than its stat size means the object changed after the review."""
    store = _MisreportedSizeStore(seeded_demo_fs("demo-dev"), delta)
    client = seeded_demo_athena("demo-dev", result_store=store)
    detail = await client.get_query_execution("q-dev-succeeded")
    with pytest.raises(ResultArtifactChangedError):
        _ = [part async for part in client.iter_result_artifact(detail, max_bytes=10000)]
