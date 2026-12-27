"""Tests for ``JobRunDetailPane`` pure helpers + placeholder rendering.

Covers H3 (args/spark/multiline_kv) and H6 (placeholder text) of the
Pass-1 test-review gaps. The helpers fix a PR #80 user-reported bug
("Args were unreadable on a single line"); they are pure functions
with docstring examples so a refactor that silently changes the
output gets caught here even when the snapshot still passes.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from datetime import datetime, timedelta, timezone

import pytest
from textual.app import App, ComposeResult
from textual.containers import VerticalScroll
from textual.widgets import Static
from vmx import NULL_DISPATCHER, Message, MessageHub

from aws_tui.demo.in_memory_emr import InMemoryEmr
from aws_tui.domain.emr_serverless import JobRunDetail, JobRunState
from aws_tui.domain.filesystem import AuthRequiredError, ProviderError, ProviderUnreachableError
from aws_tui.ui.widgets.emr_serverless.job_run_detail_pane import (
    JobRunDetailPane,
    _multiline_kv,
    _pair_args,
    _split_spark_params,
)
from aws_tui.vm.emr_serverless.job_run_detail_vm import JobRunDetailVM
from aws_tui.vm.file_manager.pane_vm import PaneState
from tests.helpers import (
    DATA_CONTROL_SEQUENCES,
    DATA_CONTROL_SEQUENCES_SHOWN,
    assert_no_data_control_sequences,
    terminal_frame,
    wait_for_queued_callbacks,
    wait_until,
)

# ── _pair_args ────────────────────────────────────────────────────────────────


_dispose_later: list[Callable[[], None]] = []


@pytest.fixture(autouse=True)
def _dispose_built_vms() -> Iterator[None]:
    """Dispose each VM and hub that the helper built, newest first, after every test."""
    yield
    while _dispose_later:
        _dispose_later.pop()()


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        # Empty input → empty output.
        ([], []),
        # Single bare flag with no following value (end of list).
        (["--verbose"], ["--verbose"]),
        # --option value pair.
        (["--debug", "true"], ["--debug true"]),
        # --flag followed by --flag stays separate (no value).
        (["--verbose", "--debug"], ["--verbose", "--debug"]),
        # Mixed: flag, pair, pair.
        (
            ["--debug", "true", "--in", "s3://x", "--verbose", "--out", "s3://y"],
            ["--debug true", "--in s3://x", "--verbose", "--out s3://y"],
        ),
        # Positional (non-`--`) arg stays on its own line.
        (["positional"], ["positional"]),
        # Positional followed by --flag value still pairs the flag.
        (["pos", "--in", "x"], ["pos", "--in x"]),
    ],
)
def test_pair_args(args: list[str], expected: list[str]) -> None:
    assert _pair_args(args) == expected


# ── _split_spark_params ───────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        # Empty / None → empty list (so _multiline_kv falls back to "—").
        (None, []),
        ("", []),
        # Single --conf k=v pair.
        ("--conf spark.executor.memory=4g", ["--conf spark.executor.memory=4g"]),
        # Two --conf entries on one line.
        (
            "--conf spark.executor.instances=8 --conf spark.executor.memory=4g",
            [
                "--conf spark.executor.instances=8",
                "--conf spark.executor.memory=4g",
            ],
        ),
        # Mixed --conf and --other-option.
        (
            "--conf a=1 --class com.acme.Job",
            ["--conf a=1", "--class com.acme.Job"],
        ),
    ],
)
def test_split_spark_params(raw: str | None, expected: list[str]) -> None:
    assert _split_spark_params(raw) == expected


# ── _multiline_kv ─────────────────────────────────────────────────────────────


def test_multiline_kv_empty_collapses_to_single_em_dash_row() -> None:
    """When the value list is empty the helper falls back to a
    single ``key  —`` row so the detail pane stays visually balanced."""
    assert _multiline_kv("Args", []) == ["Args          —"]


def test_multiline_kv_single_value_emits_header_plus_one_indented_row() -> None:
    result = _multiline_kv("Args", ["--debug true"])
    assert len(result) == 2
    # Header is the bare 12-char-padded key.
    assert result[0] == "Args        "
    # Indent is 14 spaces (12-char key column + 2-space gap).
    assert result[1] == " " * 14 + "--debug true"


def test_multiline_kv_many_values_keeps_header_plus_one_row_each() -> None:
    values = ["--in s3://bucket/in", "--out s3://bucket/out", "--partitions 200"]
    result = _multiline_kv("Args", values)
    assert len(result) == 1 + len(values)
    assert result[0] == "Args        "
    indent = " " * 14
    for i, v in enumerate(values, start=1):
        assert result[i] == indent + v


def test_multiline_kv_long_key_still_pads_to_12() -> None:
    """The header is left-padded to 12 chars regardless of key length;
    the docstring example explicitly shows ``Args        `` (12 chars)."""
    result = _multiline_kv("X", ["v"])
    assert result[0] == "X" + " " * 11  # 1 + 11 = 12 total


# ── H6: placeholder rendering through the widget ──────────────────────────────


async def _render_placeholder(
    *, showing: str, selected: bool = False, error: ProviderError | None = None
) -> str:
    """Render the pane once it shows ``showing`` for the state the real VM entered.

    The pane repaints from the VM in a later refresh, so one pause is not a wait.
    """

    class _DetailClient(InMemoryEmr):
        async def get_job_run(self, application_id: str, job_run_id: str) -> JobRunDetail:
            assert (application_id, job_run_id) == ("a1", "r1")
            assert error is not None
            raise error

    fake = _DetailClient()
    hub: MessageHub[Message] = MessageHub()
    vm = JobRunDetailVM(client=fake, hub=hub, dispatcher=NULL_DISPATCHER)
    vm.construct()
    _dispose_later.append(hub.dispose)
    _dispose_later.append(vm.dispose)

    class _App(App[None]):
        def compose(self) -> ComposeResult:
            yield JobRunDetailPane(vm, id="pane")

    try:
        app = _App()
        async with app.run_test():
            if selected or error is not None:
                vm.set_target("a1", "r1")
            if error is not None:
                await vm.refresh()

            def rendered() -> str:
                return " | ".join(
                    str(s.render()) for s in app.query_one(JobRunDetailPane).query(Static)
                )

            await wait_until(lambda: showing in rendered(), what=f"detail pane shows {showing!r}")
            return rendered()
    finally:
        vm.dispose()
        fake.dispose()


async def test_no_run_selected_placeholder_rendered_when_detail_none() -> None:
    """Default state — no run selected — shows the ``(no run selected)``
    placeholder."""
    rendered = await _render_placeholder(showing="(no run selected)")
    assert "(no run selected)" in rendered


async def test_unreachable_placeholder_uses_vm_error_text_when_present() -> None:
    """The UNREACHABLE branch prefers the mapped provider text."""
    rendered = await _render_placeholder(
        error=ProviderUnreachableError("custom unreachable text"),
        showing="custom unreachable text",
    )
    assert "custom unreachable text" in rendered


async def test_unreachable_placeholder_falls_back_when_error_text_missing() -> None:
    """An unreachable provider without a message gets the default text."""
    rendered = await _render_placeholder(
        error=ProviderUnreachableError(""), showing="endpoint unreachable"
    )
    assert "endpoint unreachable" in rendered
    assert "press r to retry" in rendered


async def test_auth_required_placeholder_rendered() -> None:
    """``PaneState.AUTH_REQUIRED`` → ``authentication required — aws
    sso login`` placeholder so the user knows to re-auth."""
    rendered = await _render_placeholder(
        error=AuthRequiredError("credentials expired"), showing="authentication required"
    )
    assert "authentication required" in rendered
    assert "aws sso login" in rendered


async def test_loading_placeholder_rendered() -> None:
    """Selecting a target shows the loading placeholder before the first read."""
    rendered = await _render_placeholder(selected=True, showing="loading")
    assert "loading" in rendered


async def test_detail_rows_show_control_sequences_as_escapes() -> None:
    """A job-run field with ESC or an 8-bit CSI reached the terminal as written.

    A run name, entry point, argument or Spark parameter could write a hyperlink,
    colour the screen or move the cursor.
    """
    fake = InMemoryEmr()
    fake.add_application(app_id="a1", name="etl")
    fake.add_job_run(application_id="a1", job_run_id="r1", name=DATA_CONTROL_SEQUENCES)
    fake.add_job_run_detail(
        application_id="a1",
        job_run_id="r1",
        entry_point=DATA_CONTROL_SEQUENCES,
        entry_point_arguments=("--in", DATA_CONTROL_SEQUENCES),
        spark_submit_parameters=f"--conf k={DATA_CONTROL_SEQUENCES}",
    )
    hub: MessageHub[Message] = MessageHub()
    vm = JobRunDetailVM(client=fake, hub=hub, dispatcher=NULL_DISPATCHER)
    vm.construct()
    _dispose_later.append(hub.dispose)
    _dispose_later.append(fake.dispose)
    _dispose_later.append(vm.dispose)
    vm.set_target("a1", "r1")
    await vm.refresh()

    class _App(App[None]):
        def compose(self) -> ComposeResult:
            yield JobRunDetailPane(vm, id="pane")

    app = _App()
    async with app.run_test(size=(120, 30)):
        pane = app.query_one(JobRunDetailPane)
        await wait_until(
            lambda: (
                any("Spark" in str(s.render()) for s in pane.query(Static))
                and pane.query_one("#detail-body", VerticalScroll).region.height > 0
            ),
            what="the full detail painted",
        )
        frame = terminal_frame(app)

        assert_no_data_control_sequences(frame)
        assert frame.count(DATA_CONTROL_SEQUENCES_SHOWN) == 4


def test_the_detail_header_uses_the_runs_list_glyph_for_every_state() -> None:
    """SUBMITTED, SCHEDULED and QUEUED showed as '?' in the detail header."""
    from types import SimpleNamespace

    from aws_tui.domain.emr_serverless import JobRunState
    from aws_tui.ui.widgets.emr_serverless.job_run_detail_pane import _state_label
    from aws_tui.ui.widgets.emr_serverless.job_runs_pane import _STATE_GLYPH

    for state in JobRunState:
        label = _state_label(SimpleNamespace(state=state))  # type: ignore[arg-type]
        assert label == f"{_STATE_GLYPH[state]} {state.value}"


async def test_background_poll_keeps_the_full_detail_and_its_scroll_offset() -> None:
    """Each detail poll of a running job cut the pane to four rows and "loading…",
    and the scroll went back to the top."""
    entered, release = asyncio.Event(), asyncio.Event()

    class _PollClient(InMemoryEmr):
        hold = False

        async def get_job_run(self, application_id: str, job_run_id: str) -> JobRunDetail:
            if self.hold:
                entered.set()
                await release.wait()
            return await super().get_job_run(application_id, job_run_id)

    fake = _PollClient()
    fake.add_application(app_id="a1", name="etl")
    fake.add_job_run(application_id="a1", job_run_id="r1", state=JobRunState.RUNNING)
    fake.add_job_run_detail(
        application_id="a1",
        job_run_id="r1",
        entry_point_arguments=tuple(f"arg-{index:03}" for index in range(40)),
    )
    hub: MessageHub[Message] = MessageHub()
    vm = JobRunDetailVM(client=fake, hub=hub, dispatcher=NULL_DISPATCHER)
    vm.construct()
    _dispose_later.append(hub.dispose)
    _dispose_later.append(fake.dispose)
    _dispose_later.append(vm.dispose)
    vm.set_target("a1", "r1")
    await vm.refresh()

    class _App(App[None]):
        def compose(self) -> ComposeResult:
            yield JobRunDetailPane(vm, id="pane")

    app = _App()
    poll: asyncio.Task[None] | None = None
    try:
        async with app.run_test(size=(80, 20)) as pilot:
            pane = app.query_one(JobRunDetailPane)
            body = pane.query_one("#detail-body", VerticalScroll)

            def rendered() -> str:
                return " | ".join(str(s.render()) for s in pane.query(Static))

            await wait_until(
                lambda: "Duration" in rendered() and body.max_scroll_y > 10,
                what="overflowing detail laid out",
            )
            body.scroll_to(y=10, animate=False, immediate=True)
            await pilot.pause()
            assert body.scroll_y == 10

            fake.hold = True
            poll = asyncio.create_task(vm.refresh())
            await wait_until(entered.is_set, what="detail poll in flight")
            assert vm.state is PaneState.LOADING
            assert vm.detail is not None
            await wait_for_queued_callbacks(pane)
            await pilot.pause()

            shown = rendered()
            for key in ("Duration", "IAM", "Entry point", "Args", "Spark", "arg-039"):
                assert key in shown, key
            assert "loading" not in shown
            assert body.scroll_y == 10

            release.set()
            await poll
            await wait_for_queued_callbacks(pane)
            await pilot.pause()
            assert vm.state is PaneState.IDLE
            assert "Duration" in rendered()
            assert body.scroll_y == 10
    finally:
        release.set()
        if poll is not None:
            await asyncio.gather(poll, return_exceptions=True)


async def test_pending_run_labels_its_creation_time_as_submitted() -> None:
    """A run that has not started has no start time, so its creation time is ``Submitted``.

    The creation time is given at +02:00 and shown in UTC with its zone named.
    """
    fake = InMemoryEmr()
    fake.add_application(app_id="a1", name="etl")
    fake.add_job_run(
        application_id="a1",
        job_run_id="r1",
        name="nightly",
        state=JobRunState.PENDING,
        created_at=datetime(2026, 6, 25, 14, 0, tzinfo=timezone(timedelta(hours=2))),
    )
    fake.add_job_run_detail(application_id="a1", job_run_id="r1")
    hub: MessageHub[Message] = MessageHub()
    vm = JobRunDetailVM(client=fake, hub=hub, dispatcher=NULL_DISPATCHER)
    vm.construct()
    _dispose_later.append(hub.dispose)
    _dispose_later.append(fake.dispose)
    _dispose_later.append(vm.dispose)
    vm.set_target("a1", "r1")
    await vm.refresh()

    class _App(App[None]):
        def compose(self) -> ComposeResult:
            yield JobRunDetailPane(vm, id="pane")

    app = _App()
    async with app.run_test(size=(120, 30)):
        pane = app.query_one(JobRunDetailPane)

        def rows() -> list[str]:
            return [str(s.render()) for s in pane.query(Static)]

        await wait_until(
            lambda: any(row.startswith("Submitted") for row in rows()),
            what="the Submitted row painted",
        )
        shown = rows()

    assert any(row.startswith("Submitted") and "2026-06-25 12:00:00 UTC" in row for row in shown)
    assert not any("Started" in row for row in shown)
