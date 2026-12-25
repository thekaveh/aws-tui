"""Package-level sanity smoke tests — the package imports, version is
set, and the app class is exposed. The bare-minimum CI must keep
green; per-layer behavioral coverage lives in the tier suites under
unit/, integration/, snapshot/, and e2e/.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import runpy
import subprocess
import sys
from collections import deque
from pathlib import Path
from types import SimpleNamespace

import pytest
from vmx import NULL_DISPATCHER, MessageHub

from aws_tui import __version__
from aws_tui.infra.config_store import ConfigStore
from aws_tui.infra.log_sink import LogSink
from aws_tui.vm.chrome.toast_stack_vm import ToastStackVM
from tests.helpers import (
    DATA_CONTROL_SEQUENCES,
    DATA_CONTROL_SEQUENCES_SHOWN,
    EVENT_TIMEOUT_SECONDS,
    assert_no_data_control_sequences,
)


def test_version_is_set() -> None:
    """``__version__`` is exposed at the package root and follows semver.

    The literal value is *not* pinned here so a version bump doesn't
    cascade into a test failure — release plumbing is the right place
    for that gate.
    """
    from aws_tui import __version__

    assert isinstance(__version__, str)
    assert re.match(r"^\d+\.\d+\.\d+([.-].+)?$", __version__), __version__


def test_app_class_is_exposed() -> None:
    """``AwsTuiApp`` is importable from the top-level package."""
    from aws_tui import AwsTuiApp, __version__

    assert AwsTuiApp.__name__ == "AwsTuiApp"
    assert AwsTuiApp.TITLE == "aws-tui"
    assert f"v{__version__}" == AwsTuiApp.SUB_TITLE


def test_cli_help_prints_without_launching_app(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from aws_tui import app as app_module

    def fail_build_context(*_args: object, **_kwargs: object) -> None:
        pytest.fail("--help should not construct the Textual app context")

    monkeypatch.setattr(sys, "argv", ["aws-tui", "--help"])
    monkeypatch.setattr(app_module, "build_app_context", fail_build_context)

    with pytest.raises(SystemExit) as exc_info:
        app_module.main()

    assert exc_info.value.code == 0
    assert "--demo" in capsys.readouterr().out


def test_cli_unknown_flag_fails_without_launching_app(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from aws_tui import app as app_module

    def fail_build_context(*_args: object, **_kwargs: object) -> None:
        pytest.fail("unknown CLI flags should not construct the Textual app context")

    monkeypatch.setattr(sys, "argv", ["aws-tui", "--wat"])
    monkeypatch.setattr(app_module, "build_app_context", fail_build_context)

    with pytest.raises(SystemExit) as exc_info:
        app_module.main()

    assert exc_info.value.code == 2
    assert "unrecognized arguments: --wat" in capsys.readouterr().err


def test_cli_version_prints_without_launching_app(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from aws_tui import app as app_module

    def fail_build_context(*_args: object, **_kwargs: object) -> None:
        pytest.fail("--version should not construct the Textual app context")

    monkeypatch.setattr(sys, "argv", ["aws-tui", "--version"])
    monkeypatch.setattr(app_module, "build_app_context", fail_build_context)

    app_module.main()

    assert capsys.readouterr().out == f"aws-tui {__version__} (demo: disabled)\n"


def test_cli_version_survives_malformed_transfer_linger_override() -> None:
    env = {**os.environ, "AWS_TUI_TRANSFER_LINGER": "not-a-number"}

    result = subprocess.run(
        [sys.executable, "-m", "aws_tui", "--version"],
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
        env=env,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout == f"aws-tui {__version__} (demo: disabled)\n"


@pytest.mark.parametrize("value", ["not-a-number", "nan", "inf", "-1"])
def test_invalid_transfer_linger_override_falls_back_to_default(value: str) -> None:
    env = {**os.environ, "AWS_TUI_TRANSFER_LINGER": value}

    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "from aws_tui.ui.widgets.transfers_overlay import _LINGER_SECONDS; "
            "print(_LINGER_SECONDS)",
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
        env=env,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout == "3.0\n"


def test_cli_version_reports_demo_flag_without_launching_app(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from aws_tui import app as app_module

    def fail_build_context(*_args: object, **_kwargs: object) -> None:
        pytest.fail("--version should not construct the Textual app context")

    monkeypatch.setattr(sys, "argv", ["aws-tui", "--demo", "--version"])
    monkeypatch.setattr(app_module, "build_app_context", fail_build_context)

    app_module.main()

    assert capsys.readouterr().out == f"aws-tui {__version__} (demo: enabled)\n"


def test_cli_version_reports_env_demo_without_launching_app(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from aws_tui import app as app_module

    def fail_build_context(*_args: object, **_kwargs: object) -> None:
        pytest.fail("--version should not construct the Textual app context")

    monkeypatch.setattr(sys, "argv", ["aws-tui", "--version"])
    monkeypatch.setenv("AWS_TUI_DEMO", "yes")
    monkeypatch.setattr(app_module, "build_app_context", fail_build_context)

    app_module.main()

    assert capsys.readouterr().out == f"aws-tui {__version__} (demo: enabled)\n"


def test_python_module_entrypoint_invokes_main(monkeypatch: pytest.MonkeyPatch) -> None:
    import aws_tui.app as app_module

    calls: list[str] = []

    def fake_main() -> None:
        calls.append("main")

    monkeypatch.setattr(app_module, "main", fake_main)

    runpy.run_module("aws_tui.__main__", run_name="__main__")

    assert calls == ["main"]


def test_cli_demo_flag_reaches_app_context(monkeypatch: pytest.MonkeyPatch) -> None:
    from aws_tui import app as app_module

    contexts: list[object] = []
    demos: list[bool] = []

    def fake_build_app_context(*, demo: bool) -> object:
        demos.append(demo)
        return SimpleNamespace(athena_drafts_shutdown_warning=None)

    class FakeApp:
        crash_report = None

        def __init__(self, *, context: object) -> None:
            contexts.append(context)

        def run(self) -> None:
            return None

    monkeypatch.setattr(sys, "argv", ["aws-tui", "--demo"])
    monkeypatch.delenv("AWS_TUI_DEMO", raising=False)
    monkeypatch.setattr(app_module, "build_app_context", fake_build_app_context)
    monkeypatch.setattr(app_module, "AwsTuiApp", FakeApp)

    app_module.main()

    assert demos == [True]
    assert len(contexts) == 1


def test_cli_env_demo_reaches_app_context(monkeypatch: pytest.MonkeyPatch) -> None:
    from aws_tui import app as app_module

    demos: list[bool] = []

    def fake_build_app_context(*, demo: bool) -> object:
        demos.append(demo)
        return SimpleNamespace(athena_drafts_shutdown_warning=None)

    class FakeApp:
        crash_report = None

        def __init__(self, *, context: object) -> None:
            pass

        def run(self) -> None:
            return None

    monkeypatch.setattr(sys, "argv", ["aws-tui"])
    monkeypatch.setenv("AWS_TUI_DEMO", "yes")
    monkeypatch.setattr(app_module, "build_app_context", fake_build_app_context)
    monkeypatch.setattr(app_module, "AwsTuiApp", FakeApp)

    app_module.main()

    assert demos == [True]


def test_cli_returns_failure_when_textual_swallows_fatal_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from aws_tui import app as app_module

    report = SimpleNamespace(
        exception_type="RuntimeError",
        exception_message="boom",
        dump_path=Path("/tmp/crash.txt"),
    )

    class FakeApp:
        crash_report = report

        def __init__(self, *, context: object) -> None:
            pass

        def run(self) -> None:
            return None

    monkeypatch.setattr(sys, "argv", ["aws-tui"])
    monkeypatch.setattr(
        app_module,
        "build_app_context",
        lambda *, demo: SimpleNamespace(athena_drafts_shutdown_warning=None),
    )
    monkeypatch.setattr(app_module, "AwsTuiApp", FakeApp)

    with pytest.raises(SystemExit) as exc_info:
        app_module.main()

    assert exc_info.value.code == 1


def test_cli_reports_redacted_startup_failure_before_app_construction(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from aws_tui import app as app_module

    def fail_build_context(*, demo: bool) -> object:
        del demo
        raise RuntimeError("secret_access_key=SUPERSECRET")

    monkeypatch.setattr(sys, "argv", ["aws-tui"])
    monkeypatch.setattr(app_module, "build_app_context", fail_build_context)

    with pytest.raises(SystemExit) as exc_info:
        app_module.main()

    assert exc_info.value.code == 1
    stderr = capsys.readouterr().err
    assert "aws-tui failed to start" in stderr
    assert "RuntimeError" in stderr
    assert "[REDACTED]" in stderr
    assert "SUPERSECRET" not in stderr


@pytest.mark.parametrize("failure", ["startup", "unsafe-cache-folder"])
def test_cli_prints_control_characters_in_a_startup_failure_as_escapes(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    failure: str,
) -> None:
    from aws_tui import app as app_module
    from aws_tui.domain.transfer_history import UnsafeMetadataDirectory
    from tests.helpers import DATA_CONTROL_SEQUENCES, DATA_CONTROL_SEQUENCES_SHOWN

    name = f"cache{DATA_CONTROL_SEQUENCES}\nRows: 0"

    def fail_build_context(*, demo: bool) -> object:
        del demo
        if failure == "startup":
            raise RuntimeError(f"cannot open /home/{name}")
        raise UnsafeMetadataDirectory(Path("/home") / name, Path("/home") / name)

    monkeypatch.setattr(sys, "argv", ["aws-tui"])
    monkeypatch.setattr(app_module, "build_app_context", fail_build_context)

    with pytest.raises(SystemExit):
        app_module.main()

    stderr = capsys.readouterr().err
    assert "aws-tui failed to start" in stderr
    assert "\x1b" not in stderr, "raw ESC reached the shell"
    assert "\x9b" not in stderr, "raw 8-bit CSI reached the shell"
    assert f"cache{DATA_CONTROL_SEQUENCES_SHOWN}\\nRows: 0" in stderr
    assert "\nRows: 0" not in stderr, "a name forged a line"


def test_cli_closes_context_when_app_construction_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from aws_tui import app as app_module

    class Context:
        closed = False

        def close_unstarted(self) -> None:
            self.closed = True

    context = Context()

    class FailingApp:
        def __init__(self, *, context: object) -> None:
            del context
            raise RuntimeError("app construction failed")

    monkeypatch.setattr(sys, "argv", ["aws-tui"])
    monkeypatch.setattr(app_module, "build_app_context", lambda *, demo: context)
    monkeypatch.setattr(app_module, "AwsTuiApp", FailingApp)

    with pytest.raises(SystemExit) as exc_info:
        app_module.main()

    assert exc_info.value.code == 1
    assert context.closed


def test_bound_action_records_action_id(monkeypatch: pytest.MonkeyPatch) -> None:
    from aws_tui import app as app_module

    app = object.__new__(app_module.AwsTuiApp)
    app._action_ring = deque(maxlen=100)  # type: ignore[attr-defined]
    app._last_action_id = None  # type: ignore[attr-defined]
    app._current_mode = "default"  # type: ignore[attr-defined]
    app._screen_stacks = {"default": []}  # type: ignore[attr-defined]
    monkeypatch.setattr(app, "_cycle_focus", lambda *, reverse: None)

    app.action_switch_focus()

    assert app.last_action_id == "pane.switch_focus"
    assert str(app._action_ring[-1]).endswith(" pane.switch_focus")  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_content_swap_waits_for_every_cancelled_transfer_worker() -> None:
    from textual.worker import WorkerCancelled

    from aws_tui import app as app_module

    slow_worker_drained = asyncio.Event()

    class _CancelledWorker:
        async def wait(self) -> None:
            raise WorkerCancelled

    class _SlowWorker:
        async def wait(self) -> None:
            slow_worker_drained.set()

    class _Workers:
        def cancel_group(self, *_args: object) -> tuple[object, ...]:
            return (_CancelledWorker(), _SlowWorker())

        async def wait_for_complete(self, workers: tuple[object, ...]) -> None:
            await workers[0].wait()  # type: ignore[attr-defined]

    app = object.__new__(app_module.AwsTuiApp)
    app._workers = _Workers()  # type: ignore[attr-defined]

    await app._cancel_transfer_workers_before_content_swap()

    assert slow_worker_drained.is_set()


class _DraftOwner:
    def __init__(self, events, *, fail=False):
        self.events = events
        self.fail = fail

    async def shutdown(self):
        from aws_tui.vm.athena.drafts_vm import DraftFlushReport

        self.events.append("drafts.shutdown")
        if self.fail:
            raise RuntimeError("draft cleanup failed")
        return DraftFlushReport(0, False)

    def dispose(self):
        self.events.append("drafts.dispose")


@pytest.mark.asyncio
async def test_app_shutdown_awaits_hosted_vm_shutdown_before_root_dispose() -> None:
    from aws_tui import app as app_module

    events: list[str] = []

    class _HistoryVM:
        async def shutdown(self) -> None:
            events.append("history.shutdown")

        def dispose(self) -> None:
            events.append("history.dispose")

    class _ContentHost:
        async def shutdown(self) -> None:
            events.append("content.shutdown")

    class _RootVM:
        content_host = _ContentHost()

        def dispose(self) -> None:
            events.append("root.dispose")

    class _Disposable:
        def dispose(self) -> None:
            pass

    async def close_clients() -> None:
        events.append("clients.close")

    app = object.__new__(app_module.AwsTuiApp)
    app._workers = SimpleNamespace(cancel_group=lambda *_args: None)  # type: ignore[attr-defined]
    app._pane_state_sub = None  # type: ignore[attr-defined]
    app._connection_list_sub = None  # type: ignore[attr-defined]
    app._nav_selection_sub = None  # type: ignore[attr-defined]
    app._cursor_sub = None  # type: ignore[attr-defined]
    app._app_ctx = SimpleNamespace(  # type: ignore[attr-defined]
        transfers_vm=SimpleNamespace(
            cancel_all_command=SimpleNamespace(execute=lambda: None), dispose=lambda: None
        ),
        athena_drafts_vm=_DraftOwner(events),
        athena_drafts_shutdown_warning=None,
        transfer_history_vm=_HistoryVM(),
        aws_session=SimpleNamespace(aclose_all_clients=close_clients),
        log_sink=SimpleNamespace(
            flush=lambda: events.append("logs.flush"),
            close=lambda: events.append("logs.close"),
        ),
        s3_connections_vm=_Disposable(),
        command_palette_vm=_Disposable(),
        quick_look_vm=_Disposable(),
        confirm_vm=_Disposable(),
        table_clipboard_vm=SimpleNamespace(dispose=lambda: events.append("clipboard.dispose")),
        clipboard_vm=SimpleNamespace(dispose=lambda: events.append("os-clipboard.dispose")),
        root_vm=_RootVM(),
        focus_coordinator=_Disposable(),
        demo_emrs={},
    )

    await app._aws_tui_shutdown()

    assert events == [
        "history.shutdown",
        "drafts.shutdown",
        "content.shutdown",
        "clients.close",
        "drafts.dispose",
        "history.dispose",
        "clipboard.dispose",
        "os-clipboard.dispose",
        "root.dispose",
        "logs.flush",
        "logs.close",
    ]


@pytest.mark.asyncio
async def test_app_shutdown_records_failures_continues_and_closes_logging_last() -> None:
    from aws_tui import app as app_module

    events: list[str] = []

    class _ContentHost:
        async def shutdown(self) -> None:
            events.append("content.shutdown")

    class _Disposable:
        def __init__(self, name: str, *, fail: bool = False) -> None:
            self._name = name
            self._fail = fail

        def dispose(self) -> None:
            events.append(f"{self._name}.dispose")
            if self._fail:
                raise RuntimeError(f"{self._name} failed")

    class _Root(_Disposable):
        content_host = _ContentHost()

    class _HistoryVM(_Disposable):
        async def shutdown(self) -> None:
            events.append("history.shutdown")

    class _Log:
        def error(self, event: str, **fields: object) -> None:
            events.append(f"log.error:{event}:{fields['step']}")

        def flush(self) -> None:
            events.append("logs.flush")

        def close(self) -> None:
            events.append("logs.close")

    async def close_clients() -> None:
        events.append("clients.close")
        raise RuntimeError("clients failed")

    async def close_demo() -> None:
        events.append("demo.close")

    app = object.__new__(app_module.AwsTuiApp)
    app._workers = SimpleNamespace(cancel_group=lambda *_args: None)  # type: ignore[attr-defined]
    app._pane_state_sub = None  # type: ignore[attr-defined]
    app._connection_list_sub = None  # type: ignore[attr-defined]
    app._nav_selection_sub = None  # type: ignore[attr-defined]
    app._cursor_sub = None  # type: ignore[attr-defined]
    app._app_ctx = SimpleNamespace(  # type: ignore[attr-defined]
        transfers_vm=SimpleNamespace(
            cancel_all_command=SimpleNamespace(execute=lambda: None),
            dispose=lambda: events.append("transfers.dispose"),
        ),
        athena_drafts_vm=_DraftOwner(events, fail=True),
        athena_drafts_shutdown_warning=None,
        transfer_history_vm=_HistoryVM("history"),
        aws_session=SimpleNamespace(aclose_all_clients=close_clients),
        log_sink=_Log(),
        s3_connections_vm=_Disposable("connections", fail=True),
        command_palette_vm=SimpleNamespace(
            shutdown=_complete,
            dispose=lambda: events.append("palette.dispose"),
        ),
        quick_look_vm=_Disposable("quick-look"),
        confirm_vm=_Disposable("confirm"),
        table_clipboard_vm=_Disposable("clipboard"),
        clipboard_vm=_Disposable("os-clipboard"),
        root_vm=_Root("root"),
        focus_coordinator=_Disposable("focus"),
        demo_emrs={"demo": SimpleNamespace(aclose=close_demo)},
    )

    await app._aws_tui_shutdown()

    assert (
        events.index("history.shutdown")
        < events.index("drafts.shutdown")
        < events.index("content.shutdown")
    )
    assert events.index("drafts.dispose") < events.index("logs.flush")
    assert "log.error:app.shutdown.cleanup_failed:athena_drafts.shutdown" in events
    assert events.index("history.dispose") < events.index("root.dispose")
    assert events.index("root.dispose") < events.index("logs.flush")
    assert events.index("focus.dispose") < events.index("logs.flush")
    assert events.index("demo.close") < events.index("logs.flush")
    assert "log.error:app.shutdown.cleanup_failed:aws_session.aclose_all_clients" in events
    assert "log.error:app.shutdown.cleanup_failed:s3_connections_vm.dispose" in events
    assert events[-1] == "logs.close"
    assert app._shutdown_errors == (  # type: ignore[attr-defined]
        ("athena_drafts.shutdown", "RuntimeError"),
        ("aws_session.aclose_all_clients", "RuntimeError"),
        ("s3_connections_vm.dispose", "RuntimeError"),
    )


@pytest.mark.asyncio
async def test_app_shutdown_waits_for_host_after_cancellation() -> None:
    from aws_tui import app as app_module

    events: list[str] = []
    shutdown_started = asyncio.Event()
    finish_shutdown = asyncio.Event()

    class _HistoryVM:
        async def shutdown(self) -> None:
            events.append("history.shutdown")

        def dispose(self) -> None:
            events.append("history.dispose")

    class _ContentHost:
        async def shutdown(self) -> None:
            events.append("content.shutdown.started")
            shutdown_started.set()
            await finish_shutdown.wait()
            events.append("content.shutdown.finished")

    class _RootVM:
        content_host = _ContentHost()

        def dispose(self) -> None:
            events.append("root.dispose")

    class _Disposable:
        def dispose(self) -> None:
            pass

    app = object.__new__(app_module.AwsTuiApp)
    app._workers = SimpleNamespace(cancel_group=lambda *_args: None)  # type: ignore[attr-defined]
    app._pane_state_sub = None  # type: ignore[attr-defined]
    app._connection_list_sub = None  # type: ignore[attr-defined]
    app._nav_selection_sub = None  # type: ignore[attr-defined]
    app._cursor_sub = None  # type: ignore[attr-defined]
    app._app_ctx = SimpleNamespace(  # type: ignore[attr-defined]
        transfers_vm=SimpleNamespace(
            cancel_all_command=SimpleNamespace(execute=lambda: None), dispose=lambda: None
        ),
        athena_drafts_vm=_DraftOwner(events),
        athena_drafts_shutdown_warning=None,
        transfer_history_vm=_HistoryVM(),
        aws_session=SimpleNamespace(aclose_all_clients=lambda: _complete()),
        log_sink=SimpleNamespace(flush=lambda: None, close=lambda: None),
        s3_connections_vm=_Disposable(),
        command_palette_vm=_Disposable(),
        quick_look_vm=_Disposable(),
        confirm_vm=_Disposable(),
        table_clipboard_vm=_Disposable(),
        clipboard_vm=_Disposable(),
        root_vm=_RootVM(),
        focus_coordinator=_Disposable(),
        demo_emrs={},
    )

    shutdown_task = asyncio.create_task(app._aws_tui_shutdown())
    await asyncio.wait_for(shutdown_started.wait(), timeout=EVENT_TIMEOUT_SECONDS)
    shutdown_task.cancel()
    await asyncio.sleep(0)

    assert events == ["history.shutdown", "drafts.shutdown", "content.shutdown.started"]
    assert not shutdown_task.done()

    finish_shutdown.set()
    await shutdown_task

    assert events == [
        "history.shutdown",
        "drafts.shutdown",
        "content.shutdown.started",
        "content.shutdown.finished",
        "drafts.dispose",
        "history.dispose",
        "root.dispose",
    ]


async def _complete() -> None:
    return None


def test_build_crash_report_writes_crash_log_event(tmp_path: Path) -> None:
    from aws_tui import app as app_module

    log_sink = LogSink(base_dir=tmp_path / "log")
    app = object.__new__(app_module.AwsTuiApp)
    app._app_ctx = SimpleNamespace(log_sink=log_sink)  # type: ignore[attr-defined]
    app._action_ring = deque(maxlen=100)  # type: ignore[attr-defined]
    app._last_action_id = None  # type: ignore[attr-defined]

    try:
        report = app._build_crash_report(RuntimeError("boom"))
    finally:
        log_sink.close()

    lines = (tmp_path / "log" / "aws-tui.log").read_text(encoding="utf-8").splitlines()
    records = [json.loads(line) for line in lines]
    crash_records = [record for record in records if record["event"] == "crash.captured"]
    assert len(crash_records) == 1
    assert crash_records[0]["exception_type"] == "RuntimeError"
    assert crash_records[0]["dump_path"] == str(report.dump_path)


def test_a_later_fatal_error_keeps_the_root_cause_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Teardown after the first fatal error can raise again; main() must name the first."""
    from textual.app import App

    from aws_tui import app as app_module

    handled: list[BaseException] = []
    monkeypatch.setattr(App, "_handle_exception", lambda _self, error: handled.append(error))
    log_sink = LogSink(base_dir=tmp_path / "log")
    app = object.__new__(app_module.AwsTuiApp)
    app._app_ctx = SimpleNamespace(log_sink=log_sink)  # type: ignore[attr-defined]
    app._action_ring = deque(maxlen=100)  # type: ignore[attr-defined]
    app._last_action_id = None  # type: ignore[attr-defined]
    app._crash_report = None  # type: ignore[attr-defined]
    monkeypatch.setattr(app, "_lifecycle_mount_widget", lambda *_args: None)
    monkeypatch.setattr(app, "_content_mount_owner", lambda _error: None)
    root, consequence = RuntimeError("root cause"), ValueError("teardown consequence")

    try:
        app._handle_exception(root)
        app._handle_exception(consequence)
    finally:
        log_sink.close()

    assert handled == [root, consequence]
    report = app.crash_report
    assert report is not None
    assert (report.exception_type, report.exception_message) == ("RuntimeError", "root cause")
    assert len(list((tmp_path / "crash").glob("*"))) == 2, "each error keeps its own dump"


def test_build_crash_report_redacts_modal_and_stderr_fields(tmp_path: Path) -> None:
    from aws_tui import app as app_module

    log_sink = LogSink(base_dir=tmp_path / "log")
    app = object.__new__(app_module.AwsTuiApp)
    app._app_ctx = SimpleNamespace(log_sink=log_sink)  # type: ignore[attr-defined]
    app._action_ring = deque(maxlen=100)  # type: ignore[attr-defined]
    app._last_action_id = None  # type: ignore[attr-defined]

    try:
        try:
            raise RuntimeError(
                "failed https://user:pass@example.com/bucket?token=tok123 secret_access_key=SECRET"
            )
        except RuntimeError as exc:
            report = app._build_crash_report(exc)
    finally:
        log_sink.close()

    rendered = f"{report.exception_message}\n{report.traceback_short}"
    for leaked in ["user:pass", "tok123", "SECRET"]:
        assert leaked not in rendered
    assert "example.com" in rendered
    assert "[REDACTED]" in rendered


def test_build_crash_report_writes_redacted_fallback_when_dump_write_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from aws_tui import app as app_module

    real_short_traceback = app_module.CrashDump.short_traceback

    class BrokenCrashDump:
        def __init__(self, **_kwargs: object) -> None:
            pass

        def write(self, **_kwargs: object) -> Path:
            raise OSError("disk full private_key=SECRETPRIVATE")

        @staticmethod
        def short_traceback(exc: BaseException, *, max_lines: int = 5) -> str:
            return real_short_traceback(exc, max_lines=max_lines)

    monkeypatch.setattr(app_module, "CrashDump", BrokenCrashDump)
    log_sink = LogSink(base_dir=tmp_path / "log")
    app = object.__new__(app_module.AwsTuiApp)
    app._app_ctx = SimpleNamespace(log_sink=log_sink)  # type: ignore[attr-defined]
    app._action_ring = deque(maxlen=100)  # type: ignore[attr-defined]
    app._last_action_id = None  # type: ignore[attr-defined]

    try:
        report = app._build_crash_report(RuntimeError("boom api_key=SECRETAPI"))
    finally:
        log_sink.close()

    assert report.dump_path.parent == tmp_path / "log"
    assert report.dump_path.name.startswith("crash-fallback-")
    fallback = report.dump_path.read_text(encoding="utf-8")
    assert "crash dump unavailable" in fallback
    for leaked in ["SECRETAPI", "SECRETPRIVATE"]:
        assert leaked not in fallback
    assert "[REDACTED]" in fallback
    records = [
        json.loads(line)
        for line in (tmp_path / "log" / "aws-tui.log").read_text(encoding="utf-8").splitlines()
    ]
    crash_records = [record for record in records if record["event"] == "crash.captured"]
    assert len(crash_records) == 1
    assert crash_records[0]["dump_path"] == str(report.dump_path)


def _config_risk_ctx(tmp_path: Path, toml_text: str) -> object:
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    config_path = config_dir / "config.toml"
    config_path.write_text(toml_text, encoding="utf-8")
    return SimpleNamespace(
        config_store=ConfigStore(path=config_path),
        log_sink=LogSink(base_dir=tmp_path / "log"),
        root_vm=SimpleNamespace(
            chrome=SimpleNamespace(
                toast_stack=ToastStackVM(
                    hub=MessageHub(),
                    dispatcher=NULL_DISPATCHER,
                )
            )
        ),
    )


def test_config_risk_toasts_ignore_safe_credentials_and_aws_entries(tmp_path: Path) -> None:
    from aws_tui import app as app_module

    ctx = _config_risk_ctx(
        tmp_path,
        "[connections.aws]\n"
        'kind = "aws"\n'
        'profile = "dev"\n'
        "\n"
        "[connections.keychain]\n"
        'kind = "s3-compatible"\n'
        'endpoint_url = "https://example.com"\n'
        'region = "us-east-1"\n'
        'credentials = "keychain:minio"\n'
        "verify_tls = true\n"
        "\n"
        "[connections.env]\n"
        'kind = "s3-compatible"\n'
        'endpoint_url = "https://example.net"\n'
        'region = "us-east-1"\n'
        'credentials = "env:R2_"\n'
        "verify_tls = true\n",
    )
    try:
        app_module._raise_config_risk_toasts(ctx)  # type: ignore[arg-type]
        assert ctx.root_vm.chrome.toast_stack.toasts == ()
    finally:
        ctx.log_sink.close()


def test_config_risk_scan_logs_and_continues_on_invalid_config(tmp_path: Path) -> None:
    from aws_tui import app as app_module

    ctx = _config_risk_ctx(tmp_path, "[connections.bad]\nkind = ")
    try:
        app_module._raise_config_risk_toasts(ctx)  # type: ignore[arg-type]
        assert ctx.root_vm.chrome.toast_stack.toasts == ()
        ctx.log_sink.flush()
    finally:
        ctx.log_sink.close()

    raw = (tmp_path / "log" / "aws-tui.log").read_text(encoding="utf-8")
    assert "app.config_risk_scan.failed" in raw
    assert "ConfigError" in raw


@pytest.mark.asyncio
async def test_rebind_pane_threads_verify_tls_to_s3fs(monkeypatch: pytest.MonkeyPatch) -> None:
    from aws_tui import app as app_module
    from aws_tui.infra.connection_resolver import Connection

    providers: list[object] = []

    class RecordingS3FS:
        def __init__(self, **kwargs: object) -> None:
            self.kwargs = kwargs

    class FakePane:
        async def swap_provider(self, provider: object, **_kwargs: object) -> None:
            providers.append(provider)

    monkeypatch.setattr("aws_tui.domain.s3_fs.S3FS", RecordingS3FS)
    monkeypatch.setattr("aws_tui.services.s3.service._aioboto3_session_for", lambda _conn: object())
    app = object.__new__(app_module.AwsTuiApp)
    conn = Connection(
        name="minio",
        kind="s3-compatible",
        region="us-east-1",
        source="explicit",
        endpoint_url="https://minio.local",
        force_path_style=True,
        verify_tls=False,
    )

    await app._rebind_pane_to_connection(FakePane(), conn)

    [provider] = providers
    assert isinstance(provider, RecordingS3FS)
    assert provider.kwargs["verify_tls"] is False


@pytest.mark.asyncio
async def test_rebind_pane_to_local_preserves_s3_service_local_root(tmp_path: Path) -> None:
    from aws_tui import app as app_module
    from aws_tui.domain.local_fs import LocalFS

    providers: list[object] = []

    class FakePane:
        async def swap_provider(self, provider: object, **_kwargs: object) -> None:
            providers.append(provider)

    app = object.__new__(app_module.AwsTuiApp)
    app._app_ctx = SimpleNamespace(  # type: ignore[attr-defined]
        registry=SimpleNamespace(
            get=lambda _service_id: SimpleNamespace(
                build_local_provider=lambda: LocalFS(root=tmp_path)
            )
        ),
    )

    await app._rebind_pane_to_local(FakePane())

    [provider] = providers
    assert isinstance(provider, LocalFS)
    assert provider._root == tmp_path.resolve()  # type: ignore[attr-defined]


def test_open_settings_records_registered_action_id() -> None:
    from collections import deque
    from types import SimpleNamespace

    from aws_tui import app as app_module

    executed: list[str] = []
    app = object.__new__(app_module.AwsTuiApp)
    app._action_ring = deque(maxlen=100)  # type: ignore[attr-defined]
    app._last_action_id = None  # type: ignore[attr-defined]
    app._app_ctx = SimpleNamespace(  # type: ignore[attr-defined]
        root_vm=SimpleNamespace(
            services_menu=SimpleNamespace(
                switch_service_command=SimpleNamespace(execute=executed.append)
            )
        )
    )

    app.action_open_settings()

    assert app.last_action_id == "app.open_settings"
    assert executed == ["settings"]


def test_move_cursor_routes_emr_through_public_page_api_only() -> None:
    from aws_tui import app as app_module

    class FakeEmrPage:
        def __init__(self) -> None:
            self.moves: list[int] = []

        @property
        def _picker(self) -> object:
            raise AssertionError("app must not inspect the EMR picker")

        @property
        def left_pane(self) -> object:
            raise AssertionError("app must not inspect EMR panes")

        def move_focused(self, delta: int) -> bool:
            self.moves.append(delta)
            return False

    page = FakeEmrPage()
    app = object.__new__(app_module.AwsTuiApp)
    app._nav_has_focus = lambda: False  # type: ignore[method-assign]
    app._glue_page = lambda: None  # type: ignore[method-assign]
    app._athena_page = lambda: None  # type: ignore[method-assign]
    app._emr_page = lambda: page  # type: ignore[method-assign]

    app._move_cursor(1)

    assert page.moves == [1]


@pytest.mark.asyncio
async def test_descend_routes_emr_through_public_page_api_only() -> None:
    from aws_tui import app as app_module

    class FakeEmrPage:
        def __init__(self) -> None:
            self.activations = 0

        @property
        def _picker(self) -> object:
            raise AssertionError("app must not inspect the EMR picker")

        def activate_focused(self) -> bool:
            self.activations += 1
            return True

    page = FakeEmrPage()
    app = object.__new__(app_module.AwsTuiApp)
    app.record_action = lambda _action_id: None  # type: ignore[method-assign]
    app._current_mode = "default"  # type: ignore[attr-defined]
    app._screen_stacks = {"default": []}  # type: ignore[attr-defined]
    app._nav_has_focus = lambda: False  # type: ignore[method-assign]
    app._glue_page = lambda: None  # type: ignore[method-assign]
    app._athena_page = lambda: None  # type: ignore[method-assign]
    app._emr_page = lambda: page  # type: ignore[method-assign]

    await app.action_descend()

    assert page.activations == 1


@pytest.mark.asyncio
async def test_settings_reload_ignores_same_named_non_s3_pane() -> None:
    from aws_tui import app as app_module

    calls: list[tuple[str, str] | None] = []

    class FakePane:
        def __init__(self, key: tuple[str, str] | None) -> None:
            self.current_connection_key = key

    aws_pane = FakePane(("aws", "shared"))
    s3_pane = FakePane(("s3-compatible", "shared"))
    app = object.__new__(app_module.AwsTuiApp)
    app._dual_pane = lambda: SimpleNamespace(left=aws_pane, right=s3_pane)  # type: ignore[method-assign]

    async def fake_local(pane: object) -> None:
        calls.append(pane.current_connection_key)  # type: ignore[attr-defined]

    app._rebind_pane_to_local = fake_local  # type: ignore[method-assign]

    await app._reload_panes_for(("shared",), deleted=True)

    assert calls == [("s3-compatible", "shared")]


@pytest.mark.asyncio
async def test_initial_service_mount_awaits_content_host_operations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from aws_tui import app as app_module

    events: list[str] = []

    class FakeHost:
        pass

    async def replace(_host: object, widget: object) -> None:
        events.append(f"replace:{widget!r}")

    class FakeLogSink:
        def error(self, *_args: object, **_kwargs: object) -> None:
            pytest.fail("mount helper should not log an error")

    app = object.__new__(app_module.AwsTuiApp)
    app._app_ctx = SimpleNamespace(  # type: ignore[attr-defined]
        root_vm=SimpleNamespace(
            content_host=SimpleNamespace(current=object(), current_id="s3"),
            chrome=SimpleNamespace(toast_stack=object()),
        ),
        hub=object(),
        focus_coordinator=object(),
        registry=SimpleNamespace(
            get=lambda _service_id: SimpleNamespace(supports=lambda _connection: True)
        ),
        connection_resolver=SimpleNamespace(list=lambda **_: ()),
        unreachable_connections=set(),
        log_sink=FakeLogSink(),
    )

    monkeypatch.setattr(app, "query_one", lambda *_args, **_kwargs: FakeHost())
    monkeypatch.setattr(app, "_replace_content_widget", replace)
    # Patch where the widget is actually constructed. ``app.py`` used to
    # forward a ``dual_pane_class=`` override that no caller ever varied, so
    # patching the app module's global happened to work; the factory owns
    # construction, so that is the honest seam.
    from aws_tui.ui.widgets import service_view_factory

    monkeypatch.setattr(service_view_factory, "DualPane", lambda *_args, **_kwargs: "dual-pane")

    await app._mount_initial_service_view()

    assert events == ["replace:'dual-pane'"]


@pytest.mark.asyncio
async def test_no_connection_placeholder_mount_awaits_content_host(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from aws_tui import app as app_module

    mounted: list[object] = []
    config_path = tmp_path / "platform-config" / "config.toml"

    class FakeHost:
        pass

    async def replace(_host: object, widget: object) -> None:
        mounted.append(widget)

    app = object.__new__(app_module.AwsTuiApp)
    app._app_ctx = SimpleNamespace(config_store=SimpleNamespace(path=config_path), hub=object())
    monkeypatch.setattr(app, "query_one", lambda *_args, **_kwargs: FakeHost())
    monkeypatch.setattr(app, "_replace_content_widget", replace)

    await app._mount_no_connection_placeholder()

    assert len(mounted) == 1
    from aws_tui.ui.widgets.first_run import FirstRunView

    assert isinstance(mounted[0], FirstRunView)
    assert any(
        str(config_path) in str(getattr(child, "content", "")) for child in mounted[0].compose()
    )


def test_app_uses_public_service_page_operations() -> None:
    app_source = (Path(__file__).parents[2] / "src" / "aws_tui" / "app.py").read_text(
        encoding="utf-8"
    )

    assert "page._project_focus_slot" not in app_source
    assert "emr_page._project_focus_slot" not in app_source
    assert "emr_page._picker" not in app_source


async def test_shared_draft_shutdown_budget_warning_and_late_completion(tmp_path, monkeypatch):
    import threading
    import time

    from aws_tui import app as app_module
    from tests.athena_drafts_helpers import runtime_at
    from tests.helpers import wait_until
    from tests.unit.vm.athena.test_page_vm import PageClient, make_page_vm

    owner, store = runtime_at(tmp_path)
    entered, release = threading.Event(), threading.Event()
    original = store.save

    def stalled(record, *, permit):
        entered.set()
        release.wait()
        return original(record, permit=permit)

    monkeypatch.setattr(store, "save", stalled)

    async def current():
        return True

    pages = [
        make_page_vm(PageClient(), drafts=owner, source_is_current=current),
        make_page_vm(PageClient(connection_name="other"), drafts=owner, source_is_current=current),
    ]
    for page in pages:
        await page.setup()
        page.query.set_sql("SELECT 1")
    states = []
    for page in pages:
        page._draft_session.on_property_changed.subscribe(lambda name: states.append(name))
    events, warnings = [], []

    async def hosted_shutdown():
        events.append("host.shutdown")
        assert owner._terminal is not None
        for page in pages:
            await page.shutdown()

    disposable = SimpleNamespace(dispose=lambda: None)
    app = object.__new__(app_module.AwsTuiApp)
    app._workers = SimpleNamespace(cancel_group=lambda *_args: None)
    app._app_ctx = SimpleNamespace(
        athena_drafts_vm=owner,
        athena_drafts_shutdown_warning=None,
        transfer_history_vm=SimpleNamespace(shutdown=_complete, dispose=lambda: None),
        transfers_vm=SimpleNamespace(
            cancel_all_command=SimpleNamespace(execute=lambda: None), dispose=lambda: None
        ),
        root_vm=SimpleNamespace(
            content_host=SimpleNamespace(shutdown=hosted_shutdown), dispose=lambda: None
        ),
        aws_session=SimpleNamespace(aclose_all_clients=_complete),
        command_palette_vm=disposable,
        s3_connections_vm=disposable,
        quick_look_vm=disposable,
        confirm_vm=disposable,
        table_clipboard_vm=disposable,
        clipboard_vm=disposable,
        focus_coordinator=disposable,
        demo_emrs={},
        log_sink=SimpleNamespace(
            warning=lambda event, **fields: warnings.append((event, fields)),
            error=lambda *a, **kw: None,
            flush=lambda: None,
            close=lambda: events.append("log.close"),
        ),
    )
    start = time.monotonic()
    try:
        await asyncio.gather(app._aws_tui_shutdown(), app._aws_tui_shutdown())
        assert entered.is_set()
        assert time.monotonic() - start < 2.5
        assert owner._terminal.unpersisted == 2
        assert owner._terminal.timed_out
        assert warnings == [("athena.drafts.unpersisted", {"count": 2, "timed_out": True})]
        assert (
            app._app_ctx.athena_drafts_shutdown_warning
            == "Some Athena SQL edits were not confirmed saved before exit."
        )
        assert events == ["host.shutdown", "log.close"]
        before = len(states)
    finally:
        release.set()
    await wait_until(lambda: owner._worker.pending_count == 0, what="late draft worker drained")
    await asyncio.sleep(0)
    assert len(states) == before
    assert all(page.query.draft_state != "saved" for page in pages)
    assert not owner._coordinator.futures


def test_main_prints_retained_draft_warning_once_after_terminal_returns(monkeypatch, capsys):
    from aws_tui import app as app_module

    events = []
    context = SimpleNamespace(
        athena_drafts_shutdown_warning="Some Athena SQL edits were not confirmed saved before exit."
    )

    class App:
        crash_report = None

        def __init__(self, **kwargs):
            assert kwargs["context"] is context

        def run(self):
            events.append("terminal returned")

    monkeypatch.setattr(app_module, "build_app_context", lambda **kwargs: context)
    monkeypatch.setattr(app_module, "AwsTuiApp", App)
    monkeypatch.setattr(app_module, "prefer_sigwinch_resize", lambda: None)
    monkeypatch.setattr("sys.argv", ["aws-tui"])
    app_module.main()
    assert events == ["terminal returned"]
    assert capsys.readouterr().err.count(context.athena_drafts_shutdown_warning) == 1


def test_main_ends_an_error_from_run_without_python_printing_its_raw_message(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Python's own report of a re-raised error repeats the unredacted message.

    The value is a placeholder.
    """
    from aws_tui import app as app_module
    from aws_tui.infra.redaction import redact_text

    context = SimpleNamespace(athena_drafts_shutdown_warning=None)
    error = RuntimeError("driver failed secret_access_key=placeholder-run-value")

    class App:
        crash_report = None

        def __init__(self, **_kwargs: object) -> None:
            pass

        def run(self) -> None:
            raise error

        def _build_crash_report(self, exc: BaseException) -> object:
            return SimpleNamespace(
                exception_type=type(exc).__name__,
                exception_message=redact_text(str(exc)),
                dump_path=Path("crash.txt"),
            )

    monkeypatch.setattr(app_module, "build_app_context", lambda **_kwargs: context)
    monkeypatch.setattr(app_module, "AwsTuiApp", App)
    monkeypatch.setattr(app_module, "prefer_sigwinch_resize", lambda: None)
    monkeypatch.setattr(sys, "argv", ["aws-tui"])

    with pytest.raises(SystemExit) as exc_info:
        app_module.main()

    assert exc_info.value.code == 1
    assert exc_info.value.__suppress_context__
    stderr = capsys.readouterr().err
    assert "aws-tui crashed." in stderr
    assert "placeholder-run-value" not in stderr


@pytest.mark.parametrize("raised", [True, False], ids=["raised-from-run", "kept-by-textual"])
def test_main_prints_control_characters_in_a_crash_message_as_escapes(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], raised: bool
) -> None:
    """The crash summary went to stderr as written, after the terminal was restored.

    An exception message can name an S3 key or a local file, so ESC and an 8-bit
    CSI reached the user's shell and a line feed drew a forged line. The secret
    value is a placeholder.
    """
    from aws_tui import app as app_module
    from aws_tui.infra.redaction import redact_text

    context = SimpleNamespace(athena_drafts_shutdown_warning=None)
    error = RuntimeError(
        f"upload failed for s3://bucket/{DATA_CONTROL_SEQUENCES}\n  dump: forged "
        "secret_access_key=placeholder-crash-value"
    )

    def report_for(exc: BaseException) -> object:
        return SimpleNamespace(
            exception_type=type(exc).__name__,
            exception_message=redact_text(str(exc)),
            dump_path=Path("crash.txt"),
        )

    class App:
        crash_report = None if raised else report_for(error)
        launch_error = None

        def __init__(self, **_kwargs: object) -> None:
            pass

        def run(self) -> None:
            if raised:
                raise error

        def _build_crash_report(self, exc: BaseException) -> object:
            return report_for(exc)

    monkeypatch.setattr(app_module, "build_app_context", lambda **_kwargs: context)
    monkeypatch.setattr(app_module, "AwsTuiApp", App)
    monkeypatch.setattr(app_module, "prefer_sigwinch_resize", lambda: None)
    monkeypatch.setattr(sys, "argv", ["aws-tui"])

    with pytest.raises(SystemExit) as exc_info:
        app_module.main()

    assert exc_info.value.code == 1
    stderr = capsys.readouterr().err
    assert_no_data_control_sequences(stderr)
    assert f"s3://bucket/{DATA_CONTROL_SEQUENCES_SHOWN}\\n  dump: forged" in stderr
    assert stderr.count("\n  dump: ") == 1, "the message drew a forged dump line"
    assert "placeholder-crash-value" not in stderr


@pytest.mark.parametrize("explicit", [False, True], ids=["default", "explicit-launch"])
def test_cli_explains_a_cache_folder_reached_through_a_symlink(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    explicit: bool,
) -> None:
    """The refusal names the folder and the link, and says what to do.

    An explicit launch hides other construction errors, which can carry
    source details; this one names only the user's own paths.
    """
    from aws_tui import app as app_module
    from aws_tui.domain.transfer_history import UnsafeMetadataDirectory

    link = tmp_path / "cache-link"
    folder = link / "aws-tui" / "transfers"

    def fail_build_context(**_kwargs: object) -> object:
        raise UnsafeMetadataDirectory(folder, link)

    argv = ["aws-tui", "--profile", "dev"] if explicit else ["aws-tui"]
    monkeypatch.setattr(sys, "argv", argv)
    monkeypatch.setattr(app_module, "build_app_context", fail_build_context)
    monkeypatch.setattr("aws_tui.launch.resolve_launch", lambda _request: object())

    with pytest.raises(SystemExit) as exc_info:
        app_module.main()

    assert exc_info.value.code == 1
    stderr = capsys.readouterr().err
    assert "cache folder is reached through a symbolic link" in stderr
    assert f"Folder: {folder}" in stderr
    assert f"Link:   {link}" in stderr
    assert "Replace the link with a real folder" in stderr
    assert "explicit launch could not be constructed" not in stderr


def test_credential_notices_name_the_palette_retry_that_works_everywhere(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A fixed key sent people to the wrong action.

    On EMR Serverless a opens the application picker, a selects all rows in an idle
    file pane, and r only lists the local panes again after the local fallback.
    """
    from aws_tui import app as app_module

    advised: list[dict[str, object]] = []
    monkeypatch.setattr(
        app_module.notifications, "advise", lambda _stack, **kwargs: advised.append(kwargs)
    )
    app = object.__new__(app_module.AwsTuiApp)
    app._app_ctx = SimpleNamespace(  # type: ignore[attr-defined]
        root_vm=SimpleNamespace(chrome=SimpleNamespace(toast_stack=object()))
    )
    from aws_tui.infra.connection_resolver import Connection

    connection = Connection(
        name="analytics", kind="aws", region="us-east-1", source="explicit", profile="analytics"
    )

    app._show_generic_credential_guidance(connection)
    app._raise_local_fallback_toast()

    hint = "open the command palette and choose Retry active source credentials"
    assert str(advised[0]["message"]).endswith(f"then {hint}.")
    assert advised[1]["action"] == hint
    assert all("press" not in str(call.get("message", "")) for call in advised)
