from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from aws_tui import app as app_module
from aws_tui.app import AwsTuiApp
from aws_tui.infra.aws_session import TokenState
from aws_tui.infra.connection_resolver import Connection


def _selected_root(**extra: object) -> SimpleNamespace:
    """The root the boot chain reads when it restores the selected source after a fallback."""
    return SimpleNamespace(
        active_auth_state=TokenState.CONNECTED,
        refresh_connection_state=lambda *_args: None,
        **extra,
    )


def _connection(name: str) -> Connection:
    return Connection(
        name=name,
        kind="aws",
        region="us-east-1",
        source="config",
        profile=name,
    )


@pytest.mark.asyncio
async def test_initial_mount_bounds_the_entire_fallback_chain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    initial = _connection("initial")
    others = [_connection("second"), _connection("third")]
    attempts: list[tuple[str, float]] = []
    mounted: list[str] = []

    class _Log:
        def info(self, event: str, **fields: object) -> None:
            del event, fields

        def error(self, event: str, **fields: object) -> None:
            del event, fields

    app = object.__new__(AwsTuiApp)
    object.__setattr__(
        app,
        "_app_ctx",
        SimpleNamespace(
            connection_resolver=SimpleNamespace(list=lambda **_: others),
            log_sink=_Log(),
            root_vm=_selected_root(),
        ),
    )
    object.__setattr__(app, "_boot_in_flight", True)

    async def try_connection(
        self: AwsTuiApp,
        connection: Connection,
        *,
        timeout: float,
    ) -> str:
        del self
        attempts.append((connection.name, timeout))
        return "timeout"

    async def no_toast(
        self: AwsTuiApp,
        connection: Connection,
        *,
        index: int,
        total: int,
    ) -> bool:
        del self, connection, index, total
        return False

    async def mount_local(
        self: AwsTuiApp,
        *,
        initial_conn: Connection,
        reason: str,
    ) -> bool:
        del self, initial_conn
        mounted.append(reason)
        return True

    monkeypatch.setattr(app_module, "_BOOT_CHAIN_BUDGET_SECONDS", 0.01)
    monkeypatch.setattr(AwsTuiApp, "_try_connection", try_connection)
    monkeypatch.setattr(AwsTuiApp, "_raise_attempt_toast_after_grace", no_toast)
    monkeypatch.setattr(AwsTuiApp, "_mount_local_only_dual_pane", mount_local)
    monkeypatch.setattr(AwsTuiApp, "_mark_connection_unreachable", lambda *args: None)
    monkeypatch.setattr(AwsTuiApp, "_raise_failure_toast", lambda *args: None)
    monkeypatch.setattr(AwsTuiApp, "_raise_local_fallback_toast", lambda *args: None)

    await app._initial_mount_worker(initial_conn=initial)

    assert [name for name, _ in attempts] == ["initial"]
    # The app computes the per-attempt timeout as ``deadline - loop.time()``
    # where ``deadline = loop.time() + budget``. When the clock has not ticked
    # between those two reads -- routine on Windows, whose timer resolution is
    # ~15.6ms against this 10ms budget -- that is ``(t0 + 0.01) - t0``, which is
    # not exactly 0.01 in binary floating point. The error scales with the
    # magnitude of the monotonic clock, so it appears on machines with days of
    # uptime and not on freshly booted ones: at t0 ~= 1.4e6 the result is
    # 0.010000000009313226, over budget by 9.3e-12. Compare against the budget
    # with representation tolerance; a real regression is orders of magnitude
    # larger than this.
    assert attempts[0][1] <= 0.01 + 1e-9
    assert mounted == ["chain-exhausted"]
    assert app._boot_in_flight is False


@pytest.mark.asyncio
async def test_boot_chain_stops_when_the_time_budget_is_exhausted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exercises the budget break itself, not the timeout break below it.

    The test above returns ``"timeout"``, which hits
    ``if outcome == "timeout": break`` at the END of the loop body — so the
    chain stops for a reason that has nothing to do with the budget, and the
    ``remaining <= 0`` break at the TOP was never executed by any test. It could
    be deleted outright with the suite green. Here each attempt reports a
    non-terminal outcome and consumes the whole budget, so the SECOND iteration
    must be refused by the budget itself.
    """
    initial = _connection("initial")
    others = [_connection("second"), _connection("third")]
    attempts: list[str] = []
    mounted: list[str] = []
    logged: list[tuple[str, dict[str, object]]] = []

    class _Log:
        def info(self, event: str, **fields: object) -> None:
            logged.append((event, fields))

        def error(self, event: str, **fields: object) -> None:
            del event, fields

    app = object.__new__(AwsTuiApp)
    object.__setattr__(
        app,
        "_app_ctx",
        SimpleNamespace(
            connection_resolver=SimpleNamespace(list=lambda **_: others),
            log_sink=_Log(),
            root_vm=_selected_root(),
        ),
    )
    object.__setattr__(app, "_boot_in_flight", True)

    async def try_connection(
        self: AwsTuiApp,
        connection: Connection,
        *,
        timeout: float,
    ) -> str:
        del self, timeout
        attempts.append(connection.name)
        # Burn the whole budget, then report a NON-timeout failure so the
        # loop is allowed to continue to the next candidate.
        await asyncio.sleep(0.05)
        return "unreachable"

    async def no_toast(
        self: AwsTuiApp,
        connection: Connection,
        *,
        index: int,
        total: int,
    ) -> bool:
        del self, connection, index, total
        return False

    async def mount_local(
        self: AwsTuiApp,
        *,
        initial_conn: Connection,
        reason: str,
    ) -> bool:
        del self, initial_conn
        mounted.append(reason)
        return True

    monkeypatch.setattr(app_module, "_BOOT_CHAIN_BUDGET_SECONDS", 0.01)
    monkeypatch.setattr(AwsTuiApp, "_try_connection", try_connection)
    monkeypatch.setattr(AwsTuiApp, "_raise_attempt_toast_after_grace", no_toast)
    monkeypatch.setattr(AwsTuiApp, "_mount_local_only_dual_pane", mount_local)
    monkeypatch.setattr(AwsTuiApp, "_mark_connection_unreachable", lambda *args: None)
    monkeypatch.setattr(AwsTuiApp, "_raise_failure_toast", lambda *args: None)
    monkeypatch.setattr(AwsTuiApp, "_raise_local_fallback_toast", lambda *args: None)

    await app._initial_mount_worker(initial_conn=initial)

    # One attempt ran; the budget refused the rest even though the outcome
    # was not "timeout".
    assert attempts == ["initial"]
    exhausted = [fields for event, fields in logged if event == "app.boot_chain.budget_exhausted"]
    assert exhausted == [{"attempted": 1, "total": 3}]
    assert mounted == ["chain-exhausted"]
    assert app._boot_in_flight is False


_HINT = "open the command palette and choose Retry active source credentials"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("names", "outcomes", "expected"),
    [
        pytest.param(
            ["initial", "second", "third"],
            {"initial": "unreachable", "second": "timeout"},
            [
                ("initial endpoint unreachable", "trying next"),
                ("second timed out", None),
                ("stopped with 1 source not tried, both panes set to local", _HINT),
            ],
            id="a-timeout-stops-the-chain",
        ),
        pytest.param(
            ["initial", "second"],
            {"initial": "unreachable", "second": "forbidden"},
            [
                ("initial endpoint unreachable", "trying next"),
                ("second access denied", None),
                ("all sources unavailable, both panes set to local", _HINT),
            ],
            id="the-last-candidate-fails",
        ),
        pytest.param(
            ["initial", "second", "third"],
            {"initial": "unreachable"},
            [
                ("initial endpoint unreachable", None),
                ("stopped with 2 sources not tried, both panes set to local", _HINT),
            ],
            id="the-budget-runs-out",
        ),
    ],
)
async def test_boot_chain_says_trying_next_only_when_another_source_follows(
    monkeypatch: pytest.MonkeyPatch,
    names: list[str],
    outcomes: dict[str, str],
    expected: list[tuple[str, str | None]],
) -> None:
    """Each failure said "trying next", also when a timeout, the budget or the end of the chain
    stopped it, and the fallback said "all sources unavailable" although sources were not tried."""
    chain = [_connection(name) for name in names]
    advised: list[tuple[str, object]] = []

    class _Log:
        def info(self, event: str, **fields: object) -> None:
            del event, fields

        def error(self, event: str, **fields: object) -> None:
            del event, fields

    app = object.__new__(AwsTuiApp)
    object.__setattr__(
        app,
        "_app_ctx",
        SimpleNamespace(
            connection_resolver=SimpleNamespace(list=lambda **_: chain[1:]),
            log_sink=_Log(),
            root_vm=_selected_root(
                chrome=SimpleNamespace(toast_stack=object()),
            ),
        ),
    )
    object.__setattr__(app, "_boot_in_flight", True)

    async def try_connection(self: AwsTuiApp, connection: Connection, *, timeout: float) -> str:
        del self, timeout
        if connection.name not in outcomes:
            raise AssertionError(f"{connection.name} must not be tried")
        if len(outcomes) == 1:
            # Burn the whole budget, so the next candidate is refused by the budget.
            await asyncio.sleep(0.05)
        return outcomes[connection.name]

    async def no_toast(self: AwsTuiApp, connection: Connection, *, index: int, total: int) -> bool:
        del self, connection, index, total
        return False

    async def mount_local(self: AwsTuiApp, *, initial_conn: Connection, reason: str) -> bool:
        del self, initial_conn, reason
        return True

    def advise(_stack: object, **kwargs: object) -> None:
        advised.append((str(kwargs["message"]), kwargs.get("action")))

    monkeypatch.setattr(app_module, "_BOOT_CHAIN_BUDGET_SECONDS", 0.01 if len(outcomes) == 1 else 5)
    monkeypatch.setattr(app_module.notifications, "advise", advise)
    monkeypatch.setattr(AwsTuiApp, "_try_connection", try_connection)
    monkeypatch.setattr(AwsTuiApp, "_raise_attempt_toast_after_grace", no_toast)
    monkeypatch.setattr(AwsTuiApp, "_mount_local_only_dual_pane", mount_local)
    monkeypatch.setattr(AwsTuiApp, "_mark_connection_unreachable", lambda *args: None)

    await app._initial_mount_worker(initial_conn=chain[0])

    assert advised == expected


@pytest.mark.asyncio
async def test_a_cancelled_boot_attempt_dismisses_its_visible_attempt_toast(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cancelled boot attempt left its sticky "trying X" toast on screen.

    The dismissal ran after the try/finally, so a cancellation that propagated through the attempt
    skipped it. The dismissal now runs in the finally, and the cancellation still propagates.
    """
    initial = _connection("initial")
    dismissed: list[str] = []

    class _Log:
        def info(self, event: str, **fields: object) -> None:
            del event, fields

        def error(self, event: str, **fields: object) -> None:
            del event, fields

    app = object.__new__(AwsTuiApp)
    object.__setattr__(
        app,
        "_app_ctx",
        SimpleNamespace(
            connection_resolver=SimpleNamespace(list=lambda **_: []),
            log_sink=_Log(),
            root_vm=_selected_root(),
        ),
    )
    object.__setattr__(app, "_boot_in_flight", True)

    async def cancelled_attempt(self: AwsTuiApp, connection: Connection, *, timeout: float) -> str:
        del self, connection, timeout
        # A real attempt outlives the grace window, so its toast is up when the cancel arrives.
        await asyncio.sleep(0.01)
        raise asyncio.CancelledError

    async def visible_toast(
        self: AwsTuiApp, connection: Connection, *, index: int, total: int
    ) -> bool:
        del self, connection, index, total
        return True

    def record_dismissal(self: AwsTuiApp, connection: Connection) -> None:
        del self
        dismissed.append(connection.name)

    monkeypatch.setattr(AwsTuiApp, "_try_connection", cancelled_attempt)
    monkeypatch.setattr(AwsTuiApp, "_raise_attempt_toast_after_grace", visible_toast)
    monkeypatch.setattr(AwsTuiApp, "_dismiss_attempt_toast", record_dismissal)

    with pytest.raises(asyncio.CancelledError):
        await app._initial_mount_worker(initial_conn=initial)

    assert dismissed == ["initial"]


@pytest.mark.asyncio
async def test_a_cancelled_file_transfer_is_reported_and_still_cancels(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A copy cancelled by navigation or a group cancel was dropped without a log or toast.

    The runner caught only Exception, so the cancellation produced no line and no notice. It is
    logged and noticed now, and the cancellation still propagates.
    """
    logged: list[str] = []
    toasts: list[str] = []

    class _Log:
        def error(self, event: str, **fields: object) -> None:
            del fields
            logged.append(event)

        def info(self, event: str, **fields: object) -> None:
            del fields
            logged.append(event)

    async def cancelled_transfer(*, targets: object) -> None:
        del targets
        raise asyncio.CancelledError

    def record_notice(stack: object, **kwargs: object) -> None:
        del stack
        toasts.append(str(kwargs.get("toast_id")))

    monkeypatch.setattr(app_module.notifications, "advise", record_notice)
    monkeypatch.setattr(AwsTuiApp, "_refresh_transfer_history", lambda self: None)
    app = object.__new__(AwsTuiApp)
    object.__setattr__(
        app,
        "_app_ctx",
        SimpleNamespace(
            log_sink=_Log(),
            root_vm=SimpleNamespace(chrome=SimpleNamespace(toast_stack=object())),
        ),
    )
    dual = SimpleNamespace(copy_across=cancelled_transfer)

    with pytest.raises(asyncio.CancelledError):
        await app._run_file_transfer(
            dual,
            None,
            [object()],
            False,
            lambda: True,
            operation="copy",
        )

    assert "app.copy.cancelled" in logged
    assert "copy-cancelled" in toasts


@pytest.mark.asyncio
async def test_a_cancel_inside_a_candidates_shutdown_does_not_cancel_the_discard_caller() -> None:
    """A cancel raised inside a discarded candidate's shutdown cancelled the caller's task.

    The discard re-raised it, so the caller ended as cancelled although nothing had cancelled it.
    The candidate is still disposed, and the discard completes.
    """
    disposed: list[bool] = []

    class _Candidate:
        async def shutdown(self) -> None:
            raise asyncio.CancelledError

        def dispose(self) -> None:
            disposed.append(True)

    app = object.__new__(AwsTuiApp)

    await app._discard_staged_service_recovery(_Candidate())

    assert disposed == [True]


@pytest.mark.asyncio
async def test_a_caller_cancelled_during_a_candidates_shutdown_still_sees_the_cancel() -> None:
    started, release = asyncio.Event(), asyncio.Event()
    disposed: list[bool] = []

    class _Candidate:
        async def shutdown(self) -> None:
            started.set()
            await release.wait()

        def dispose(self) -> None:
            disposed.append(True)

    app = object.__new__(AwsTuiApp)
    discard = asyncio.create_task(app._discard_staged_service_recovery(_Candidate()))
    await started.wait()
    discard.cancel()

    with pytest.raises(asyncio.CancelledError):
        await discard
    assert disposed == [True]


@pytest.mark.asyncio
async def test_a_cancelled_delete_is_logged_and_noticed_and_still_propagates(monkeypatch) -> None:
    """A delete cancelled by navigation was dropped without a log line or a notice.

    The runner caught only Exception, so the cancellation left no trace, unlike a copy or move.
    It is logged and noticed now, and the cancellation still propagates.
    """
    logged: list[str] = []
    toasts: list[str] = []

    class _Log:
        def error(self, event: str, **fields: object) -> None:
            del fields
            logged.append(event)

        def info(self, event: str, **fields: object) -> None:
            del fields
            logged.append(event)

    async def cancelled_delete(*, targets: object) -> None:
        del targets
        raise asyncio.CancelledError

    def record_notice(stack: object, **kwargs: object) -> None:
        del stack
        toasts.append(str(kwargs.get("toast_id")))

    monkeypatch.setattr(app_module.notifications, "advise", record_notice)
    monkeypatch.setattr(AwsTuiApp, "_refresh_transfer_history", lambda self: None)
    app = object.__new__(AwsTuiApp)
    object.__setattr__(
        app,
        "_app_ctx",
        SimpleNamespace(
            log_sink=_Log(),
            root_vm=SimpleNamespace(chrome=SimpleNamespace(toast_stack=object())),
        ),
    )
    dual = SimpleNamespace(delete_in_focused=cancelled_delete)

    with pytest.raises(asyncio.CancelledError):
        await app._run_delete(dual, None, [object()], False, lambda: True)

    assert "app.delete.cancelled" in logged
    assert "app.delete.failed" not in logged
    assert "delete-cancelled" in toasts


@pytest.mark.asyncio
async def test_a_failed_delete_toast_redacts_the_provider_text(monkeypatch) -> None:
    """The app's delete toast interpolated the raw exception, and a provider error can carry a
    credential. The toast and the log now redact it.
    """
    messages: list[str] = []

    async def refused(*, targets: object) -> None:
        del targets
        raise PermissionError("refused, password=[ab]SECRETTAIL")

    monkeypatch.setattr(
        app_module.notifications, "error", lambda _stack, **kw: messages.append(kw["message"])
    )
    monkeypatch.setattr(AwsTuiApp, "_refresh_transfer_history", lambda self: None)
    app = object.__new__(AwsTuiApp)
    object.__setattr__(
        app,
        "_app_ctx",
        SimpleNamespace(
            log_sink=SimpleNamespace(error=lambda *_a, **_k: None, info=lambda *_a, **_k: None),
            root_vm=SimpleNamespace(chrome=SimpleNamespace(toast_stack=object())),
        ),
    )
    dual = SimpleNamespace(delete_in_focused=refused)

    await app._run_delete(dual, None, [object()], False, lambda: True)

    assert messages == ["delete failed: refused, password=[REDACTED]"]
