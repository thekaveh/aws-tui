"""Runtime smoke coverage for declared direct dependency floors."""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from pathlib import Path

import aioboto3
import pytest

from aws_tui.app import AwsTuiApp
from aws_tui.composition import build_app_context
from aws_tui.domain.filesystem import PathRef
from aws_tui.domain.local_fs import LocalFS
from aws_tui.domain.sql_policy import QueryRejectedError, ReadOnlySqlPolicy
from aws_tui.infra.config_store import Config, ConfigStore, Defaults, Keybindings
from aws_tui.infra.duckdb import ICEBERG_EXTENSIONS, DuckDbOutcome, NativeDuckDb

DUCKDB_FLOOR_OPT_IN = "AWS_TUI_DUCKDB_FLOOR"


@pytest.mark.asyncio
async def test_local_filesystem_floor_reads_and_writes(tmp_path: Path) -> None:
    async def source() -> AsyncIterator[bytes]:
        yield b"floor-compatible"

    fs = LocalFS(root=tmp_path)
    path = PathRef.from_posix("/payload.txt")

    await fs.write_stream(path, source(), total_size=16)

    stream = await fs.read_stream(path)
    chunks = [chunk async for chunk in stream]
    assert b"".join(chunks) == b"floor-compatible"
    assert [entry.name for entry in await fs.list(PathRef.from_posix("/"))] == ["payload.txt"]


def test_sqlglot_floor_enforces_read_only_policy() -> None:
    policy = ReadOnlySqlPolicy()

    assert policy.validate("SELECT * FROM analytics.events") == ("SELECT * FROM analytics.events")
    with pytest.raises(QueryRejectedError):
        policy.validate("DELETE FROM analytics.events")


@pytest.mark.asyncio
async def test_aioboto3_floor_constructs_public_s3_client() -> None:
    session = aioboto3.Session()

    async with session.client(
        "s3",
        region_name="us-east-1",
        aws_access_key_id="floor-test",
        aws_secret_access_key="floor-test",
        endpoint_url="http://127.0.0.1:1",
    ) as client:
        assert client.meta.service_model.service_name == "s3"


@pytest.mark.asyncio
async def test_textual_and_tomli_w_floors_construct_and_round_trip(tmp_path: Path) -> None:
    store = ConfigStore(path=tmp_path / "config.toml")
    expected = Config(
        connections={},
        defaults=Defaults(theme="carbon"),
        keybindings=Keybindings(),
    )
    store.save(expected)

    ctx = build_app_context(
        config_dir=tmp_path / "app-config",
        cache_dir=tmp_path / "cache",
        demo=True,
    )
    app = AwsTuiApp(ctx)

    try:
        assert store.load() == expected
        assert app._app_ctx is ctx
    finally:
        await app._aws_tui_shutdown()


@pytest.mark.skipif(
    os.environ.get(DUCKDB_FLOOR_OPT_IN) != "1",
    reason=(
        "set AWS_TUI_DUCKDB_FLOOR=1 to run: INSTALL fetches DuckDB extensions over "
        "the network into the real ~/.duckdb"
    ),
)
def test_duckdb_floor_loads_iceberg_extensions_and_supports_interrupt() -> None:
    """The declared duckdb floor must actually provide what the port uses.

    Opt-in: runs only when AWS_TUI_DUCKDB_FLOOR=1 is set, which the
    lowest-supported-dependencies jobs in ci.yml and release.yml both do. Those
    jobs install the duckdb extra at the lowest resolution, so this exercises the
    declared floor itself. Everywhere else it is skipped. The INSTALL statements
    need the network, and DuckDB writes its extension cache under the real $HOME,
    which the test fixture's Path.home patch does not cover. The importorskip
    keeps it green when the extra is not installed.
    """
    duckdb = pytest.importorskip("duckdb")

    connection = duckdb.connect()
    try:
        for extension in ICEBERG_EXTENSIONS:
            connection.execute(f"INSTALL {extension}")
            connection.execute(f"LOAD {extension}")
        connection.execute("SET unsafe_enable_version_guessing = true")
        assert hasattr(connection, "interrupt")
        assert issubclass(duckdb.HTTPException, duckdb.Error)
        assert issubclass(duckdb.InterruptException, duckdb.Error)
    finally:
        connection.close()

    # T1a: no job anywhere else exercises the *port*'s real statements against a
    # real engine -- everything above drives raw duckdb. NativeDuckDb.query runs
    # the same INSTALL/LOAD statements before it reaches the bogus profile, so on
    # a cold extension cache it needs the network. The bogus profile only keeps
    # this run away from any real AWS profile; it does not make the test offline.
    result = NativeDuckDb().query(
        "SELECT 1", profile="definitely-not-a-real-profile", region="us-east-1"
    )
    # Eager credential validation arrived in duckdb 1.4.0. At the declared 1.3
    # floor, `CREATE OR REPLACE SECRET ... PROFILE '<nonexistent>'` is accepted
    # without validation, so the statement simply succeeds and there is no auth
    # failure to classify. Verified against real 1.3.0 and 1.4.0 engines: 1.3.0
    # accepts the secret, 1.4.0 raises "Failed to load profile ... in
    # credentials file". AUTH_REQUIRED is therefore a 1.4+ refinement, not a
    # floor guarantee -- on 1.3 a bad profile degrades to a later, less precise
    # outcome rather than misreporting success of a real read.
    if tuple(int(part) for part in duckdb.__version__.split(".")[:2]) >= (1, 4):
        assert result.outcome is DuckDbOutcome.AUTH_REQUIRED
    else:
        # What must hold at every supported version: a result, never a raise.
        assert result.outcome is DuckDbOutcome.OK
