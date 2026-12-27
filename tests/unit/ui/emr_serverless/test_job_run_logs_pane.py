"""JobRunLogsPane state rendering + key binding tests.

Tests the widget-level rendering contract: different LogsState values
produce different placeholders; pressing enter posts LoadRequested;
file selector chips follow the current file.
"""

from __future__ import annotations

from collections.abc import Callable
from functools import partial

import pytest
from textual.app import App, ComposeResult
from textual.containers import VerticalScroll
from textual.message_pump import MessagePump
from textual.widgets import Log
from vmx import NULL_DISPATCHER, Message, MessageHub

from aws_tui.demo.in_memory_emr import InMemoryEmr as _InMemoryEmr
from aws_tui.domain.emr_logs import EmrServerlessLogsClient, LogFile, LogFileKind
from aws_tui.infra.keymap_store import KeymapStore
from aws_tui.ui.widgets.emr_serverless.job_run_logs_pane import (
    JobRunLogsPane,
    _format_log_file_label,
)
from aws_tui.vm.emr_serverless.job_run_logs_vm import JobRunLogsVM, LogsState
from tests.helpers import (
    DATA_CONTROL_SEQUENCES,
    DATA_CONTROL_SEQUENCES_SHOWN,
    assert_no_data_control_sequences,
    drain_workers,
    focus_and_settle,
    terminal_frame,
    wait_for_queued_callbacks,
    wait_until,
)


def _make_vm() -> tuple[JobRunLogsVM, MessageHub[Message], _InMemoryEmr]:
    fake = _InMemoryEmr()
    hub: MessageHub[Message] = MessageHub()
    logs_client = EmrServerlessLogsClient(
        session=fake._session,
        region_name=None,
    )
    vm = JobRunLogsVM(client=logs_client, hub=hub, dispatcher=NULL_DISPATCHER)
    vm.construct()
    return vm, hub, fake


class _PaneApp(App[None]):
    def __init__(
        self,
        vm: JobRunLogsVM,
        hub: MessageHub[Message],
        *,
        keymap: KeymapStore | None = None,
    ) -> None:
        super().__init__()
        self._vm = vm
        self._hub = hub
        self._keymap = keymap
        self._messages: list[object] = []

    def compose(self) -> ComposeResult:
        yield JobRunLogsPane(self._vm, keymap=self._keymap, id="pane")

    def on_message(self, message: object) -> None:
        # Capture all posted messages for testing
        self._messages.append(message)

    def on_job_run_logs_pane_cloud_watch_stream_selected(self, message):
        self._messages.append(message)

    def on_job_run_logs_pane_follow_requested(self, message):
        self._messages.append(message)

    def on_job_run_logs_pane_log_file_selected(
        self,
        message: JobRunLogsPane.LogFileSelected,
    ) -> None:
        self._messages.append(message)


def _placeholder_text(pane: JobRunLogsPane) -> str:
    """Extract the text from the body placeholder."""
    body = pane.query_one("#logs-body", VerticalScroll)
    placeholders = body.query(".logs-placeholder")
    assert len(placeholders) == 1, f"Expected exactly one placeholder; got {len(placeholders)}"
    return str(placeholders[0].render()).strip()


def test_log_file_label_uses_the_last_worker_marker() -> None:
    log_file = LogFile(
        "SPARK_EXECUTOR/team/applications/a/jobs/r/SPARK_EXECUTOR/7/stderr.gz",
        LogFileKind.EXECUTOR_STDERR,
    )

    assert _format_log_file_label(log_file) == "EXEC 7 stderr"


# ── State rendering tests ────────────────────────────────────────────────────


async def test_fresh_vm_renders_no_run_selected() -> None:
    """A widget mounted with a fresh VM (EMPTY_TARGET state) renders
    the '(no run selected)' placeholder."""
    vm, hub, _fake = _make_vm()
    async with _PaneApp(vm, hub).run_test() as pilot:
        await pilot.pause()
        pane = pilot.app.query_one(JobRunLogsPane)
        text = _placeholder_text(pane)
        assert "(no run selected)" in text


async def test_after_set_target_renders_press_enter() -> None:
    """After set_target is called, the widget transitions to IDLE state
    and renders '(press Enter to load logs)'."""
    vm, hub, _fake = _make_vm()
    async with _PaneApp(vm, hub).run_test() as pilot:
        await pilot.pause()
        pane = pilot.app.query_one(JobRunLogsPane)
        vm.set_target("app-123", "run-456", "s3://bucket/logs/")
        await pilot.pause()
        text = _placeholder_text(pane)
        assert "(press Enter to load logs)" in text


async def test_unknown_log_locations_render_the_detail_retry_instead_of_enter() -> None:
    """Before the run detail names the log locations, Enter cannot load them.

    The pane does not offer Enter; it names the key that rereads the run detail.
    """
    vm, hub, _fake = _make_vm()

    def placeholder() -> str:
        body = pilot.app.query_one(JobRunLogsPane).query_one("#logs-body", VerticalScroll)
        return " ".join(str(item.render()) for item in body.query(".logs-placeholder"))

    async with _PaneApp(vm, hub).run_test() as pilot:
        pane = pilot.app.query_one(JobRunLogsPane)
        vm.set_target("app-123", "run-456", None, metadata_known=False)
        await wait_until(
            lambda: "(no run selected)" not in placeholder() and not pane._body_refresh_pending,
            what="logs body painted for the unread run detail",
        )
        text = _placeholder_text(pane)
        assert "press Enter" not in text
        assert "log locations not known yet" in text
        assert "press r in the detail pane" in text
        assert not pane.can_load
        vm.set_target("app-123", "run-456", "s3://bucket/logs/")
        await wait_until(
            lambda: "(press Enter to load logs)" in placeholder(),
            what="logs body painted once the run detail names the log location",
        )
        assert pane.can_load


async def test_no_log_config_renders_correct_placeholder() -> None:
    """When the run has no log monitoring configured, the widget renders
    the appropriate placeholder message."""
    vm, hub, _fake = _make_vm()
    async with _PaneApp(vm, hub).run_test() as pilot:
        await pilot.pause()
        pane = pilot.app.query_one(JobRunLogsPane)
        # Trigger NO_LOG_CONFIG state by setting target with no log_uri
        vm.set_target("app-123", "run-456", None)
        await pilot.pause()
        text = _placeholder_text(pane)
        assert "(no log monitoring configured" in text


async def test_ready_logs_render_with_a_bounded_widget_count() -> None:
    vm, hub, _fake = _make_vm()
    app = _PaneApp(vm, hub)
    async with app.run_test() as pilot:
        await pilot.pause()
        pane = pilot.app.query_one(JobRunLogsPane)
        vm._lines = tuple(f"line-{index}" for index in range(50))
        vm._set_state(LogsState.READY)
        await pilot.pause()

        body = pane.query_one("#logs-body", VerticalScroll)
        assert len(body.children) == 2
        rendered = "\n".join(body.query_one(Log).lines)
        assert "line-0" in rendered
        assert "line-49" in rendered


@pytest.mark.parametrize(
    ("missing_child", "remaining_child"),
    [("logs-placeholder", "logs-content"), ("logs-content", "logs-placeholder")],
)
async def test_queued_body_refresh_tolerates_child_teardown(
    monkeypatch: pytest.MonkeyPatch, missing_child: str, remaining_child: str
) -> None:
    vm, hub, fake = _make_vm()
    try:
        async with _PaneApp(vm, hub).run_test() as pilot:
            pane = pilot.app.query_one(JobRunLogsPane)
            vm.set_target("app-123", "run-456", "s3://bucket/logs/")
            vm._lines = ("line to keep",)
            vm._set_state(LogsState.READY)
            body = pane.query_one("#logs-body", VerticalScroll)
            # The next body refresh must be queued fresh, so this one has to land first.
            await wait_until(
                lambda: (
                    "line to keep" in body.query_one(Log).lines and not pane._body_refresh_pending
                ),
                what="ready logs body painted",
            )

            queued: list[Callable[[], object]] = []
            screen = pilot.app.screen
            invoke_later = screen._invoke_later

            def hold_body_refresh(callback: Callable[..., object], sender: MessagePump) -> None:
                if isinstance(callback, partial) and callback.func == pane._flush_body_refresh:
                    queued.append(callback)
                else:
                    invoke_later(callback, sender)

            monkeypatch.setattr(screen, "_invoke_later", hold_body_refresh)
            vm.set_target(None, None, None)
            await wait_until(lambda: bool(queued), what="queued logs body refresh")
            assert len(queued) == 1
            assert pane._body_refresh_pending

            remaining = body.get_child_by_id(remaining_child)
            visible = remaining.display
            await body.get_child_by_id(missing_child).remove()
            assert pane.query_one("#logs-body", VerticalScroll) is body
            assert tuple(body.children) == (remaining,)

            queued.pop()()
            assert not pane._body_refresh_pending
            assert remaining.display == visible
    finally:
        await vm.shutdown()
        vm.dispose()
        fake.dispose()


async def test_log_scrollbars_appear_only_when_content_overflows() -> None:
    vm, hub, _fake = _make_vm()
    try:
        async with _PaneApp(vm, hub).run_test(size=(80, 24)) as pilot:
            pane = pilot.app.query_one(JobRunLogsPane)
            vm._lines = ("short ERROR",)
            vm._set_state(LogsState.READY)
            await pilot.pause()
            await pilot.app.workers.wait_for_complete()
            await pilot.pause()
            content = pane.query_one(Log)
            assert not content.show_horizontal_scrollbar
            assert not content.show_vertical_scrollbar

            vm._lines = tuple(f"ERROR {index} " + "x" * 200 for index in range(100))
            vm._notify("lines")
            await pilot.pause()
            await pilot.app.workers.wait_for_complete()
            await pilot.pause()
            assert content.show_horizontal_scrollbar
            assert content.show_vertical_scrollbar
    finally:
        await vm.shutdown()
        vm.dispose()


@pytest.mark.parametrize("bytes_read", [1024, 100 * 1024 * 1024])
async def test_truncation_banner_does_not_claim_a_specific_limit(bytes_read: int) -> None:
    vm, hub, _fake = _make_vm()
    try:
        vm._lines = ("ERROR retained",)
        vm._bytes_read = bytes_read
        vm._set_state(LogsState.TRUNCATED)
        async with _PaneApp(vm, hub).run_test() as pilot:
            await pilot.pause()
            pane = pilot.app.query_one(JobRunLogsPane)
            body = pane.query_one("#logs-body", VerticalScroll)
            rendered = "\n".join(body.query_one(Log).lines)
            assert "ERROR retained" in rendered
            assert "log read truncated" in rendered
            assert "press r to reload" in rendered
            assert "100 MB" not in rendered
    finally:
        await vm.shutdown()
        vm.dispose()


async def test_progress_change_does_not_schedule_body_rebuild(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    vm, hub, _fake = _make_vm()
    app = _PaneApp(vm, hub)
    async with app.run_test() as pilot:
        pane = pilot.app.query_one(JobRunLogsPane)
        scheduled: list[object] = []
        monkeypatch.setattr(pane, "call_after_refresh", scheduled.append)

        pane._on_vm_property_changed("progress")

        assert pane._refresh_status in scheduled
        assert pane._refresh_body not in scheduled


# ── Key binding tests ────────────────────────────────────────────────────────


async def test_pressing_enter_calls_action_load() -> None:
    """When the pane is in focus and has an IDLE target, pressing Enter
    should invoke action_load."""
    vm, hub, _fake = _make_vm()
    app = _PaneApp(vm, hub)
    async with app.run_test() as pilot:
        await pilot.pause()
        pane = pilot.app.query_one(JobRunLogsPane)
        pane.focus()
        await pilot.pause()
        vm.set_target("app-123", "run-456", "s3://bucket/logs/")
        await pilot.pause()
        # Track that action_load was invoked
        calls: list[str] = []
        original_action = pane.action_load

        def spy_action() -> None:
            calls.append("load")
            original_action()

        pane.action_load = spy_action
        await pilot.press("enter")
        await wait_until(
            lambda: "load" in calls,
            what="Enter dispatched log loading",
        )
        assert "load" in calls, "Expected action_load to be called"


async def test_pressing_r_calls_action_reload() -> None:
    """Pressing 'r' should invoke action_reload."""
    vm, hub, _fake = _make_vm()
    app = _PaneApp(vm, hub)
    async with app.run_test() as pilot:
        await pilot.pause()
        pane = pilot.app.query_one(JobRunLogsPane)
        pane.focus()
        await pilot.pause()
        calls: list[str] = []
        original_action = pane.action_reload

        def spy_action() -> None:
            calls.append("reload")
            original_action()

        pane.action_reload = spy_action
        await pilot.press("r")
        await wait_until(
            lambda: "reload" in calls,
            what="reload binding dispatched log reload",
        )
        assert "reload" in calls, "Expected action_reload to be called"


async def test_filter_row_uses_the_configured_filter_key() -> None:
    vm, hub, _fake = _make_vm()
    app = _PaneApp(vm, hub, keymap=KeymapStore(overlay={"emr.logs.filter": "ctrl+f"}))
    async with app.run_test() as pilot:
        await pilot.pause()
        pane = pilot.app.query_one(JobRunLogsPane)
        assert "ctrl+f edit" in str(pane.query_one("#logs-filter").render())


@pytest.mark.parametrize(("mode", "indicator"), [("match", "on"), ("passthrough", "off")])
async def test_narrow_filter_row_keeps_the_filter_state_after_the_caption(
    mode: str, indicator: str
) -> None:
    """Under 75 cells the row dropped the active patterns or "off" altogether."""
    from textual.widgets import Static

    from aws_tui.domain.emr_logs import DEFAULT_LOG_FILTER, FilterMode, LogFilter

    vm, hub, _fake = _make_vm()
    vm.set_filter(LogFilter(DEFAULT_LOG_FILTER.patterns, mode=FilterMode(mode)))
    app = _PaneApp(vm, hub)
    async with app.run_test(size=(60, 24)) as pilot:
        await pilot.pause()
        pane = pilot.app.query_one(JobRunLogsPane)
        assert pane.size.width < 75
        text = str(pane.query_one("#logs-filter", Static).render())
        assert text.startswith(f"filter: loaded data only · {indicator} · "), text
        assert text.endswith("edit · F reset"), text


async def test_left_and_right_select_exact_duplicate_kind_log_files() -> None:
    vm, hub, _fake = _make_vm()
    first = LogFile("logs/SPARK_EXECUTOR/1/stderr.gz", LogFileKind.EXECUTOR_STDERR)
    second = LogFile("logs/SPARK_EXECUTOR/2/stderr.gz", LogFileKind.EXECUTOR_STDERR)
    vm._available_files = (first, second)
    vm._current_file = first
    app = _PaneApp(vm, hub)

    async with app.run_test() as pilot:
        pane = pilot.app.query_one(JobRunLogsPane)
        await focus_and_settle(pane)
        await pilot.press("right")
        await pilot.pause()

        selected = [
            message
            for message in app._messages
            if isinstance(message, JobRunLogsPane.LogFileSelected)
        ]
        assert selected[-1].key == second.key

        vm.select_log_file_key(second.key)
        await pilot.press("left")
        await pilot.pause()
        selected = [
            message
            for message in app._messages
            if isinstance(message, JobRunLogsPane.LogFileSelected)
        ]
        assert selected[-1].key == first.key


async def test_cloudwatch_literal_caption_selectors_freshness_and_clicks(monkeypatch):
    from textual.widgets import Static

    from tests.unit.vm.emr_serverless.test_job_run_logs_vm import _cw_vm

    vm, _fake, names = _cw_vm(monkeypatch)
    await vm.load()
    app = _PaneApp(vm, vm.hub)
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.pause()
        pane = app.query_one(JobRunLogsPane)
        assert "filter: loaded data only" in str(pane.query_one("#logs-filter", Static).render())
        assert "CloudWatch: configured" in " ".join(
            str(chip.render()) for chip in pane.query_one("#logs-sources").query(Static)
        )
        assert "Stopped" in str(pane.query_one("#logs-status", Static).render())
        assert "Start follow" in str(pane.query_one("#logs-status", Static).render())
        assert "ERROR CloudWatch 0" in "\n".join(pane.query_one("#logs-content", Log).lines)
        await focus_and_settle(pane)
        await pilot.press("right")
        await pilot.pause()
        assert any(
            isinstance(m, JobRunLogsPane.CloudWatchStreamSelected) and m.name == names[1]
            for m in app._messages
        )
        await pilot.click("#logs-status")
        await pilot.pause()
        assert any(isinstance(m, JobRunLogsPane.FollowRequested) for m in app._messages)
    await vm.shutdown()
    vm.dispose()


@pytest.mark.parametrize(
    ("prefix", "join", "worker"),
    [
        (None, "/", "applications/jobs/stdout"),
        ("custom", "/", "applications/jobs/stdout"),
        ("custom/", "", "applications/jobs/stdout"),
        ("custom/", "/", "applications/jobs/stdout"),
        ("/applications/a/jobs/r/", "", "applications/jobs/stdout"),
        (
            "/applications/foreign/jobs/prefix/applications/a/jobs/r/",
            "/",
            "applications/jobs/[stdout]",
        ),
    ],
)
async def test_cloudwatch_chips_preserve_run_relative_attempt_worker_identity(prefix, join, worker):
    from aws_tui.domain.emr_cloudwatch_logs import classify_cloudwatch_stream
    from aws_tui.domain.emr_serverless import CloudWatchLogConfiguration
    from aws_tui.ui.widgets.emr_serverless.job_run_logs_pane import _LogFileChip

    configuration = CloudWatchLogConfiguration(True, "/group", prefix)
    names = tuple(
        f"{prefix or ''}{join}applications/a/jobs/r/attempts/{attempt}/SPARK_EXECUTOR/{worker}"
        for attempt in (1, 2)
    )
    fake = _InMemoryEmr()
    for name in names:
        stream = classify_cloudwatch_stream(
            name, configuration=configuration, application_id="a", job_run_id="r"
        )
        assert stream is not None
        fake.add_cloudwatch_stream(
            application_id="a", job_run_id="r", log_group_name="/group", stream=stream, events=()
        )
    hub = MessageHub()
    vm = JobRunLogsVM(client=fake, hub=hub, dispatcher=NULL_DISPATCHER)
    vm.construct()
    vm.set_target("a", "r", None, cloudwatch=configuration)
    app = _PaneApp(vm, hub)
    try:
        await vm.load()
        assert tuple(stream.name for stream in vm.available_streams) == names
        async with app.run_test(size=(180, 24)) as pilot:
            pane = app.query_one(JobRunLogsPane)
            chips = list(pane.query_one(".logs-chip-row").query(_LogFileChip))
            assert [str(chip.render()) for chip in chips] == [
                f"attempts/1/SPARK_EXECUTOR/{worker}",
                f"attempts/2/SPARK_EXECUTOR/{worker}",
            ]
            assert [chip.key for chip in chips] == [f"stream:{name}" for name in names]
            await focus_and_settle(pane)
            await pilot.press("right")
            await pilot.pause()
            selected = [
                message.name
                for message in app._messages
                if isinstance(message, JobRunLogsPane.CloudWatchStreamSelected)
            ]
            assert selected == [names[1]]
            vm.select_cloudwatch_stream(selected[-1])
            await pilot.pause()
            assert vm.current_stream.name == names[1]
            active = list(pane.query_one(".logs-chip-row").query(".-active"))
            assert len(active) == 1
            assert active[0].key == f"stream:{names[1]}"
            await pilot.press("left")
            await pilot.pause()
            assert [
                message.name
                for message in app._messages
                if isinstance(message, JobRunLogsPane.CloudWatchStreamSelected)
            ] == [names[1], names[0]]
    finally:
        await vm.shutdown()
        vm.dispose()


@pytest.mark.parametrize("wide_unicode", [False, True])
async def test_large_log_load_keeps_event_loop_responsive(wide_unicode: bool) -> None:
    """A permitted 10 MB load must leave input/cancellation dispatch responsive."""
    import asyncio
    import time
    from types import SimpleNamespace

    from aws_tui.domain.emr_logs import LogChunk

    vm, hub, _fake = _make_vm()

    async def listing(**kwargs):
        return [LogFile("logs/SPARK_DRIVER/stderr.gz", LogFileKind.DRIVER_STDERR)]

    async def stream(**kwargs):
        for index in range(10):
            lines = (
                ("ERROR " + str(index) + "界" * 250_000,)
                if wide_unicode
                else tuple("ERROR " + "x" * 1994 for _ in range(500))
            )
            yield LogChunk(
                lines,
                (index + 1) * sum(len(line.encode("utf-8")) for line in lines),
                (index + 1) * len(lines),
                len(lines),
                False,
            )
            await asyncio.sleep(0)

    vm._client = SimpleNamespace(list_files=listing, stream=stream)
    gaps: list[float] = []
    finished = asyncio.Event()

    async def heartbeat() -> None:
        while not finished.is_set():
            started = time.monotonic()
            await asyncio.sleep(0.01)
            gaps.append(time.monotonic() - started)

    try:
        async with _PaneApp(vm, hub).run_test(size=(120, 40)) as pilot:
            vm.set_target("app", "run", "s3://synthetic/logs/")
            await pilot.pause()
            ticker = asyncio.create_task(heartbeat())
            content = pilot.app.query_one("#logs-content", Log)
            try:
                await asyncio.sleep(0.05)
                await vm.load()
                # Painting runs in later refreshes and in Log's width worker; the
                # heartbeat must keep running through both.
                await wait_until(
                    lambda: (
                        content.line_count >= len(vm.lines)
                        and content.virtual_size.width > content.size.width
                    ),
                    what="loaded log painted at its full width",
                )
                await drain_workers(pilot.app)
            finally:
                finished.set()
                await ticker
            assert vm.state is LogsState.READY
            assert len(vm.lines) == (10 if wide_unicode else 5000)
            if wide_unicode:
                assert sum(len(line.encode("utf-8")) for line in vm.lines) > 7_500_000
            else:
                assert sum(map(len, vm.lines)) == 10_000_000
            assert content.line_count >= len(vm.lines)
            assert content.virtual_size.width > content.size.width
            if wide_unicode:
                assert "full lines retained for filtering" in content.lines[0]
                assert all("[display clipped]" in line for line in content.lines[1:])
                assert all(len(line) < 5000 for line in content.lines)
            else:
                assert content.lines == list(vm.lines)
            assert max(gaps) < 0.5, f"log paint blocked the event loop for {max(gaps):.3f}s"
    finally:
        await vm.shutdown()
        vm.dispose()


async def test_log_view_preserves_blank_lines_and_supports_keyboard_horizontal_scroll() -> None:
    vm, hub, _fake = _make_vm()
    vm._lines = ("[ERROR] " + "x" * 2000, "", "final line")
    vm._set_state(LogsState.READY)
    try:
        async with _PaneApp(vm, hub).run_test(size=(120, 40)) as pilot:
            await pilot.pause()
            await pilot.app.workers.wait_for_complete()
            pane = pilot.app.query_one(JobRunLogsPane)
            content = pane.query_one("#logs-content", Log)
            assert content.lines == list(vm.lines)
            assert content.virtual_size.width > content.size.width
            await focus_and_settle(pane)
            await pilot.press("ctrl+right")
            await pilot.pause()
            assert content.scroll_x > 0
            await pilot.press("ctrl+left")
            await pilot.pause()
            assert content.scroll_x == 0
    finally:
        await vm.shutdown()
        vm.dispose()


async def test_log_lines_show_control_sequences_as_escapes() -> None:
    """A log line with ESC or an 8-bit CSI reached the terminal as written.

    Textual's ``Log`` replaces only U+0000-U+0014, so a job could write a hyperlink,
    colour the screen or move the cursor with what it logged.
    """
    vm, hub, _fake = _make_vm()
    vm._lines = (f"[INFO]\t{DATA_CONTROL_SEQUENCES}", "plain line")
    vm._set_state(LogsState.READY)
    try:
        app = _PaneApp(vm, hub)
        async with app.run_test(size=(120, 40)):
            content = app.query_one("#logs-content", Log)
            await wait_until(
                lambda: content.line_count == 2 and content.region.height > 0,
                what="the log lines painted",
            )
            frame = terminal_frame(app)

            assert_no_data_control_sequences(frame)
            assert DATA_CONTROL_SEQUENCES_SHOWN in frame
            assert content.lines[1] == "plain line"
            assert vm.lines[0] == f"[INFO]\t{DATA_CONTROL_SEQUENCES}"
    finally:
        await vm.shutdown()
        vm.dispose()


async def _log_width_settled(app: App[None], content: Log) -> None:
    """Wait for Log's width worker and the scroll restore that the new width queues.

    The pane writes the lines and remembers the horizontal offset. The width worker
    then sets the virtual width, which queues a restore, and the restore queues the
    scroll itself, so two queued callbacks must run after the worker.
    """
    await drain_workers(app)
    await wait_for_queued_callbacks(content)
    await wait_for_queued_callbacks(content)


async def test_log_append_preserves_horizontal_scroll_after_width_worker() -> None:
    vm, hub, _fake = _make_vm()
    vm._lines = tuple("x" * 2000 for _ in range(200))
    vm._set_state(LogsState.READY)
    try:
        async with _PaneApp(vm, hub).run_test(size=(120, 40)) as pilot:
            pane = pilot.app.query_one(JobRunLogsPane)
            content = pane.query_one("#logs-content", Log)
            await wait_until(
                lambda: content.virtual_size.width > content.size.width,
                what="Log's width worker measured the long lines",
            )
            await _log_width_settled(pilot.app, content)
            assert content.scroll_offset == (0, 0)
            content.scroll_to(x=100, y=100, animate=False, force=True)
            await wait_until(lambda: content.scroll_offset == (100, 100), what="log scrolled")
            vm._lines = (*vm.lines, "appended")
            pane._on_vm_property_changed("lines")
            await wait_until(lambda: content.lines[-1:] == ["appended"], what="append painted")
            await _log_width_settled(pilot.app, content)
            assert content.scroll_offset == (100, 100)
    finally:
        await vm.shutdown()
        vm.dispose()


async def test_a_lost_body_refresh_is_queued_again_after_a_screen_change() -> None:
    """Textual drops a refresh queued on a dialog's screen when the dialog closes first.

    The pending flag then blocked every later refresh of the log body.
    """
    from textual.screen import ModalScreen

    vm, hub, _fake = _make_vm()
    async with _PaneApp(vm, hub).run_test() as pilot:
        pane = pilot.app.query_one(JobRunLogsPane)
        await wait_until(lambda: not pane._body_refresh_pending, what="first body refresh")
        pane._body_refresh_pending = True  # its queued callback was lost

        pilot.app.push_screen(ModalScreen[None]())
        pilot.app.pop_screen()

        await wait_until(lambda: not pane._body_refresh_pending, what="body refresh queued again")


async def test_a_log_file_chip_shows_control_sequences_in_its_key_as_escapes() -> None:
    """A chip label built from an S3 log key wrote the key's control characters as written.

    The attempt segment of the key comes from S3, so an escape sequence in it reached
    the terminal through the file selector.
    """
    vm, hub, _fake = _make_vm()
    key = f"logs/applications/a/jobs/r/attempts/{DATA_CONTROL_SEQUENCES}/SPARK_DRIVER/stdout.gz"
    log_file = LogFile(key, LogFileKind.DRIVER_STDOUT)
    vm._available_files = (log_file,)
    vm._current_file = log_file
    try:
        app = _PaneApp(vm, hub)
        async with app.run_test(size=(120, 24)):
            await wait_until(
                lambda: "DRIVER stdout" in terminal_frame(app), what="the log file chip painted"
            )
            frame = terminal_frame(app)

            assert_no_data_control_sequences(frame)
            assert DATA_CONTROL_SEQUENCES_SHOWN in frame
            assert vm.current_file is not None
            assert vm.current_file.key == key
    finally:
        await vm.shutdown()
        vm.dispose()


async def test_a_log_error_placeholder_shows_control_sequences_as_escapes() -> None:
    """The log body's error placeholder wrote the error text's control characters as written."""
    vm, hub, _fake = _make_vm()
    vm._error_text = f"read failed: {DATA_CONTROL_SEQUENCES}"
    vm._set_state(LogsState.ERROR)
    try:
        app = _PaneApp(vm, hub)
        async with app.run_test(size=(120, 24)):
            await wait_until(
                lambda: "read failed" in terminal_frame(app), what="the error placeholder painted"
            )
            frame = terminal_frame(app)

            assert_no_data_control_sequences(frame)
            assert DATA_CONTROL_SEQUENCES_SHOWN in frame
            assert vm.error_text == f"read failed: {DATA_CONTROL_SEQUENCES}"
    finally:
        await vm.shutdown()
        vm.dispose()


async def test_the_active_s3_log_file_chip_scrolls_into_view() -> None:
    """Choosing an S3 log file past the right edge left its chip out of view.

    Only the CloudWatch chips scrolled the active chip into view, so on a
    narrow pane the user could not see which S3 file was open.
    """
    from aws_tui.ui.widgets.emr_serverless.job_run_logs_pane import _LogFileChip

    vm, hub, _fake = _make_vm()
    files = [
        LogFile("logs/SPARK_DRIVER/stdout.gz", LogFileKind.DRIVER_STDOUT),
        LogFile("logs/SPARK_DRIVER/stderr.gz", LogFileKind.DRIVER_STDERR),
    ]
    for worker in range(1, 5):
        files.append(
            LogFile(f"logs/SPARK_EXECUTOR/{worker}/stdout.gz", LogFileKind.EXECUTOR_STDOUT)
        )
        files.append(
            LogFile(f"logs/SPARK_EXECUTOR/{worker}/stderr.gz", LogFileKind.EXECUTOR_STDERR)
        )
    vm._available_files = tuple(files)
    vm._current_file = files[0]
    try:
        app = _PaneApp(vm, hub)
        async with app.run_test(size=(50, 20)):
            pane = app.query_one(JobRunLogsPane)
            row = pane.query_one(".logs-chip-row")

            def active_chip_visible() -> bool:
                active = [chip for chip in row.query(_LogFileChip) if chip.has_class("-active")]
                return (
                    len(active) == 1
                    and active[0].key == files[-1].key
                    and active[0].region.width > 0
                    and row.region.contains_region(active[0].region)
                )

            await wait_until(lambda: row.region.width > 0, what="the chip row laid out")
            vm.select_log_file_key(files[-1].key)
            await wait_until(active_chip_visible, what="the active S3 log file chip in view")
    finally:
        await vm.shutdown()
        vm.dispose()
