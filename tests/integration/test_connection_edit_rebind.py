"""An edited S3-compatible connection rebinds its panes without ending the app."""

from __future__ import annotations

from pathlib import Path

import pytest

from aws_tui import composition
from aws_tui.app import AwsTuiApp
from aws_tui.composition import build_app_context
from aws_tui.demo.in_memory_fs import InMemoryFS
from aws_tui.infra.aws_session import TokenProbeResult, TokenState
from aws_tui.infra.keychain import InMemoryKeychain
from aws_tui.services.s3 import S3Service
from aws_tui.vm.messages import ConnectionListChangedMessage
from tests.helpers import drain_workers, wait_until

_CONFIG = """
[connections.minio]
kind = "s3-compatible"
endpoint_url = "http://127.0.0.1:9"
region = "us-east-1"
credentials = "env:REBIND_MINIO_"

[defaults]
connection = "minio"
"""


def _app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[AwsTuiApp, S3Service]:
    monkeypatch.setenv("REBIND_MINIO_ACCESS_KEY_ID", "AKIAREBIND")
    monkeypatch.setenv("REBIND_MINIO_SECRET_ACCESS_KEY", "rebind-secret")
    monkeypatch.setattr(composition, "Keyring", InMemoryKeychain)
    config = tmp_path / "config"
    config.mkdir()
    (config / "config.toml").write_text(_CONFIG, encoding="utf-8")
    ctx = build_app_context(config_dir=config, cache_dir=tmp_path / "cache")
    ctx.aws_session.probe_token = lambda _connection: TokenProbeResult(TokenState.CONNECTED)
    service = ctx.registry.get("s3")
    assert isinstance(service, S3Service)
    service._s3_fs_factory = lambda _connection: InMemoryFS()
    local = tmp_path / "local"
    local.mkdir()
    service._local_root = local
    return AwsTuiApp(ctx), service


@pytest.mark.asyncio
async def test_an_edit_whose_keys_cannot_be_read_keeps_both_panes_and_the_app(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The rebind raised AuthRequiredError in an exit-on-error worker and ended the app."""
    app, service = _app(tmp_path, monkeypatch)
    ctx = app.app_ctx
    async with app.run_test(size=(120, 40)):
        await drain_workers(app)
        dual = ctx.root_vm.content_host.current
        conn = ctx.connection_resolver.resolve("minio")
        for pane in (dual.left, dual.right):
            if pane.current_connection_key != ("s3-compatible", "minio"):
                await app._rebind_pane_to_connection(pane, conn)
        assert dual.left.current_connection_key == dual.right.current_connection_key

        monkeypatch.delenv("REBIND_MINIO_ACCESS_KEY_ID")
        monkeypatch.delenv("REBIND_MINIO_SECRET_ACCESS_KEY")
        service._s3_fs_factory = None  # the real provider build reads the keys
        ctx.hub.send(ConnectionListChangedMessage(names=("minio",), change="updated"))

        toasts = ctx.root_vm.chrome.toast_stack
        await wait_until(
            lambda: any("keeping current source" in toast.model.text for toast in toasts.toasts),
            what="authentication toast",
        )
        await drain_workers(app)
        assert app.crash_report is None
        assert app._exception is None
        assert dual.left.current_connection_key == ("s3-compatible", "minio")
        assert dual.right.current_connection_key == ("s3-compatible", "minio")
