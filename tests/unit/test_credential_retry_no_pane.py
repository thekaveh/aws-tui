from __future__ import annotations

from types import SimpleNamespace

import pytest

from aws_tui import app as app_module
from aws_tui.infra.aws_session import TokenState


def _app_for_retry(monkeypatch, connection, toasts, refresh):
    monkeypatch.setattr(app_module, "connection_binding_identity", lambda _c: "same")
    monkeypatch.setattr(
        app_module.notifications, "advise", lambda _stack, **kw: toasts.append(kw["message"])
    )
    app = object.__new__(app_module.AwsTuiApp)
    app._source_revision = 0  # type: ignore[attr-defined]
    app._refresh_source_for_credential_recovery = refresh  # type: ignore[attr-defined]
    app._app_ctx = SimpleNamespace(  # type: ignore[attr-defined]
        root_vm=SimpleNamespace(
            active_connection=connection,
            content_host=SimpleNamespace(current_id="athena", current=object()),
            chrome=SimpleNamespace(toast_stack=object()),
        ),
        connection_resolver=SimpleNamespace(resolve=lambda _name: connection),
        aws_session=SimpleNamespace(
            probe_token=lambda _c: SimpleNamespace(state=TokenState.CONNECTED)
        ),
        log_sink=SimpleNamespace(warning=lambda *_a, **_k: None, error=lambda *_a, **_k: None),
    )
    app.service_navigation = SimpleNamespace(owner=None)  # type: ignore[attr-defined]
    return app


@pytest.mark.asyncio
async def test_a_retry_with_no_bound_pane_says_so_instead_of_staying_silent(monkeypatch) -> None:
    """No pane took the retry, and the handler returned with no message."""
    connection = SimpleNamespace(name="dev", kind="sso", region="eu-west-1")
    toasts: list[str] = []

    async def no_pane(**_kwargs):
        return app_module._NO_PANE_FOR_SOURCE

    app = _app_for_retry(monkeypatch, connection, toasts, no_pane)

    await app._recover_active_source()

    assert toasts == ["No open pane uses this source; reopen it to retry."]


@pytest.mark.asyncio
async def test_a_busy_retry_is_not_also_reported_as_no_pane(monkeypatch) -> None:
    """A busy retry already told the user to wait; the no-pane notice doubled it."""
    connection = SimpleNamespace(name="dev", kind="sso", region="eu-west-1")
    toasts: list[str] = []

    async def busy(**_kwargs):
        return None

    app = _app_for_retry(monkeypatch, connection, toasts, busy)

    await app._recover_active_source()

    assert toasts == []


@pytest.mark.asyncio
@pytest.mark.parametrize("service_id", ["s3", "athena", "glue", "emr-serverless"])
async def test_a_source_hosted_in_no_pane_reports_no_pane_to_the_handler(service_id) -> None:
    """The producers returned None for "no pane" as well as for "busy", so the notice was lost."""
    connection = SimpleNamespace(name="dev", kind="sso", region="eu-west-1")
    app = object.__new__(app_module.AwsTuiApp)

    result = await app._refresh_source_for_credential_recovery(
        connection=connection,
        resolved=connection,
        revision=0,
        service_id=service_id,
        hosted=object(),
    )

    assert result is app_module._NO_PANE_FOR_SOURCE


@pytest.mark.asyncio
async def test_an_unknown_source_service_reports_no_pane_to_the_handler() -> None:
    connection = SimpleNamespace(name="dev", kind="sso", region="eu-west-1")
    app = object.__new__(app_module.AwsTuiApp)

    result = await app._refresh_source_for_credential_recovery(
        connection=connection,
        resolved=connection,
        revision=0,
        service_id="not-a-source",
        hosted=object(),
    )

    assert result is app_module._NO_PANE_FOR_SOURCE


@pytest.mark.asyncio
async def test_an_s3_retry_with_no_pane_on_the_source_reports_no_pane() -> None:
    """The S3 producer returned None for "no pane", which the handler then dropped, so the notice
    for a source hosted by no pane was lost on this path.
    """
    connection = SimpleNamespace(kind="sso", name="dev")
    hosted = SimpleNamespace(
        left=SimpleNamespace(current_connection_key=("sso", "other")),
        right=SimpleNamespace(current_connection_key=None),
    )
    app = object.__new__(app_module.AwsTuiApp)
    app.service_navigation = SimpleNamespace(local_fallback=False)  # type: ignore[attr-defined]

    result = await app._recover_s3_credentials(
        connection=connection, resolved=connection, revision=0, hosted=hosted
    )

    assert result is app_module._NO_PANE_FOR_SOURCE


@pytest.mark.asyncio
async def test_an_s3_retry_the_pane_changed_under_says_so(monkeypatch) -> None:
    """A staged retry that could not be applied because the pane changed was dropped silently,
    so the user had no sign that the retry had not taken effect.
    """
    from aws_tui.infra.connection_resolver import Connection

    connection = Connection(name="dev", kind="aws", region="us-east-1", source="aws-config")
    toasts: list[str] = []
    monkeypatch.setattr(
        app_module.notifications, "advise", lambda _stack, **kw: toasts.append(kw["message"])
    )

    class _Pane:
        current_connection_key = ("aws", "dev")
        path = None

        async def stage_provider_recovery(self, *_args, **_kwargs):
            return object()

        def can_commit_provider_recovery(self, _candidate) -> bool:
            return False

    pane = _Pane()
    hosted = SimpleNamespace(left=pane, right=SimpleNamespace(current_connection_key=None))
    app = object.__new__(app_module.AwsTuiApp)
    app.service_navigation = SimpleNamespace(local_fallback=False)  # type: ignore[attr-defined]
    app._source_revision = 0  # type: ignore[attr-defined]
    app._make_s3_provider_for_connection = lambda _resolved: object()  # type: ignore[attr-defined]
    app._app_ctx = SimpleNamespace(  # type: ignore[attr-defined]
        root_vm=SimpleNamespace(
            active_connection=connection,
            content_host=SimpleNamespace(current_id="s3", current=hosted),
            chrome=SimpleNamespace(toast_stack=object()),
        ),
    )

    result = await app._recover_s3_credentials(
        connection=connection, resolved=connection, revision=0, hosted=hosted
    )

    assert result is None
    assert toasts == ["The view changed during the retry; retry the credentials again."]


def test_announce_retry_not_applied_speaks_for_the_same_source_only(monkeypatch) -> None:
    """A view change on the same source must be announced; a source that moved on stays silent."""
    toasts: list[str] = []
    monkeypatch.setattr(
        app_module.notifications, "advise", lambda _stack, **kw: toasts.append(kw["message"])
    )
    app = object.__new__(app_module.AwsTuiApp)
    app._source_revision = 1  # type: ignore[attr-defined]
    app._app_ctx = SimpleNamespace(  # type: ignore[attr-defined]
        root_vm=SimpleNamespace(chrome=SimpleNamespace(toast_stack=object())),
    )

    app._announce_retry_not_applied(1)
    app._announce_retry_not_applied(0)

    assert toasts == ["The view changed during the retry; retry the credentials again."]


@pytest.mark.asyncio
async def test_a_cancel_the_caller_already_swallowed_does_not_cancel_the_discard() -> None:
    """The discard compared the cumulative cancel count, so a cancel the caller had swallowed made
    an internal shutdown cancel re-raise into the caller.
    """
    import asyncio
    import contextlib

    class _Candidate:
        async def shutdown(self) -> None:
            raise asyncio.CancelledError

        def dispose(self) -> None:
            return None

    app = object.__new__(app_module.AwsTuiApp)
    current = asyncio.current_task()
    assert current is not None
    current.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        # Swallowed here: the task's cancelling() count stays raised.
        await asyncio.sleep(0)

    await app._discard_staged_service_recovery(_Candidate())


@pytest.mark.asyncio
async def test_a_staged_service_retry_whose_live_state_moved_on_is_announced(monkeypatch) -> None:
    """The commit-time check inside the service lock dropped a stale staged retry silently. The
    source is the same, so the user must be told the retry did not apply.
    """
    import asyncio

    connection = SimpleNamespace(name="dev", kind="sso", region="eu-west-1")
    toasts: list[str] = []
    app = _app_for_retry(monkeypatch, connection, toasts, None)
    app.service_navigation = SimpleNamespace(  # type: ignore[attr-defined]
        owner=None, closed=False, service_lock=asyncio.Lock()
    )
    staged = app_module._StagedServiceRecovery(
        state=app_module.PaneState.IDLE,
        vm=object(),
        commit_selection=lambda: None,
        diagnostics=(),
        live_state_is_current=lambda: False,  # the pane's live state moved on during the read
    )

    async def staged_read(**_kwargs):
        return staged

    app._refresh_source_for_credential_recovery = staged_read  # type: ignore[attr-defined]

    await app._recover_active_source()

    assert toasts == ["The view changed during the retry; retry the credentials again."]
