"""Full-app contracts for durable in-session credential recovery."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path

import pytest
from textual.app import ComposeResult
from textual.containers import Container
from textual.widgets import Static

from aws_tui import app as app_module
from aws_tui.app import AwsTuiApp
from aws_tui.composition import AppContext, build_app_context
from aws_tui.demo.in_memory_fs import InMemoryFS
from aws_tui.demo.in_memory_glue import InMemoryGlue
from aws_tui.domain.data_catalog import TableFormat
from aws_tui.domain.emr_logs import FilterMode, LogFileKind, LogFilter
from aws_tui.domain.filesystem import (
    AuthRequiredError,
    FileEntry,
    PathRef,
    PermissionDeniedError,
)
from aws_tui.infra.aws_session import TokenProbeResult, TokenState
from aws_tui.infra.connection_resolver import Connection
from aws_tui.services.athena import AthenaService
from aws_tui.services.glue import GlueService
from aws_tui.ui.widgets.athena.page import AthenaPage
from aws_tui.ui.widgets.emr_serverless.application_picker import ApplicationPicker
from aws_tui.ui.widgets.emr_serverless.job_run_detail_pane import JobRunDetailPane
from aws_tui.ui.widgets.emr_serverless.job_run_logs_pane import JobRunLogsPane
from aws_tui.ui.widgets.nav_menu import NavMenu
from aws_tui.ui.widgets.service_source_header import ServiceSourceHeader
from aws_tui.vm.athena.page_vm import AthenaPageVM
from aws_tui.vm.emr_serverless.page_vm import EmrServerlessPageVM
from aws_tui.vm.file_manager.pane_vm import PaneState
from aws_tui.vm.glue.page_vm import GluePageVM
from tests.helpers import EVENT_TIMEOUT_SECONDS, wait_until
from tests.integration.test_emr_page import (
    _AWS_TOML,
    _MULTI_PROFILE_AWS_TOML,
    _make_ctx_with_emr_fake,
    _prep,
)
from tests.integration.test_glue_page import open_service
from tests.unit.vm.athena.test_page_vm import PageClient
from tests.unit.vm.glue._fake_glue import seeded_glue
from tests.unit.vm.glue.test_iceberg_vm import RecordingInspector
from tests.unit.vm.glue.test_page_vm import make_page_vm


async def _stream(payload: bytes) -> AsyncIterator[bytes]:
    yield payload


class RecordingRecoveryFS(InMemoryFS):
    def __init__(self) -> None:
        super().__init__()
        self.list_calls: list[PathRef] = []
        self.operation_log: list[str] = []
        self.failure: BaseException | None = None
        self.failure_on_call: int | None = None
        self.block = False
        self.block_on_call: int | None = None
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def list(self, path: PathRef) -> list[FileEntry]:
        self.list_calls.append(path)
        self.operation_log.append("list")
        call_number = len(self.list_calls)
        if self.block or self.block_on_call == call_number:
            self.started.set()
            await self.release.wait()
        if self.failure is not None and (
            self.failure_on_call is None or self.failure_on_call == call_number
        ):
            raise self.failure
        return await super().list(path)


def _dual_projection(app: AwsTuiApp) -> tuple[object, ...]:
    dual = app._dual_pane()
    assert dual is not None
    return (
        dual,
        dual.left.provider,
        dual.left.path,
        dual.left.entries,
        dual.left.state,
        dual.right.provider,
        dual.right.path,
        dual.right.entries,
        dual.right.state,
        app.app_ctx.root_vm.active_connection,
        app.app_ctx.root_vm.active_auth_state,
        app.app_ctx.root_vm.content_host.current_id,
    )


async def _await_local_fallback(app: AwsTuiApp) -> None:
    await wait_until(
        lambda: app._chain_resolved_to_local and app._dual_pane() is not None,
        what="credential failure to mount the local-only S3 fallback",
    )
    await wait_until(
        lambda: (
            (dual := app._dual_pane()) is not None
            and dual.left.state.value != "loading"
            and dual.right.state.value != "loading"
        ),
        what="both local fallback panes to finish their initial listing",
    )


def _connected_probe(_connection: object) -> TokenProbeResult:
    return TokenProbeResult(state=TokenState.CONNECTED)


def _mount_athena_for_recovery(
    tmp_path: Path,
) -> tuple[AwsTuiApp, AppContext, AthenaService, PageClient]:
    ctx = build_app_context(
        config_dir=tmp_path / "config",
        cache_dir=tmp_path / "cache",
        demo=True,
    )
    ctx.aws_session.probe_token = _connected_probe  # type: ignore[method-assign]
    service = ctx.registry.get("athena")
    assert isinstance(service, AthenaService)
    initial = PageClient(connection_name="demo-dev", region="us-east-1")
    service._client_factory = lambda _connection: initial  # type: ignore[attr-defined]
    return AwsTuiApp(ctx), ctx, service, initial


@pytest.mark.asyncio
async def test_authenticate_during_quit_does_not_start_new_recovery(tmp_path, monkeypatch):
    app, ctx, service, _ = _mount_athena_for_recovery(tmp_path)
    draining = asyncio.Event()
    release = asyncio.Event()
    original_shutdown = ctx.command_palette_vm.shutdown
    candidates = []

    async def blocked_shutdown():
        draining.set()
        await release.wait()
        await original_shutdown()

    def candidate_factory(_connection):
        client = PageClient(connection_name="demo-dev", region="us-east-1")
        candidates.append(client)
        return client

    monkeypatch.setattr(ctx.command_palette_vm, "shutdown", blocked_shutdown)
    async with app.run_test(size=(120, 40)) as pilot:
        await open_service(ctx, pilot, "athena")
        service._client_factory = candidate_factory
        app.action_dispatch("app.quit")
        await asyncio.wait_for(draining.wait(), timeout=EVENT_TIMEOUT_SECONDS)
        try:
            assert app._service_navigation_closed
            assert app._auth_recovery_task is None
            dispatched = app.action_dispatch("auth.authenticate")
            if dispatched is not None:
                await dispatched
            assert candidates == []
            assert app._auth_recovery_task is None
        finally:
            release.set()
            await app._aws_tui_shutdown()


@pytest.mark.asyncio
async def test_expired_source_recovers_in_place_from_the_a_key(app_context_factory) -> None:  # type: ignore[no-untyped-def]
    remote = RecordingRecoveryFS()
    await remote.write_stream(PathRef(("recovered.txt",)), _stream(b"ready"))
    ctx = app_context_factory(fs=remote)
    token_state = TokenState.MISSING
    ctx.aws_session.probe_token = lambda _connection: TokenProbeResult(  # type: ignore[method-assign]
        state=token_state
    )
    app = AwsTuiApp(ctx)

    async with app.run_test(size=(110, 34)) as pilot:
        await _await_local_fallback(app)
        dual = app._dual_pane()
        assert dual is not None
        right_before = (dual.right.provider, dual.right.path, dual.right.entries)
        original = ctx.root_vm.active_connection
        assert original is not None
        assert ctx.root_vm.active_auth_state is TokenState.MISSING
        remote.list_calls.clear()
        remote.operation_log.clear()

        token_state = TokenState.CONNECTED
        await pilot.press("a")
        await wait_until(
            lambda: ctx.root_vm.active_auth_state is TokenState.CONNECTED,
            what="credential recovery to publish connected auth",
        )

        assert ctx.root_vm.active_connection is not None
        assert (
            ctx.root_vm.active_connection.kind,
            ctx.root_vm.active_connection.name,
            ctx.root_vm.active_connection.region,
        ) == (original.kind, original.name, original.region)
        assert ctx.root_vm.content_host.current_id == "s3"
        assert dual.left.current_connection_key == (original.kind, original.name)
        assert dual.left.path == PathRef(())
        assert [entry.entry.name for entry in dual.left.entries] == ["recovered.txt"]
        assert (dual.right.provider, dual.right.path, dual.right.entries) == right_before
        assert remote.list_calls == [PathRef(())]
        assert remote.operation_log == ["list"]
        assert app._chain_resolved_to_local is False


@pytest.mark.asyncio
async def test_denied_recovery_preserves_local_fallback_and_auth(app_context_factory) -> None:  # type: ignore[no-untyped-def]
    remote = RecordingRecoveryFS()
    ctx = app_context_factory(fs=remote)
    token_state = TokenState.MISSING
    ctx.aws_session.probe_token = lambda _connection: TokenProbeResult(  # type: ignore[method-assign]
        state=token_state
    )
    app = AwsTuiApp(ctx)

    async with app.run_test(size=(110, 34)):
        await _await_local_fallback(app)
        before = _dual_projection(app)
        remote.failure = PermissionDeniedError("secret denial detail")
        token_state = TokenState.CONNECTED

        await app.action_authenticate()

        assert _dual_projection(app) == before
        assert ctx.root_vm.active_auth_state is TokenState.MISSING
        assert remote.operation_log == ["list"]
        toast = ctx.root_vm.chrome.toast_stack.toasts[-1].model
        assert toast.id == "credential-recovery-access-denied"
        assert "does not have permission" in toast.text
        assert "secret denial detail" not in toast.text


_TWO_UNREACHABLE_MINIO_TOML = (
    "".join(
        f"[connections.{name}]\n"
        'kind = "s3-compatible"\n'
        'endpoint_url = "http://127.0.0.1:1"\n'  # unreachable on purpose
        'region = "us-east-1"\n'
        'credentials = "static"\n'
        'access_key_id = "AKIATEST"\n'
        'secret_access_key = "SECRETTEST"\n'
        "force_path_style = true\n"
        "verify_tls = false\n\n"
        for name in ("first", "second")
    )
    + '[defaults]\nconnection = "first"\n'
)


@pytest.mark.asyncio
async def test_retry_after_exhausted_chain_targets_the_selected_connection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every candidate fails, so the chain leaves its last candidate active.

    The fallback remembers the selected connection, and the banner, the service pages and the
    retry must all name that one. A failed retry changes none of it.
    """
    ctx = build_app_context(
        config_dir=_prep(tmp_path, _TWO_UNREACHABLE_MINIO_TOML),
        cache_dir=tmp_path / "cache",
    )
    attempts: list[str] = []
    resolved: list[str] = []
    retried: list[str] = []

    async def unreachable(self: AwsTuiApp, connection: Connection, *, timeout: float) -> str:
        # The real attempt switches the active source to each candidate before it fails.
        del timeout
        attempts.append(connection.name)
        await self.service_navigation.switch_connection(
            self.app_ctx.root_vm, connection, TokenState.CONNECTED
        )
        return "unreachable"

    real_resolve = ctx.connection_resolver.resolve

    def recording_resolve(name: str) -> Connection:
        resolved.append(name)
        return real_resolve(name)

    async def failing_retry(
        self: AwsTuiApp,
        *,
        connection: Connection,
        resolved: Connection,
        revision: int,
        service_id: str,
        hosted: object,
    ) -> PaneState:
        del self, resolved, revision, service_id, hosted
        retried.append(connection.name)
        return PaneState.UNREACHABLE

    monkeypatch.setattr(AwsTuiApp, "_try_connection", unreachable)
    monkeypatch.setattr(AwsTuiApp, "_refresh_source_for_credential_recovery", failing_retry)
    monkeypatch.setattr(ctx.connection_resolver, "resolve", recording_resolve)
    app = AwsTuiApp(ctx)

    async with app.run_test(size=(120, 40)):
        await _await_local_fallback(app)
        root = ctx.root_vm
        dual = app._dual_pane()
        assert dual is not None
        assert attempts == ["first", "second"]
        assert root.active_connection is not None
        assert root.active_connection.name == "first"
        assert "first" in app._compact_identity()
        assert "second" not in app._compact_identity()
        banner_before = app._compact_identity()
        auth_before = root.active_auth_state
        connection_before = root.active_connection

        resolved.clear()
        await app.action_authenticate()

        assert resolved == ["first"]
        assert retried == ["first"]
        # A failed retry leaves the fallback as it was: same local panes, connection, auth and banner.
        assert app._dual_pane() is dual
        assert root.active_connection == connection_before
        assert root.active_auth_state is auth_before
        assert app._compact_identity() == banner_before
        assert root.content_host.current_id == "s3"
        assert app._chain_resolved_to_local is True


@pytest.mark.asyncio
async def test_concurrent_retries_coalesce_to_one_provider_read(app_context_factory) -> None:  # type: ignore[no-untyped-def]
    remote = RecordingRecoveryFS()
    await remote.write_stream(PathRef(("ready.txt",)), _stream(b"ready"))
    ctx = app_context_factory(fs=remote)
    token_state = TokenState.MISSING
    ctx.aws_session.probe_token = lambda _connection: TokenProbeResult(  # type: ignore[method-assign]
        state=token_state
    )
    app = AwsTuiApp(ctx)

    async with app.run_test(size=(110, 34)):
        await _await_local_fallback(app)
        remote.block = True
        remote.list_calls.clear()
        remote.operation_log.clear()
        token_state = TokenState.CONNECTED

        first = asyncio.create_task(app.action_authenticate())
        await asyncio.wait_for(remote.started.wait(), timeout=EVENT_TIMEOUT_SECONDS)
        second = asyncio.create_task(app.action_authenticate())
        await asyncio.sleep(0)
        remote.release.set()
        await asyncio.gather(first, second)

        assert remote.list_calls == [PathRef(())]
        assert remote.operation_log == ["list"]
        assert ctx.root_vm.active_auth_state is TokenState.CONNECTED


@pytest.mark.asyncio
async def test_source_change_away_and_back_discards_held_recovery(app_context_factory) -> None:  # type: ignore[no-untyped-def]
    remote = RecordingRecoveryFS()
    await remote.write_stream(PathRef(("stale.txt",)), _stream(b"stale"))
    ctx = app_context_factory(fs=remote)
    token_state = TokenState.MISSING
    ctx.aws_session.probe_token = lambda _connection: TokenProbeResult(  # type: ignore[method-assign]
        state=token_state
    )
    app = AwsTuiApp(ctx)

    async with app.run_test(size=(110, 34)):
        await _await_local_fallback(app)
        before = _dual_projection(app)
        original = ctx.root_vm.active_connection
        assert original is not None
        other = replace(original, name="other")
        remote.block = True
        token_state = TokenState.CONNECTED
        recovering = asyncio.create_task(app.action_authenticate())
        await asyncio.wait_for(remote.started.wait(), timeout=EVENT_TIMEOUT_SECONDS)

        ctx.root_vm.refresh_connection_state(other, TokenState.CONNECTED)
        ctx.root_vm.refresh_connection_state(original, TokenState.MISSING)
        remote.release.set()
        await recovering

        assert _dual_projection(app) == before
        assert remote.list_calls == [PathRef(())]


@pytest.mark.asyncio
async def test_same_name_with_different_region_is_rejected_before_read(app_context_factory) -> None:  # type: ignore[no-untyped-def]
    remote = RecordingRecoveryFS()
    ctx = app_context_factory(fs=remote)
    token_state = TokenState.MISSING
    ctx.aws_session.probe_token = lambda _connection: TokenProbeResult(  # type: ignore[method-assign]
        state=token_state
    )
    app = AwsTuiApp(ctx)

    async with app.run_test(size=(110, 34)):
        await _await_local_fallback(app)
        before = _dual_projection(app)
        original = ctx.root_vm.active_connection
        assert original is not None
        ctx.connection_resolver.resolve = lambda _name: replace(  # type: ignore[method-assign]
            original, region="eu-west-1"
        )
        token_state = TokenState.CONNECTED

        await app.action_authenticate()

        assert _dual_projection(app) == before
        assert remote.list_calls == []


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("profile", "different-account"),
        ("endpoint_url", "https://different-endpoint.example.test"),
    ],
)
@pytest.mark.asyncio
async def test_same_name_and_region_with_changed_binding_is_rejected_before_read(
    app_context_factory,  # type: ignore[no-untyped-def]
    field: str,
    value: str,
) -> None:
    remote = RecordingRecoveryFS()
    ctx = app_context_factory(fs=remote)
    token_state = TokenState.MISSING
    ctx.aws_session.probe_token = lambda _connection: TokenProbeResult(  # type: ignore[method-assign]
        state=token_state
    )
    app = AwsTuiApp(ctx)

    async with app.run_test(size=(110, 34)):
        await _await_local_fallback(app)
        before = _dual_projection(app)
        original = ctx.root_vm.active_connection
        assert original is not None
        changed = replace(original, **{field: value})
        ctx.connection_resolver.resolve = lambda _name: changed  # type: ignore[method-assign]
        token_state = TokenState.CONNECTED

        await app.action_authenticate()

        assert _dual_projection(app) == before
        assert remote.list_calls == []


@pytest.mark.asyncio
async def test_two_remote_panes_do_not_partially_commit_when_second_read_fails(
    app_context_factory,  # type: ignore[no-untyped-def]
) -> None:
    remote = RecordingRecoveryFS()
    await remote.write_stream(PathRef(("recovered.txt",)), _stream(b"ready"))
    ctx = app_context_factory(fs=remote)
    token_state = TokenState.MISSING
    ctx.aws_session.probe_token = lambda _connection: TokenProbeResult(  # type: ignore[method-assign]
        state=token_state
    )
    app = AwsTuiApp(ctx)

    async with app.run_test(size=(110, 34)):
        await _await_local_fallback(app)
        dual = app._dual_pane()
        connection = ctx.root_vm.active_connection
        assert dual is not None
        assert connection is not None
        live_left = InMemoryFS()
        live_right = InMemoryFS()
        await live_left.write_stream(PathRef(("left-live.txt",)), _stream(b"left"))
        await live_right.write_stream(PathRef(("right-live.txt",)), _stream(b"right"))
        identity = "aws · test · us-east-1"
        key = (connection.kind, connection.name)
        await dual.left.swap_provider(
            live_left,
            identity_label=identity,
            path_protocol="s3:",
            connection_key=key,
        )
        await dual.right.swap_provider(
            live_right,
            identity_label=identity,
            path_protocol="s3:",
            connection_key=key,
        )
        app._chain_resolved_to_local = False
        before = _dual_projection(app)
        remote.list_calls.clear()
        remote.operation_log.clear()
        remote.failure = PermissionDeniedError("second pane denied")
        remote.failure_on_call = 2
        token_state = TokenState.CONNECTED

        await app.action_authenticate()

        assert _dual_projection(app) == before
        assert remote.list_calls == [PathRef(()), PathRef(())]
        assert remote.operation_log == ["list", "list"]


@pytest.mark.asyncio
async def test_cancelling_shared_attempt_after_first_stage_preserves_both_panes(
    app_context_factory,  # type: ignore[no-untyped-def]
) -> None:
    remote = RecordingRecoveryFS()
    await remote.write_stream(PathRef(("recovered.txt",)), _stream(b"ready"))
    ctx = app_context_factory(fs=remote)
    token_state = TokenState.MISSING
    ctx.aws_session.probe_token = lambda _connection: TokenProbeResult(  # type: ignore[method-assign]
        state=token_state
    )
    app = AwsTuiApp(ctx)

    async with app.run_test(size=(110, 34)):
        await _await_local_fallback(app)
        dual = app._dual_pane()
        connection = ctx.root_vm.active_connection
        assert dual is not None
        assert connection is not None
        key = (connection.kind, connection.name)
        for pane, filename in (
            (dual.left, "left-live.txt"),
            (dual.right, "right-live.txt"),
        ):
            live = InMemoryFS()
            await live.write_stream(PathRef((filename,)), _stream(filename.encode()))
            await pane.swap_provider(
                live,
                identity_label="aws · test · us-east-1",
                path_protocol="s3:",
                connection_key=key,
            )
        app._chain_resolved_to_local = False
        before = _dual_projection(app)
        remote.list_calls.clear()
        remote.operation_log.clear()
        remote.block_on_call = 2
        token_state = TokenState.CONNECTED
        waiter = asyncio.create_task(app.action_authenticate())
        await asyncio.wait_for(remote.started.wait(), timeout=EVENT_TIMEOUT_SECONDS)
        shared = app._auth_recovery_task
        assert shared is not None

        shared.cancel()
        remote.release.set()
        with pytest.raises(asyncio.CancelledError):
            await waiter

        assert _dual_projection(app) == before
        assert remote.list_calls == [PathRef(()), PathRef(())]
        assert remote.operation_log == ["list", "list"]


@pytest.mark.asyncio
async def test_cancelling_one_waiter_does_not_cancel_coalesced_recovery(
    app_context_factory,  # type: ignore[no-untyped-def]
) -> None:
    remote = RecordingRecoveryFS()
    await remote.write_stream(PathRef(("ready.txt",)), _stream(b"ready"))
    ctx = app_context_factory(fs=remote)
    token_state = TokenState.MISSING
    ctx.aws_session.probe_token = lambda _connection: TokenProbeResult(  # type: ignore[method-assign]
        state=token_state
    )
    app = AwsTuiApp(ctx)

    async with app.run_test(size=(110, 34)):
        await _await_local_fallback(app)
        remote.block = True
        remote.list_calls.clear()
        remote.operation_log.clear()
        token_state = TokenState.CONNECTED
        cancelled_waiter = asyncio.create_task(app.action_authenticate())
        await asyncio.wait_for(remote.started.wait(), timeout=EVENT_TIMEOUT_SECONDS)
        surviving_waiter = asyncio.create_task(app.action_authenticate())

        cancelled_waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled_waiter
        remote.release.set()
        await surviving_waiter

        assert remote.list_calls == [PathRef(())]
        assert ctx.root_vm.active_auth_state is TokenState.CONNECTED


@pytest.mark.asyncio
async def test_successful_retry_preserves_existing_remote_path_and_identity(
    app_context_factory,  # type: ignore[no-untyped-def]
) -> None:
    remote = RecordingRecoveryFS()
    await remote.mkdir(PathRef(("folder",)))
    await remote.write_stream(PathRef(("folder", "item.txt")), _stream(b"item"))
    ctx = app_context_factory(fs=remote)
    ctx.aws_session.probe_token = lambda _connection: TokenProbeResult(  # type: ignore[method-assign]
        state=TokenState.CONNECTED
    )
    app = AwsTuiApp(ctx)

    async with app.run_test(size=(110, 34)):
        await wait_until(
            lambda: (
                (dual := app._dual_pane()) is not None
                and dual.left.state.value not in {"loading", "error"}
            ),
            what="initial remote pane to load",
        )
        dual = app._dual_pane()
        assert dual is not None
        await dual.left.navigate_to(PathRef(("folder",)))
        identity = dual.left.viewmodel.border_subtitle
        remote.list_calls.clear()
        remote.operation_log.clear()

        await app.action_authenticate()

        assert dual.left.path == PathRef(("folder",))
        assert dual.left.viewmodel.border_subtitle == identity
        assert [entry.entry.name for entry in dual.left.entries] == ["..", "item.txt"]
        assert remote.list_calls == [PathRef(("folder",))]
        assert remote.operation_log == ["list"]


@pytest.mark.asyncio
async def test_athena_recovery_stages_failure_without_mutating_live_page_or_logging_secret(
    tmp_path: Path,
) -> None:
    app, ctx, service, _initial = _mount_athena_for_recovery(tmp_path)
    try:
        async with app.run_test(size=(120, 40)) as pilot:
            await open_service(ctx, pilot, "athena")
            live_vm = ctx.root_vm.content_host.current
            live_page = app.query_one("#content-athena-page", AthenaPage)
            assert isinstance(live_vm, AthenaPageVM)
            before = (
                live_vm.active_view,
                live_vm.context,
                live_vm.workgroups,
                ctx.root_vm.active_connection,
                ctx.root_vm.active_auth_state,
            )
            candidate_client = PageClient(connection_name="demo-dev", region="us-east-1")
            candidate_client.workgroup_error = RuntimeError("credential-recovery-secret")  # type: ignore[assignment]
            service._client_factory = lambda _connection: candidate_client  # type: ignore[attr-defined]

            await app.action_authenticate()

            assert ctx.root_vm.content_host.current is live_vm
            assert app.query_one("#content-athena-page", AthenaPage) is live_page
            assert (
                live_vm.active_view,
                live_vm.context,
                live_vm.workgroups,
                ctx.root_vm.active_connection,
                ctx.root_vm.active_auth_state,
            ) == before
            toast = ctx.root_vm.chrome.toast_stack.toasts[-1].model
            assert toast.id == "credential-recovery-other"
            assert "credential-recovery-secret" not in toast.text
            ctx.log_sink.flush()
            log_text = ctx.log_sink.path.read_text(encoding="utf-8")
            assert "credential-recovery-secret" not in log_text
            assert "credential_recovery.candidate_failure" in log_text
            assert '"error_type":"RuntimeError"' in log_text
    finally:
        with contextlib.suppress(Exception):
            await ctx.root_vm.content_host.shutdown()
        with contextlib.suppress(Exception):
            ctx.root_vm.dispose()
        ctx.log_sink.close()


@pytest.mark.asyncio
async def test_athena_recovery_cancellation_preserves_live_page(tmp_path: Path) -> None:
    app, ctx, service, _initial = _mount_athena_for_recovery(tmp_path)
    try:
        async with app.run_test(size=(120, 40)) as pilot:
            await open_service(ctx, pilot, "athena")
            live_vm = ctx.root_vm.content_host.current
            live_page = app.query_one("#content-athena-page", AthenaPage)
            candidate_client = PageClient(connection_name="demo-dev", region="us-east-1")
            candidate_client.block_workgroup_detail_for = "primary"
            service._client_factory = lambda _connection: candidate_client  # type: ignore[attr-defined]

            recovery = asyncio.create_task(app._recover_active_source())
            await asyncio.wait_for(
                candidate_client.workgroup_detail_started.wait(), timeout=EVENT_TIMEOUT_SECONDS
            )
            recovery.cancel()
            with pytest.raises(asyncio.CancelledError):
                await recovery

            assert ctx.root_vm.content_host.current is live_vm
            assert app.query_one("#content-athena-page", AthenaPage) is live_page
    finally:
        with contextlib.suppress(Exception):
            await ctx.root_vm.content_host.shutdown()
        with contextlib.suppress(Exception):
            ctx.root_vm.dispose()
        ctx.log_sink.close()


@pytest.mark.asyncio
async def test_athena_recovery_atomically_replaces_hosted_vm_after_success(tmp_path: Path) -> None:
    app, ctx, service, _initial = _mount_athena_for_recovery(tmp_path)
    try:
        async with app.run_test(size=(120, 40)) as pilot:
            await open_service(ctx, pilot, "athena")
            live_vm = ctx.root_vm.content_host.current
            live_page = app.query_one("#content-athena-page", AthenaPage)
            original = ctx.root_vm.active_connection
            assert isinstance(live_vm, AthenaPageVM)
            assert original is not None
            refreshed = replace(original, session_token="rotated-session-token")
            ctx.connection_resolver.resolve = lambda _name: refreshed  # type: ignore[method-assign]
            candidate_client = PageClient(connection_name="demo-dev", region="us-east-1")
            service._client_factory = lambda _connection: candidate_client  # type: ignore[attr-defined]

            await app.action_authenticate()

            recovered_vm = ctx.root_vm.content_host.current
            assert isinstance(recovered_vm, AthenaPageVM)
            assert recovered_vm is not live_vm
            assert recovered_vm.connection is refreshed
            assert ctx.root_vm.active_connection is refreshed
            assert ctx.root_vm.active_auth_state is TokenState.CONNECTED
            assert app.query_one("#content-athena-page", AthenaPage) is not live_page
            assert recovered_vm.workgroups
    finally:
        with contextlib.suppress(Exception):
            await ctx.root_vm.content_host.shutdown()
        with contextlib.suppress(Exception):
            ctx.root_vm.dispose()
        ctx.log_sink.close()


@pytest.mark.asyncio
async def test_athena_initial_auth_failure_recovers_without_full_snapshot(tmp_path: Path) -> None:
    app, ctx, service, initial = _mount_athena_for_recovery(tmp_path)
    initial.workgroup_error = AuthRequiredError("expired credentials")
    try:
        async with app.run_test(size=(120, 40)) as pilot:
            await open_service(ctx, pilot, "athena")
            live = ctx.root_vm.content_host.current
            assert isinstance(live, AthenaPageVM)
            assert live.workgroups_state is PaneState.AUTH_REQUIRED
            live.query.set_sql("SELECT * FROM retained_draft")
            service._client_factory = lambda _connection: PageClient(  # type: ignore[attr-defined]
                connection_name="demo-dev",
                region="us-east-1",
            )

            await app.action_authenticate()

            recovered = ctx.root_vm.content_host.current
            assert isinstance(recovered, AthenaPageVM)
            assert recovered is not live
            assert recovered.workgroups_state is PaneState.IDLE
            assert recovered.query.sql == "SELECT * FROM retained_draft"
    finally:
        with contextlib.suppress(Exception):
            await ctx.root_vm.content_host.shutdown()
        with contextlib.suppress(Exception):
            ctx.root_vm.dispose()
        ctx.log_sink.close()


@pytest.mark.asyncio
async def test_athena_results_recovery_preserves_execution_and_unsaved_query(
    tmp_path: Path,
) -> None:
    app, ctx, service, _initial = _mount_athena_for_recovery(tmp_path)
    try:
        async with app.run_test(size=(120, 40)) as pilot:
            await open_service(ctx, pilot, "athena")
            live_vm = ctx.root_vm.content_host.current
            assert isinstance(live_vm, AthenaPageVM)
            live_vm.query.set_sql("SELECT * FROM unsaved_work")
            await live_vm.results.load("q-results", from_history=True)
            await live_vm.select_view("results")
            candidate_client = PageClient(connection_name="demo-dev", region="us-east-1")
            service._client_factory = lambda _connection: candidate_client  # type: ignore[attr-defined]

            await app.action_authenticate()

            recovered = ctx.root_vm.content_host.current
            assert isinstance(recovered, AthenaPageVM)
            assert recovered is not live_vm
            assert recovered.active_view == "results"
            assert recovered.results.execution_id == "q-results"
            assert recovered.results.rows == (("1",),)
            assert recovered.query.sql == "SELECT * FROM unsaved_work"
            assert candidate_client.start_calls == []
            assert candidate_client.stop_calls == []
    finally:
        with contextlib.suppress(Exception):
            await ctx.root_vm.content_host.shutdown()
        with contextlib.suppress(Exception):
            ctx.root_vm.dispose()
        ctx.log_sink.close()


@pytest.mark.asyncio
async def test_athena_recovery_mount_failure_preserves_live_vm_widget_and_auth(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, ctx, service, _initial = _mount_athena_for_recovery(tmp_path)
    try:
        async with app.run_test(size=(120, 40)) as pilot:
            await open_service(ctx, pilot, "athena")
            live_vm = ctx.root_vm.content_host.current
            live_page = app.query_one("#content-athena-page", AthenaPage)
            original = ctx.root_vm.active_connection
            assert original is not None
            ctx.root_vm.refresh_connection_state(original, TokenState.EXPIRED)
            candidate_client = PageClient(connection_name="demo-dev", region="us-east-1")
            service._client_factory = lambda _connection: candidate_client  # type: ignore[attr-defined]
            host = app.query_one("#content-host", Container)

            async def fail_mount(*_widgets: object, **_kwargs: object) -> None:
                raise RuntimeError("forced candidate mount failure")

            monkeypatch.setattr(host, "mount", fail_mount)

            await app.action_authenticate()

            assert ctx.root_vm.content_host.current is live_vm
            assert ctx.root_vm.active_connection is original
            assert ctx.root_vm.active_auth_state is TokenState.EXPIRED
            assert app.query_one("#content-athena-page", AthenaPage) is live_page
            assert live_page.display
    finally:
        with contextlib.suppress(Exception):
            await ctx.root_vm.content_host.shutdown()
        with contextlib.suppress(Exception):
            ctx.root_vm.dispose()
        ctx.log_sink.close()


@pytest.mark.parametrize("failure", ["compose", "mount", "descendant"])
@pytest.mark.asyncio
async def test_athena_recovery_lifecycle_failure_preserves_live_page(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    class FailingView(Static):
        def compose(self) -> ComposeResult:
            if failure == "compose":
                raise RuntimeError("candidate compose failure")
            if failure == "descendant":
                yield FailingChild()

        def on_mount(self) -> None:
            if failure == "mount":
                raise RuntimeError("candidate mount failure")

    class FailingChild(Static):
        def on_mount(self) -> None:
            raise RuntimeError("candidate descendant failure")

    app, ctx, service, _initial = _mount_athena_for_recovery(tmp_path)
    candidates: list[AthenaPageVM] = []

    def failing_view(_service_id: str, vm: AthenaPageVM, **_kwargs: object) -> Static:
        candidates.append(vm)
        return FailingView()

    try:
        async with app.run_test(size=(120, 40)) as pilot:
            await open_service(ctx, pilot, "athena")
            live_vm = ctx.root_vm.content_host.current
            live_page = app.query_one("#content-athena-page", AthenaPage)
            original = ctx.root_vm.active_connection
            assert original is not None
            ctx.root_vm.refresh_connection_state(original, TokenState.EXPIRED)
            service._client_factory = lambda _connection: PageClient(  # type: ignore[attr-defined]
                connection_name="demo-dev", region="us-east-1"
            )
            monkeypatch.setattr(app_module, "build_service_view", failing_view)

            await app.action_authenticate()
            await pilot.pause()

            assert app.crash_report is None
            assert ctx.root_vm.content_host.current is live_vm
            assert ctx.root_vm.active_connection is original
            assert ctx.root_vm.active_auth_state is TokenState.EXPIRED
            assert app.query_one("#content-athena-page", AthenaPage) is live_page
            assert live_page.display
            assert candidates
            assert candidates[0]._disposed  # type: ignore[attr-defined]
            assert not app.query(FailingView)
    finally:
        with contextlib.suppress(Exception):
            await ctx.root_vm.content_host.shutdown()
        with contextlib.suppress(Exception):
            ctx.root_vm.dispose()
        ctx.log_sink.close()


@pytest.mark.asyncio
async def test_glue_jobs_recovery_preserves_job_run_and_filter(tmp_path: Path) -> None:
    ctx = build_app_context(
        config_dir=tmp_path / "config",
        cache_dir=tmp_path / "cache",
        demo=True,
    )
    ctx.aws_session.probe_token = _connected_probe  # type: ignore[method-assign]
    app = AwsTuiApp(ctx)
    try:
        async with app.run_test(size=(120, 40)) as pilot:
            await open_service(ctx, pilot, "glue")
            live = ctx.root_vm.content_host.current
            assert isinstance(live, GluePageVM)
            await live.select_view("jobs")
            await live.set_job_run_states(frozenset({"RUNNING", "SUCCEEDED"}))
            await live.select_job("dev_daily_etl")
            live.select_job_run("jr-dev-succeeded")

            await app.action_authenticate()

            recovered = ctx.root_vm.content_host.current
            assert isinstance(recovered, GluePageVM)
            assert recovered is not live
            assert recovered.active_view == "jobs"
            assert recovered.jobs.run_state_filter == frozenset({"RUNNING", "SUCCEEDED"})
            assert recovered.jobs.selected_job_name == "dev_daily_etl"
            assert recovered.jobs.selected_run_id == "jr-dev-succeeded"
    finally:
        with contextlib.suppress(Exception):
            await ctx.root_vm.content_host.shutdown()
        with contextlib.suppress(Exception):
            ctx.root_vm.dispose()
        ctx.log_sink.close()


@pytest.mark.parametrize("missing_target", ["job", "run", "crawler"])
@pytest.mark.asyncio
async def test_glue_recovery_rejects_missing_exact_selection(
    tmp_path: Path,
    missing_target: str,
) -> None:
    ctx = build_app_context(
        config_dir=tmp_path / "config",
        cache_dir=tmp_path / "cache",
        demo=True,
    )
    ctx.aws_session.probe_token = _connected_probe  # type: ignore[method-assign]
    app = AwsTuiApp(ctx)
    try:
        async with app.run_test(size=(120, 40)) as pilot:
            await open_service(ctx, pilot, "glue")
            live = ctx.root_vm.content_host.current
            connection = ctx.root_vm.active_connection
            service = ctx.registry.get("glue")
            assert isinstance(live, GluePageVM)
            assert connection is not None
            assert isinstance(service, GlueService)
            assert service._client_factory is not None  # type: ignore[attr-defined]
            fake = service._client_factory(connection)  # type: ignore[attr-defined]
            assert isinstance(fake, InMemoryGlue)
            if missing_target in {"job", "run"}:
                await live.select_view("jobs")
                await live.select_job("dev_daily_etl")
                live.select_job_run("jr-dev-succeeded")
                if missing_target == "job":
                    fake.jobs.clear()
                    fake.runs.clear()
                else:
                    fake.runs["dev_daily_etl"] = [
                        row
                        for row in fake.runs["dev_daily_etl"]
                        if row.run_id != "jr-dev-succeeded"
                    ]
            else:
                await live.select_view("crawlers")
                await live.select_crawler("dev-running")
                fake.crawlers = [row for row in fake.crawlers if row.name != "dev-running"]
                fake.crawler_details.pop("dev-running")

            await app.action_authenticate()

            assert ctx.root_vm.content_host.current is live
    finally:
        with contextlib.suppress(Exception):
            await ctx.root_vm.content_host.shutdown()
        with contextlib.suppress(Exception):
            ctx.root_vm.dispose()
        ctx.log_sink.close()


@pytest.mark.parametrize("missing_target", ["view", "snapshot"])
@pytest.mark.asyncio
async def test_glue_recovery_rejects_missing_exact_iceberg_state(
    missing_target: str,
) -> None:
    live_fake = seeded_glue()
    live_ref = live_fake.tables["analytics"][0].ref
    live_fake.table_details[live_ref] = replace(
        live_fake.table_details[live_ref],
        table_format=TableFormat.ICEBERG,
    )
    live_inspector = RecordingInspector()
    live = make_page_vm(live_fake, iceberg_inspector=live_inspector)
    candidate_fake = seeded_glue()
    candidate_ref = candidate_fake.tables["analytics"][0].ref
    candidate_fake.table_details[candidate_ref] = replace(
        candidate_fake.table_details[candidate_ref],
        table_format=TableFormat.ICEBERG,
    )
    candidate_inspector = RecordingInspector()
    candidate = make_page_vm(candidate_fake, iceberg_inspector=candidate_inspector)
    try:
        await live.setup()
        await live.select_table("events")
        assert await live.catalog.iceberg.select_view("snapshots")
        assert live.catalog.iceberg.select_snapshot(43)
        snapshot = AwsTuiApp._capture_glue_page_snapshot(live)
        if missing_target == "view":
            candidate_inspector.errors["snapshots"] = PermissionDeniedError("denied")
        else:
            candidate_inspector.snapshots = tuple(
                row for row in candidate_inspector.snapshots if row.snapshot_id != 43
            )
        await candidate.setup()

        with pytest.raises(ValueError, match="Iceberg"):
            await AwsTuiApp._restore_glue_page_snapshot(candidate, snapshot)
    finally:
        live.dispose()
        candidate.dispose()


@pytest.mark.parametrize("target", ["job", "run", "crawler", "database"])
@pytest.mark.asyncio
async def test_glue_recovery_restores_a_selection_beyond_the_first_page(target: str) -> None:
    """The candidate loads only page 1, so a selection on page 2 failed as "unavailable"."""
    fake = seeded_glue()
    fake.add_database("warehouse")
    for name in ("database", "job", "run", "crawler"):
        setattr(fake, f"{name}_page_size", 1)
    live = make_page_vm(fake)
    candidate = make_page_vm(fake)
    try:
        await live.setup()
        if target == "database":
            await live.catalog.load_more_databases()
            await live.select_database("warehouse")
            assert live.catalog.selected_table_name is None
        elif target == "crawler":
            await live.select_view("crawlers")
            await live.crawlers.load_more_crawlers()
            await live.select_crawler("running-crawler")
        else:
            await live.select_view("jobs")
            if target == "job":
                await live.jobs.load_more_jobs()
                await live.select_job("hourly")
                live.select_job_run("jr-3")
            else:
                await live.select_job("nightly")
                await live.jobs.load_more_runs()
                live.select_job_run("jr-2")
        snapshot = AwsTuiApp._capture_glue_page_snapshot(live)
        expected = {
            "database": ("warehouse", None, None, None),
            "crawler": ("analytics", None, None, "running-crawler"),
            "job": ("analytics", "hourly", "jr-3", None),
            "run": ("analytics", "nightly", "jr-2", None),
        }[target]
        assert (
            snapshot.database_name,
            snapshot.job_name,
            snapshot.job_run_id,
            snapshot.crawler_name,
        ) == expected
        await candidate.setup()

        await AwsTuiApp._restore_glue_page_snapshot(candidate, snapshot)

        assert candidate.active_view == live.active_view
        assert candidate.catalog.selected_database_name == snapshot.database_name
        assert candidate.jobs.selected_job_name == snapshot.job_name
        assert candidate.jobs.selected_run_id == snapshot.job_run_id
        assert candidate.crawlers.selected_crawler_name == snapshot.crawler_name
    finally:
        live.dispose()
        candidate.dispose()


@pytest.mark.asyncio
async def test_emr_detail_recovery_preserves_non_first_selected_run(tmp_path: Path) -> None:
    config_dir = _prep(tmp_path, _AWS_TOML)
    ctx, fake = _make_ctx_with_emr_fake(config_dir, tmp_path / "cache")
    ctx.aws_session.probe_token = _connected_probe  # type: ignore[method-assign]
    fake.add_job_run(application_id="00emr", job_run_id="r-001", name="older")
    fake.add_job_run_detail(application_id="00emr", job_run_id="r-001")
    fake.add_job_run(application_id="00emr", job_run_id="r-002", name="newer")
    fake.add_job_run_detail(application_id="00emr", job_run_id="r-002")
    app = AwsTuiApp(ctx)
    try:
        async with app.run_test(size=(120, 40)) as pilot:
            await open_service(ctx, pilot, "emr-serverless")
            live = ctx.root_vm.content_host.current
            await live.select_job_run("r-001")
            detail = app.query_one(JobRunDetailPane)
            detail.focus()
            await wait_until(
                lambda: detail.has_focus or detail.has_focus_within,
                what="EMR detail pane to receive focus",
            )

            await app.action_authenticate()

            recovered = ctx.root_vm.content_host.current
            assert recovered is not live
            assert recovered.job_runs.selected_id == "r-001"
            assert recovered.job_run_detail.detail is not None
            assert recovered.job_run_detail.detail.job_run_id == "r-001"
    finally:
        with contextlib.suppress(Exception):
            await ctx.root_vm.content_host.shutdown()
        with contextlib.suppress(Exception):
            ctx.root_vm.dispose()
        ctx.log_sink.close()


@pytest.mark.asyncio
async def test_emr_logs_recovery_preserves_run_file_and_filter(tmp_path: Path) -> None:
    config_dir = _prep(tmp_path, _AWS_TOML)
    ctx, fake = _make_ctx_with_emr_fake(config_dir, tmp_path / "cache")
    ctx.aws_session.probe_token = _connected_probe  # type: ignore[method-assign]
    fake.add_job_run(application_id="00emr", job_run_id="r-001", name="older")
    fake.add_job_run_detail(
        application_id="00emr",
        job_run_id="r-001",
        s3_monitoring_log_uri="s3://bucket/logs",
    )
    fake.add_job_run(application_id="00emr", job_run_id="r-002", name="newer")
    fake.add_job_run_detail(application_id="00emr", job_run_id="r-002")
    stdout = fake.add_log_file(
        application_id="00emr",
        job_run_id="r-001",
        kind=LogFileKind.DRIVER_STDOUT,
        lines=("INFO retained",),
    )
    fake.add_log_file(
        application_id="00emr",
        job_run_id="r-001",
        kind=LogFileKind.DRIVER_STDERR,
        lines=("ERROR default",),
    )
    app = AwsTuiApp(ctx)
    try:
        async with app.run_test(size=(120, 40)) as pilot:
            await open_service(ctx, pilot, "emr-serverless")
            live = ctx.root_vm.content_host.current
            await live.select_job_run("r-001")
            filter_ = LogFilter(patterns=(), mode=FilterMode.PASSTHROUGH)
            live.job_run_logs.set_filter(filter_)
            await live.job_run_logs.load(use_cache=False)
            live.job_run_logs.select_log_file_key(stdout.key)
            await live.job_run_logs.load(use_cache=False)
            logs = app.query_one(JobRunLogsPane)
            logs.focus()
            await wait_until(
                lambda: logs.has_focus or logs.has_focus_within,
                what="EMR logs pane to receive focus",
            )

            await app.action_authenticate()

            recovered = ctx.root_vm.content_host.current
            assert recovered is not live
            assert recovered.job_runs.selected_id == "r-001"
            assert recovered.job_run_logs.job_run_id == "r-001"
            assert recovered.job_run_logs.current_file is not None
            assert recovered.job_run_logs.current_file.key == stdout.key
            assert recovered.job_run_logs.filter == filter_
            assert recovered.job_run_logs.lines == ("INFO retained",)
    finally:
        with contextlib.suppress(Exception):
            await ctx.root_vm.content_host.shutdown()
        with contextlib.suppress(Exception):
            ctx.root_vm.dispose()
        ctx.log_sink.close()


@pytest.mark.parametrize("target", ["application-picker", "source-header"])
@pytest.mark.asyncio
async def test_emr_recovery_from_the_context_row_re_reads_the_application_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target: str
) -> None:
    """A retry with focus on the application picker or the source header checked the runs read.

    Focus outside the three panes fell back to the runs pane, so recovery verified
    ListJobRuns and never re-read the application list the focused control shows.
    """
    focuses: list[str] = []
    restore = EmrServerlessPageVM.restore_and_refresh_for_credential_recovery

    async def recording_restore(
        self: EmrServerlessPageVM, snapshot: object, focus: str
    ) -> PaneState:
        focuses.append(focus)
        return await restore(self, snapshot, focus)  # type: ignore[arg-type]

    monkeypatch.setattr(
        EmrServerlessPageVM, "restore_and_refresh_for_credential_recovery", recording_restore
    )
    config_dir = _prep(tmp_path, _MULTI_PROFILE_AWS_TOML)
    ctx, _fake = _make_ctx_with_emr_fake(config_dir, tmp_path / "cache")
    ctx.aws_session.probe_token = _connected_probe  # type: ignore[method-assign]
    app = AwsTuiApp(ctx)
    try:
        async with app.run_test(size=(120, 40)) as pilot:
            await open_service(ctx, pilot, "emr-serverless")
            live = ctx.root_vm.content_host.current
            widget = (
                app.query_one(ApplicationPicker)
                if target == "application-picker"
                else app.query_one(ServiceSourceHeader)
            )
            widget.focus()
            await wait_until(lambda: app.focused is widget, what=f"{target} to take focus")

            await app.action_authenticate()

            assert focuses == ["applications"]
            recovered = ctx.root_vm.content_host.current
            assert recovered is not live
            assert recovered.applications.selected_id == "00emr"
    finally:
        with contextlib.suppress(Exception):
            await ctx.root_vm.content_host.shutdown()
        with contextlib.suppress(Exception):
            ctx.root_vm.dispose()
        ctx.log_sink.close()


@pytest.mark.asyncio
async def test_emr_recovery_from_the_navigation_rail_re_reads_the_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A retry with focus on the navigation rail checked the application list.

    Only the application picker and the source header show that list. Other
    focus outside the three panes keeps the runs read.
    """
    focuses: list[str] = []
    restore = EmrServerlessPageVM.restore_and_refresh_for_credential_recovery

    async def recording_restore(
        self: EmrServerlessPageVM, snapshot: object, focus: str
    ) -> PaneState:
        focuses.append(focus)
        return await restore(self, snapshot, focus)  # type: ignore[arg-type]

    monkeypatch.setattr(
        EmrServerlessPageVM, "restore_and_refresh_for_credential_recovery", recording_restore
    )
    config_dir = _prep(tmp_path, _MULTI_PROFILE_AWS_TOML)
    ctx, _fake = _make_ctx_with_emr_fake(config_dir, tmp_path / "cache")
    ctx.aws_session.probe_token = _connected_probe  # type: ignore[method-assign]
    app = AwsTuiApp(ctx)
    try:
        async with app.run_test(size=(120, 40)) as pilot:
            await open_service(ctx, pilot, "emr-serverless")
            nav = app.query_one(NavMenu)
            nav.focus()
            await wait_until(lambda: nav.has_focus_within, what="the navigation rail to take focus")

            await app.action_authenticate()

            assert focuses == ["runs"]
    finally:
        with contextlib.suppress(Exception):
            await ctx.root_vm.content_host.shutdown()
        with contextlib.suppress(Exception):
            ctx.root_vm.dispose()
        ctx.log_sink.close()


@pytest.mark.asyncio
async def test_emr_logs_recovery_rejects_missing_exact_file(tmp_path: Path) -> None:
    config_dir = _prep(tmp_path, _AWS_TOML)
    ctx, fake = _make_ctx_with_emr_fake(config_dir, tmp_path / "cache")
    ctx.aws_session.probe_token = _connected_probe  # type: ignore[method-assign]
    fake.add_job_run(application_id="00emr", job_run_id="r-001", name="run")
    fake.add_job_run_detail(
        application_id="00emr",
        job_run_id="r-001",
        s3_monitoring_log_uri="s3://bucket/logs",
    )
    stdout = fake.add_log_file(
        application_id="00emr",
        job_run_id="r-001",
        kind=LogFileKind.DRIVER_STDOUT,
        lines=("INFO retained",),
    )
    fake.add_log_file(
        application_id="00emr",
        job_run_id="r-001",
        kind=LogFileKind.DRIVER_STDERR,
        lines=("ERROR fallback",),
    )
    app = AwsTuiApp(ctx)
    try:
        async with app.run_test(size=(120, 40)) as pilot:
            await open_service(ctx, pilot, "emr-serverless")
            live = ctx.root_vm.content_host.current
            await live.select_job_run("r-001")
            await live.job_run_logs.load(use_cache=False)
            live.job_run_logs.select_log_file_key(stdout.key)
            await live.job_run_logs.load(use_cache=False)
            app.query_one(JobRunLogsPane).focus()
            fake._log_files.pop(stdout.key)  # type: ignore[attr-defined]

            await app.action_authenticate()

            assert ctx.root_vm.content_host.current is live
            assert live.job_run_logs.current_file is not None
            assert live.job_run_logs.current_file.key == stdout.key
    finally:
        with contextlib.suppress(Exception):
            await ctx.root_vm.content_host.shutdown()
        with contextlib.suppress(Exception):
            ctx.root_vm.dispose()
        ctx.log_sink.close()


@pytest.mark.parametrize("late_failure", [False, True])
@pytest.mark.asyncio
async def test_recovery_cancellation_prunes_an_attached_mounting_candidate(
    tmp_path, monkeypatch, late_failure
):
    entered, release = asyncio.Event(), asyncio.Event()

    class SlowView(Static):
        async def on_mount(self) -> None:
            entered.set()
            await release.wait()
            if late_failure:
                raise RuntimeError("late candidate lifecycle failure")

    app, ctx, service, _ = _mount_athena_for_recovery(tmp_path)
    try:
        async with app.run_test(size=(120, 40)) as pilot:
            await open_service(ctx, pilot, "athena")
            live = ctx.root_vm.content_host.current
            page = app.query_one("#content-athena-page", AthenaPage)
            service._client_factory = lambda _connection: PageClient(
                connection_name="demo-dev", region="us-east-1"
            )
            monkeypatch.setattr(app_module, "build_service_view", lambda *_a, **_kw: SlowView())
            recovery = asyncio.create_task(app._recover_active_source())
            await asyncio.wait_for(entered.wait(), timeout=EVENT_TIMEOUT_SECONDS)
            recovery.cancel()
            asyncio.get_running_loop().call_later(0.01, release.set)
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(recovery, timeout=2)
            await pilot.pause()
            assert ctx.root_vm.content_host.current is live
            assert app.query_one("#content-athena-page", AthenaPage) is page
            assert app.crash_report is None
            assert not app.query(SlowView)
            assert not app._recovery_mount_errors
    finally:
        release.set()
        with contextlib.suppress(Exception):
            await ctx.root_vm.content_host.shutdown()
        with contextlib.suppress(Exception):
            ctx.root_vm.dispose()
        ctx.log_sink.close()


@pytest.mark.parametrize("transition", ["source_aba", "navigation_intent"])
@pytest.mark.asyncio
async def test_recovery_discards_candidate_superseded_during_mount(
    tmp_path, monkeypatch, transition
):
    entered, release = asyncio.Event(), asyncio.Event()
    candidates = []

    class SlowView(Static):
        async def on_mount(self) -> None:
            entered.set()
            await release.wait()

    def view(_service, vm, **_kwargs):
        candidates.append(vm)
        return SlowView()

    app, ctx, service, _ = _mount_athena_for_recovery(tmp_path)
    try:
        async with app.run_test(size=(120, 40)) as pilot:
            await open_service(ctx, pilot, "athena")
            live = ctx.root_vm.content_host.current
            page = app.query_one("#content-athena-page", AthenaPage)
            original = ctx.root_vm.active_connection
            assert original is not None
            ctx.root_vm.refresh_connection_state(original, TokenState.EXPIRED)
            service._client_factory = lambda _connection: PageClient(
                connection_name="demo-dev", region="us-east-1"
            )
            monkeypatch.setattr(app_module, "build_service_view", view)
            recovering = asyncio.create_task(app._recover_active_source())
            await asyncio.wait_for(entered.wait(), timeout=EVENT_TIMEOUT_SECONDS)
            if transition == "source_aba":
                ctx.root_vm.refresh_connection_state(
                    replace(original, name="other"), TokenState.CONNECTED
                )
                ctx.root_vm.refresh_connection_state(original, TokenState.EXPIRED)
            else:
                app._advance_service_navigation("service", cancel_table_tasks=True)
            release.set()
            await recovering
            await pilot.pause()
            assert ctx.root_vm.content_host.current is live
            assert ctx.root_vm.active_connection is original
            assert ctx.root_vm.active_auth_state is TokenState.EXPIRED
            assert app.query_one("#content-athena-page", AthenaPage) is page
            assert not app.query(SlowView)
            assert candidates
            assert candidates[0]._disposed
            assert app.crash_report is None
    finally:
        release.set()
        with contextlib.suppress(Exception):
            await ctx.root_vm.content_host.shutdown()
        with contextlib.suppress(Exception):
            ctx.root_vm.dispose()
        ctx.log_sink.close()


@pytest.mark.asyncio
async def test_athena_recovery_discards_candidate_after_live_sql_edit(tmp_path):
    app, ctx, service, _ = _mount_athena_for_recovery(tmp_path)
    candidates = []
    original_build = ctx.root_vm.build_recovery_service_vm

    def record_candidate(*args):
        recovery = original_build(*args)
        candidates.append(recovery.vm)
        return recovery

    ctx.root_vm.build_recovery_service_vm = record_candidate
    try:
        async with app.run_test(size=(120, 40)) as pilot:
            await open_service(ctx, pilot, "athena")
            live = ctx.root_vm.content_host.current
            live.query.set_sql("SELECT old_text")
            candidate_client = PageClient(connection_name="demo-dev", region="us-east-1")
            candidate_client.block_workgroup_detail_for = "primary"
            service._client_factory = lambda _: candidate_client
            recovery = asyncio.create_task(app._recover_active_source())
            await asyncio.wait_for(
                candidate_client.workgroup_detail_started.wait(), timeout=EVENT_TIMEOUT_SECONDS
            )
            live.query.set_sql("SELECT new_text")
            candidate_client.release_workgroup_detail.set()
            await recovery
            assert ctx.root_vm.content_host.current is live
            assert live.query.sql == "SELECT new_text"
            assert candidates[0]._disposed
    finally:
        with contextlib.suppress(Exception):
            await ctx.root_vm.content_host.shutdown()
        ctx.root_vm.dispose()
        ctx.log_sink.close()


@pytest.mark.asyncio
async def test_athena_recovery_never_interrupts_an_owned_query(tmp_path):
    app, ctx, service, initial = _mount_athena_for_recovery(tmp_path)
    entered = asyncio.Event()
    release = asyncio.Event()
    original_get = initial.get_query_execution

    async def blocked_get(execution_id):
        entered.set()
        await release.wait()
        return await original_get(execution_id)

    initial.get_query_execution = blocked_get
    execution = None
    try:
        async with app.run_test(size=(120, 40)) as pilot:
            await open_service(ctx, pilot, "athena")
            live = ctx.root_vm.content_host.current
            live.query.set_sql("SELECT 1")
            execution = asyncio.create_task(live.query.execute())
            await asyncio.wait_for(entered.wait(), timeout=EVENT_TIMEOUT_SECONDS)
            assert live.query.owns_active_query
            candidate_client = PageClient(connection_name="demo-dev", region="us-east-1")
            service._client_factory = lambda _: candidate_client
            await app.action_authenticate()
            assert ctx.root_vm.content_host.current is live
            assert live.query.owns_active_query
            assert initial.stop_calls == []
            assert candidate_client.workgroup_detail_started.is_set() is False
            release.set()
            await execution
    finally:
        release.set()
        if execution is not None:
            with contextlib.suppress(Exception, asyncio.CancelledError):
                await execution
        with contextlib.suppress(Exception):
            await ctx.root_vm.content_host.shutdown()
        ctx.root_vm.dispose()
        ctx.log_sink.close()
