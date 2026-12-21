"""One source's unreadable secrets must not stop the app from using another source.

Startup, the boot chain and Shift+S list sources without secrets and read the
keychain only for the source that they are about to use.
"""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

from aws_tui.app import AwsTuiApp
from aws_tui.composition import build_app_context
from aws_tui.infra.config_store import ConnectionEntry
from aws_tui.infra.connection_resolver import ConnectionResolver
from aws_tui.infra.keychain import InMemoryKeychain
from aws_tui.ui.widgets.dual_pane import DualPane
from aws_tui.vm.chrome.focus_coordinator_vm import FocusSlot
from tests.helpers import drain_workers, wait_until
from tests.integration.test_aws_profile_env import _make_app_with_two_profiles


class _Keychain(InMemoryKeychain):
    """Counts reads, records whether they ran on the main thread, and can lock services."""

    def __init__(self, locked: set[str] | None = None) -> None:
        super().__init__()
        self.locked = locked or set()
        self.reads: list[str] = []
        self.on_main_thread: list[bool] = []

    def get(self, service: str, key: str) -> str | None:
        self.reads.append(service)
        self.on_main_thread.append(threading.current_thread() is threading.main_thread())
        if service in self.locked:
            raise RuntimeError("keychain locked")
        return super().get(service, key)


def _store_source(app: AwsTuiApp, keychain: _Keychain, name: str) -> None:
    app._app_ctx.config_store.add_connection(
        ConnectionEntry(
            name=name,
            kind="s3-compatible",
            credentials=f"keychain:{name}-service",
            endpoint_url="https://objects.example.test",
            region="us-east-1",
        )
    )
    keychain.set(f"{name}-service", "access_key_id", f"{name}-id")
    keychain.set(f"{name}-service", "secret_access_key", f"{name}-secret")


def _startup_app(tmp_path: Path, keychain: _Keychain, *, default: str, sources: list[str]):
    app = _make_app_with_two_profiles(tmp_path, default_profile="default")
    ctx = app._app_ctx
    ctx.connection_resolver = ConnectionResolver(
        config_store=ctx.config_store,
        keychain=keychain,
        aws_config_path=tmp_path / "aws-config",
        aws_credentials_path=tmp_path / "aws-credentials",
    )
    ctx.config_store.add_connection(
        ConnectionEntry(name="work", kind="aws", profile="sso-dev", region="us-east-1")
    )
    for name in sources:
        _store_source(app, keychain, name)
    text = ctx.config_store.path.read_text()
    ctx.config_store.path.write_text(f'[defaults]\nconnection = "{default}"\n\n{text}')
    keychain.reads.clear()
    return app


def test_startup_opens_the_default_when_another_sources_keychain_is_locked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    monkeypatch.delenv("AWS_DEFAULT_PROFILE", raising=False)
    keychain = _Keychain(locked={"minio-service"})
    app = _startup_app(tmp_path, keychain, default="work", sources=["minio"])

    chosen = app._resolve_initial_connection()  # type: ignore[attr-defined]

    assert chosen is not None
    assert chosen.name == "work"
    assert keychain.reads == []


def test_startup_reads_the_secrets_of_the_chosen_source_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    monkeypatch.delenv("AWS_DEFAULT_PROFILE", raising=False)
    keychain = _Keychain(locked={"ceph-service"})
    app = _startup_app(tmp_path, keychain, default="minio", sources=["minio", "ceph"])

    chosen = app._resolve_initial_connection()  # type: ignore[attr-defined]

    assert chosen is not None
    assert (chosen.name, chosen.access_key_id) == ("minio", "minio-id")
    assert set(keychain.reads) == {"minio-service"}


def test_startup_falls_back_to_setup_when_the_chosen_sources_secrets_fail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    monkeypatch.delenv("AWS_DEFAULT_PROFILE", raising=False)
    keychain = _Keychain(locked={"minio-service"})
    app = _startup_app(tmp_path, keychain, default="minio", sources=["minio"])

    assert app._resolve_initial_connection() is None  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_boot_chain_lists_without_secrets_and_reads_each_candidate_off_the_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    monkeypatch.delenv("AWS_DEFAULT_PROFILE", raising=False)
    keychain = _Keychain(locked={"ceph-service"})
    app = _startup_app(tmp_path, keychain, default="work", sources=["minio", "ceph"])
    initial = app._resolve_initial_connection()  # type: ignore[attr-defined]
    assert initial is not None

    chain = app._build_attempt_chain(initial)  # type: ignore[attr-defined]

    assert [connection.name for connection in chain][:3] == ["work", "minio", "ceph"]
    assert keychain.reads == []
    minio = await app._read_chain_secrets(chain[1])  # type: ignore[attr-defined]
    assert minio is not None
    assert minio.secret_access_key == "minio-secret"
    assert await app._read_chain_secrets(chain[2]) is None  # type: ignore[attr-defined]
    assert keychain.on_main_thread
    assert not any(keychain.on_main_thread)


async def test_swap_source_skips_a_source_whose_secrets_cannot_be_read(tmp_path, monkeypatch):
    """Shift+S stopped at a source with a locked keychain entry on every press."""
    from aws_tui.demo.in_memory_fs import InMemoryFS
    from aws_tui.infra.config_store import ConfigStore

    store = ConfigStore(path=tmp_path / "sources" / "config.toml")
    keychain = _Keychain(locked={"stored-0-service"})
    for index in range(2):
        store.add_connection(
            ConnectionEntry(
                name=f"stored-{index}",
                kind="s3-compatible",
                credentials=f"keychain:stored-{index}-service",
                endpoint_url="https://objects.example.test",
                region="us-east-1",
            )
        )
        keychain.set(f"stored-{index}-service", "access_key_id", f"id-{index}")
        keychain.set(f"stored-{index}-service", "secret_access_key", f"secret-{index}")
    resolver = ConnectionResolver(
        config_store=store,
        keychain=keychain,
        aws_config_path=tmp_path / "missing-aws-config",
        aws_credentials_path=tmp_path / "missing-aws-credentials",
    )
    ctx = build_app_context(config_dir=tmp_path, demo=True, cache_dir=tmp_path / "cache")
    app = AwsTuiApp(ctx)
    opened = []
    monkeypatch.setattr(
        app,
        "_make_s3_provider_for_connection",
        lambda c: opened.append((c.name, c.access_key_id)) or InMemoryFS(),
    )
    try:
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause()
            pane = app.query_one(DualPane).vm.left
            await wait_until(lambda: len(pane.entries) > 2, what="demo file rows")
            await pilot.press("tab")
            await wait_until(
                lambda: ctx.focus_coordinator.focused_slot is FocusSlot.S3_LEFT,
                what="file pane focus",
            )
            ctx.connection_resolver = resolver
            # The ring is local, stored-0, stored-1; the demo source is not in it.
            await pilot.press("S")
            await drain_workers(app)
            await wait_until(lambda: pane.current_connection_key is None, what="local source")
            keychain.reads.clear()
            keychain.on_main_thread.clear()
            await pilot.press("S")
            await drain_workers(app)
            await wait_until(
                lambda: pane.current_connection_key == ("s3-compatible", "stored-1"),
                what="the pane to skip stored-0 and use stored-1",
            )
            assert opened == [("stored-1", "id-1")]
            assert set(keychain.reads) == {"stored-0-service", "stored-1-service"}
            assert keychain.on_main_thread
            assert not any(keychain.on_main_thread)
            toasts = {
                toast.model.id: toast.model.text for toast in ctx.root_vm.chrome.toast_stack.toasts
            }
            assert toasts["source-secrets-failed"].endswith("could not use stored-0 — skipped")
    finally:
        ctx.root_vm.dispose()
        ctx.log_sink.close()
