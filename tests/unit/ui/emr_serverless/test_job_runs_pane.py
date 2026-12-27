"""JobRunsPane state-filter chip + key-binding tests.

Covers H5 of the Pass-1 test-review gaps. The pane maps digit keys
``1``-``5`` to ``JobRunState`` toggles via ``_KEY_TO_STATE`` and
flips the ``-active`` class on the matching chip. VM-level toggling
is already tested in ``test_job_runs_vm.py``; these tests pin the
WIDGET-level binding contract — pressing ``1`` actually reaches
``vm.toggle_state_filter(SUCCESS)`` and the chip class follows.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from datetime import datetime, timedelta, timezone

import pytest
from textual.app import App, ComposeResult
from textual.containers import VerticalScroll
from textual.widgets import Static
from vmx import NULL_DISPATCHER, Message, MessageHub

from aws_tui.demo.in_memory_emr import InMemoryEmr as _InMemoryEmr
from aws_tui.domain.emr_serverless import JobRunState, JobRunSummary
from aws_tui.ui.widgets.emr_serverless.job_runs_pane import JobRunsPane, _JobRunRow
from aws_tui.vm.emr_serverless.job_runs_vm import JobRunsVM
from aws_tui.vm.file_manager.pane_vm import PaneState
from tests.helpers import (
    DATA_CONTROL_SEQUENCES,
    DATA_CONTROL_SEQUENCES_SHOWN,
    assert_no_data_control_sequences,
    focus_and_settle,
    terminal_frame,
    wait_for_queued_callbacks,
    wait_until,
)

_dispose_later: list[Callable[[], None]] = []


@pytest.fixture(autouse=True)
def _dispose_built_vms() -> Iterator[None]:
    """Dispose each VM and hub that the helper built, newest first, after every test."""
    yield
    while _dispose_later:
        _dispose_later.pop()()


def _make_vm() -> tuple[JobRunsVM, MessageHub[Message], _InMemoryEmr]:
    fake = _InMemoryEmr()
    hub: MessageHub[Message] = MessageHub()
    vm = JobRunsVM(client=fake, hub=hub, dispatcher=NULL_DISPATCHER)
    vm.construct()
    _dispose_later.append(hub.dispose)
    _dispose_later.append(vm.dispose)
    return vm, hub, fake


class _PaneApp(App[None]):
    def __init__(self, vm: JobRunsVM, hub: MessageHub[Message]) -> None:
        super().__init__()
        self._vm = vm
        self._hub = hub

    def compose(self) -> ComposeResult:
        yield JobRunsPane(self._vm, id="pane")


# ── Key-binding contract: digit toggles state filter on / off ────────────────


async def test_pressing_1_toggles_success_off() -> None:
    """Default filter contains every state. Pressing ``1`` toggles
    SUCCESS OFF — the VM's ``state_filter`` no longer includes it."""
    vm, hub, _fake = _make_vm()
    async with _PaneApp(vm, hub).run_test() as pilot:
        await pilot.pause()
        pane = pilot.app.query_one(JobRunsPane)
        await focus_and_settle(pane)
        await wait_until(
            lambda: pane.has_focus,
            what="runs pane took focus before digit binding",
        )
        assert JobRunState.SUCCESS in vm.state_filter
        await pilot.press("1")
        await wait_until(
            lambda: JobRunState.SUCCESS not in vm.state_filter,
            what="digit 1 removed SUCCESS from the filter",
        )
        assert JobRunState.SUCCESS not in vm.state_filter


async def test_pressing_1_twice_toggles_success_back_on() -> None:
    """Toggle is symmetric: a second press of the same digit
    re-adds the state to the filter set."""
    vm, hub, _fake = _make_vm()
    async with _PaneApp(vm, hub).run_test() as pilot:
        await pilot.pause()
        pane = pilot.app.query_one(JobRunsPane)
        pane.focus()
        await pilot.pause()
        await pilot.press("1")
        await wait_until(
            lambda: JobRunState.SUCCESS not in vm.state_filter,
            what="first digit 1 removed SUCCESS",
        )
        assert JobRunState.SUCCESS not in vm.state_filter
        await pilot.press("1")
        await wait_until(
            lambda: JobRunState.SUCCESS in vm.state_filter,
            what="second digit 1 restored SUCCESS",
        )
        assert JobRunState.SUCCESS in vm.state_filter


async def test_pressing_2_toggles_running_off() -> None:
    """Smoke: a second digit binding still works (not just ``1``)."""
    vm, hub, _fake = _make_vm()
    async with _PaneApp(vm, hub).run_test() as pilot:
        await pilot.pause()
        pane = pilot.app.query_one(JobRunsPane)
        pane.focus()
        await pilot.pause()
        await pilot.press("2")
        await wait_until(
            lambda: JobRunState.RUNNING not in vm.state_filter,
            what="digit 2 removed RUNNING from the filter",
        )
        assert JobRunState.RUNNING not in vm.state_filter


# ── Chip class follows VM state ──────────────────────────────────────────────


async def test_chip_active_class_follows_filter_state() -> None:
    """The ``-active`` chip class mirrors which states are in the
    filter set: in the filter → active; toggled out → not active."""
    vm, hub, _fake = _make_vm()
    async with _PaneApp(vm, hub).run_test() as pilot:
        await pilot.pause()
        pane = pilot.app.query_one(JobRunsPane)
        success_chip = pane.query_one("#runs-chip-success", Static)
        # Default — all states in filter → SUCCESS chip is active.
        assert "-active" in success_chip.classes
        # Toggle SUCCESS off via the VM (skip key routing).
        vm.toggle_state_filter(JobRunState.SUCCESS)
        await wait_until(
            lambda: "-active" not in success_chip.classes,
            what="SUCCESS chip rendered inactive",
        )
        assert "-active" not in success_chip.classes
        # Toggle back on.
        vm.toggle_state_filter(JobRunState.SUCCESS)
        await wait_until(
            lambda: "-active" in success_chip.classes,
            what="SUCCESS chip rendered active",
        )
        assert "-active" in success_chip.classes


async def test_chip_row_renders_all_five_chips() -> None:
    """The chip row renders the five visible states from
    ``_KEY_TO_STATE`` — pin the contract so a refactor that
    accidentally drops a chip is caught."""
    vm, hub, _fake = _make_vm()
    async with _PaneApp(vm, hub).run_test() as pilot:
        await pilot.pause()
        pane = pilot.app.query_one(JobRunsPane)
        for state in (
            JobRunState.SUCCESS,
            JobRunState.RUNNING,
            JobRunState.PENDING,
            JobRunState.FAILED,
            JobRunState.CANCELLED,
        ):
            chips = pane.query(f"#runs-chip-{state.value.lower()}")
            assert len(chips) == 1, f"Expected exactly one chip for {state.value}; got {len(chips)}"


# ── Placeholder rendering: PROVIDER-error states beat empty-cache fallback ───
#
# Pass-2 H-1: prior branch order checked ``EMPTY or not runs`` before
# UNREACHABLE / AUTH_REQUIRED, so a pane in an error state with an
# empty cache (the typical post-error case) silently rendered
# ``(no runs)`` instead of the actionable placeholder. FORBIDDEN /
# ERROR were not handled at all. The fix mirrors
# ``JobRunDetailPane._refresh``'s ordering: error states FIRST, then
# LOADING, then EMPTY / empty-cache fallback.


def _placeholder_text(pane: JobRunsPane) -> str:
    body = pane.query_one("#runs-body", VerticalScroll)
    placeholders = body.query(".runs-placeholder")
    assert len(placeholders) == 1, f"Expected exactly one placeholder; got {len(placeholders)}"
    return str(placeholders[0].render())


async def test_unreachable_state_renders_endpoint_unreachable_placeholder() -> None:
    vm, hub, _fake = _make_vm()
    async with _PaneApp(vm, hub).run_test() as pilot:
        await pilot.pause()
        pane = pilot.app.query_one(JobRunsPane)
        vm._state = PaneState.UNREACHABLE  # type: ignore[attr-defined]
        vm._error_text = None  # type: ignore[attr-defined]
        await pane._refresh_rows()  # type: ignore[attr-defined]
        await pilot.pause()
        text = _placeholder_text(pane)
        assert "unreachable" in text
        assert "no runs" not in text


async def test_unreachable_uses_vm_error_text_when_set() -> None:
    vm, hub, _fake = _make_vm()
    async with _PaneApp(vm, hub).run_test() as pilot:
        await pilot.pause()
        pane = pilot.app.query_one(JobRunsPane)
        vm._state = PaneState.UNREACHABLE  # type: ignore[attr-defined]
        vm._error_text = "boom: dns lookup failed"  # type: ignore[attr-defined]
        await pane._refresh_rows()  # type: ignore[attr-defined]
        await pilot.pause()
        text = _placeholder_text(pane)
        assert "boom: dns lookup failed" in text


async def test_auth_required_state_renders_sso_login_placeholder() -> None:
    vm, hub, _fake = _make_vm()
    async with _PaneApp(vm, hub).run_test() as pilot:
        await pilot.pause()
        pane = pilot.app.query_one(JobRunsPane)
        vm._state = PaneState.AUTH_REQUIRED  # type: ignore[attr-defined]
        await pane._refresh_rows()  # type: ignore[attr-defined]
        await pilot.pause()
        text = _placeholder_text(pane)
        assert "authentication required" in text
        assert "no runs" not in text


async def test_forbidden_state_renders_permission_denied_placeholder() -> None:
    vm, hub, _fake = _make_vm()
    async with _PaneApp(vm, hub).run_test() as pilot:
        await pilot.pause()
        pane = pilot.app.query_one(JobRunsPane)
        vm._state = PaneState.FORBIDDEN  # type: ignore[attr-defined]
        vm._error_text = None  # type: ignore[attr-defined]
        await pane._refresh_rows()  # type: ignore[attr-defined]
        await pilot.pause()
        text = _placeholder_text(pane)
        assert "permission denied" in text
        assert "no runs" not in text


async def test_error_state_renders_generic_error_placeholder() -> None:
    vm, hub, _fake = _make_vm()
    async with _PaneApp(vm, hub).run_test() as pilot:
        await pilot.pause()
        pane = pilot.app.query_one(JobRunsPane)
        vm._state = PaneState.ERROR  # type: ignore[attr-defined]
        vm._error_text = None  # type: ignore[attr-defined]
        await pane._refresh_rows()  # type: ignore[attr-defined]
        await pilot.pause()
        text = _placeholder_text(pane)
        assert "error" in text
        assert "no runs" not in text


async def test_loading_state_renders_loading_placeholder() -> None:
    vm, hub, _fake = _make_vm()
    async with _PaneApp(vm, hub).run_test() as pilot:
        await pilot.pause()
        pane = pilot.app.query_one(JobRunsPane)
        vm._state = PaneState.LOADING  # type: ignore[attr-defined]
        await pane._refresh_rows()  # type: ignore[attr-defined]
        await pilot.pause()
        text = _placeholder_text(pane)
        assert "loading" in text


async def test_item_budget_is_visible_after_paging_stops(monkeypatch) -> None:
    from aws_tui.vm.emr_serverless import job_runs_vm

    monkeypatch.setattr(job_runs_vm, "_MAX_JOB_RUN_ITEMS", 2)
    vm, hub, fake = _make_vm()
    fake.add_application(app_id="a1", name="etl")
    fake.page_size = 1
    for index in range(3):
        fake.add_job_run(
            application_id="a1",
            job_run_id=f"r{index}",
            state=JobRunState.SUCCESS,
        )
    vm.set_application("a1")
    await vm.refresh()
    await vm.load_more()

    async with _PaneApp(vm, hub).run_test() as pilot:
        await pilot.pause()
        body = pilot.app.query_one("#runs-body", VerticalScroll)
        assert any("safety limit" in str(row.render()) for row in body.query(Static))


async def test_a_background_poll_keeps_the_rows_on_screen() -> None:
    """Each minute's poll set LOADING, and the pane replaced the visible rows with "loading…".

    The placeholder is for a listing with nothing to show. A poll over rows already on screen
    keeps them visible.
    """
    vm, hub, fake = _make_vm()
    fake.add_application(app_id="a1", name="etl")
    fake.add_job_run(application_id="a1", job_run_id="r0", state=JobRunState.SUCCESS)
    vm.set_application("a1")
    await vm.refresh()

    async with _PaneApp(vm, hub).run_test() as pilot:
        await pilot.pause()
        pane = pilot.app.query_one(JobRunsPane)
        assert vm.runs
        vm._state = PaneState.LOADING  # type: ignore[attr-defined]
        await pane._refresh_rows()  # type: ignore[attr-defined]
        await pilot.pause()
        body = pilot.app.query_one("#runs-body", VerticalScroll)
        assert len(body.query(".runs-row")) == len(vm.runs)
        assert not any("loading" in str(p.render()) for p in body.query(".runs-placeholder"))


async def test_a_job_run_name_with_control_sequences_shows_them_as_escapes() -> None:
    """ESC and 8-bit CSI in a job run name reached the terminal as written.

    EMR Serverless accepts any name that matches ``.*\\S.*``, so a submitter can
    put an escape sequence in it.
    """
    vm, hub, fake = _make_vm()
    fake.add_application(app_id="a1", name="etl")
    fake.add_job_run(application_id="a1", job_run_id="r0", name=DATA_CONTROL_SEQUENCES)
    vm.set_application("a1")
    await vm.refresh()

    app = _PaneApp(vm, hub)
    async with app.run_test(size=(120, 12)):
        await wait_until(
            lambda: any(cell.region.width > 0 for cell in app.query(".runs-cell-name")),
            what="the run row laid out",
        )
        frame = terminal_frame(app)

        assert_no_data_control_sequences(frame)
        assert DATA_CONTROL_SEQUENCES_SHOWN in frame
        assert [run.name for run in vm.runs] == [DATA_CONTROL_SEQUENCES]


@pytest.mark.parametrize(
    "state",
    [PaneState.UNREACHABLE, PaneState.FORBIDDEN, PaneState.ERROR],
    ids=["unreachable", "forbidden", "error"],
)
async def test_a_failed_read_shows_control_sequences_in_its_error_as_escapes(
    state: PaneState,
) -> None:
    """The error placeholder wrote the provider's error text to the terminal as written.

    The text can quote AWS data, such as a name, so an escape sequence in it could
    write a hyperlink or colour the screen.
    """
    vm, hub, _fake = _make_vm()
    app = _PaneApp(vm, hub)
    async with app.run_test(size=(120, 12)):
        pane = app.query_one(JobRunsPane)
        vm._state = state  # type: ignore[attr-defined]
        vm._error_text = f"read failed: {DATA_CONTROL_SEQUENCES}"  # type: ignore[attr-defined]
        await pane._refresh_rows()  # type: ignore[attr-defined]
        await wait_until(
            lambda: "read failed" in terminal_frame(app),
            what="the error placeholder painted",
        )
        frame = terminal_frame(app)

        assert_no_data_control_sequences(frame)
        assert DATA_CONTROL_SEQUENCES_SHOWN in frame
        assert vm.error_text == f"read failed: {DATA_CONTROL_SEQUENCES}"


def _body_texts(pane: JobRunsPane) -> list[str]:
    body = pane.query_one("#runs-body", VerticalScroll)
    return [str(child.render()) for child in body.children if isinstance(child, Static)]


async def test_a_filter_that_hides_every_loaded_run_keeps_load_more() -> None:
    """A filter that hid every loaded run showed "(no runs)" and dropped the Load more row.

    The next page can hold runs that match, and nothing said the filter hid the loaded ones.
    """
    vm, hub, fake = _make_vm()
    fake.add_application(app_id="a1", name="etl")
    fake.page_size = 1
    fake.add_job_run(application_id="a1", job_run_id="r-old", state=JobRunState.FAILED)
    fake.add_job_run(application_id="a1", job_run_id="r-new", state=JobRunState.SUCCESS)
    vm.set_application("a1")
    await vm.refresh()
    hidden = vm.runs[0].state
    vm.set_state_filter(frozenset(JobRunState) - {hidden})
    assert vm.runs == ()
    assert vm.has_more

    async with _PaneApp(vm, hub).run_test() as pilot:
        pane = pilot.app.query_one(JobRunsPane)
        await wait_until(lambda: len(_body_texts(pane)) == 2, what="the placeholder and Load more")

        texts = _body_texts(pane)
        assert texts[0] == "(no runs match the filter)"
        assert "Load more" in texts[1]


async def test_the_safety_limit_row_counts_the_runs_the_filter_hides(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The safety-limit row counted only the runs the filter showed, not the runs loaded."""
    from aws_tui.vm.emr_serverless import job_runs_vm

    monkeypatch.setattr(job_runs_vm, "_MAX_JOB_RUN_ITEMS", 2)
    vm, hub, fake = _make_vm()
    fake.add_application(app_id="a1", name="etl")
    fake.page_size = 1
    for index, state in enumerate((JobRunState.SUCCESS, JobRunState.FAILED, JobRunState.SUCCESS)):
        fake.add_job_run(application_id="a1", job_run_id=f"r{index}", state=state)
    vm.set_application("a1")
    await vm.refresh()
    await vm.load_more()
    assert vm.limit_reached
    loaded_states = {run.state for run in vm.runs}
    assert loaded_states == {JobRunState.SUCCESS, JobRunState.FAILED}
    vm.set_state_filter(frozenset({JobRunState.SUCCESS}))
    assert len(vm.runs) == 1

    async with _PaneApp(vm, hub).run_test() as pilot:
        pane = pilot.app.query_one(JobRunsPane)
        await wait_until(
            lambda: any("safety limit" in text for text in _body_texts(pane)),
            what="the safety-limit row",
        )

        assert "Showing first 2 runs · safety limit" in _body_texts(pane)


class _RecordingPaneApp(_PaneApp):
    def __init__(self, vm: JobRunsVM, hub: MessageHub[Message]) -> None:
        super().__init__(vm, hub)
        self.load_more_requests = 0

    def on_job_runs_pane_load_more_requested(self, _event: JobRunsPane.LoadMoreRequested) -> None:
        self.load_more_requests += 1


async def test_a_click_on_a_run_keeps_the_focus_on_the_pane_so_pgdn_loads_more() -> None:
    """A click focused the scroll body, so PgDn scrolled the list and never loaded a page."""
    vm, hub, fake = _make_vm()
    fake.add_application(app_id="a1", name="etl")
    fake.page_size = 30
    for index in range(31):
        fake.add_job_run(application_id="a1", job_run_id=f"r{index:02}", state=JobRunState.SUCCESS)
    vm.set_application("a1")
    await vm.refresh()
    assert vm.has_more

    app = _RecordingPaneApp(vm, hub)
    async with app.run_test(size=(80, 12)) as pilot:
        pane = app.query_one(JobRunsPane)
        await wait_until(
            lambda: (
                len(pane.query(_JobRunRow)) == 30
                and pane.query_one("#runs-body", VerticalScroll).max_scroll_y > 0
            ),
            what="a scrollable runs list",
        )
        await pilot.click(_JobRunRow)
        await wait_until(lambda: app.focused is not None, what="the click to place focus")

        assert app.focused is pane
        await pilot.press("pagedown")
        await wait_until(lambda: app.load_more_requests == 1, what="PgDn to request a page")


async def _settled_rows(pane: JobRunsPane) -> None:
    """Wait for the queued row refreshes and any refresh they started to finish."""
    await wait_for_queued_callbacks(pane)
    async with pane._rows_lock:  # type: ignore[attr-defined]
        pass
    await wait_for_queued_callbacks(pane)


async def test_a_poll_remounts_the_rows_only_when_what_they_show_changed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every poll removed and remounted the whole list two or three times, changed or not.

    With 1,000 runs each remount took more than a second and stalled the event loop.
    """
    vm, hub, fake = _make_vm()
    fake.add_application(app_id="a1", name="etl")
    for index in range(5):
        fake.add_job_run(
            application_id="a1",
            job_run_id=f"r{index}",
            state=JobRunState.RUNNING if index == 0 else JobRunState.SUCCESS,
        )
    vm.set_application("a1")
    await vm.refresh()

    async with _PaneApp(vm, hub).run_test() as pilot:
        pane = pilot.app.query_one(JobRunsPane)
        body = pane.query_one("#runs-body", VerticalScroll)
        await wait_until(lambda: len(pane.query(_JobRunRow)) == 5, what="the run rows mounted")
        await _settled_rows(pane)
        remounts = 0
        remove_children = body.remove_children

        def counting_remove_children(*args: object, **kwargs: object) -> object:
            nonlocal remounts
            remounts += 1
            return remove_children(*args, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(body, "remove_children", counting_remove_children)
        rows = tuple(pane.query(_JobRunRow))

        await vm.refresh()
        await _settled_rows(pane)

        assert remounts == 0
        assert tuple(pane.query(_JobRunRow)) == rows

        run = vm.runs[0]
        fake._set_run_state("a1", run.job_run_id, JobRunState.SUCCESS, advance_seconds=5)
        await vm.refresh()
        await _settled_rows(pane)

        assert remounts == 1
        assert [row.run_id for row in pane.query(_JobRunRow)] == [r.job_run_id for r in vm.runs]


async def test_a_lost_rows_refresh_is_queued_again_after_a_screen_change() -> None:
    """Textual drops a refresh queued on a dialog's screen when the dialog closes first.

    The pending flag that merges a poll's notifications would then block every
    later refresh of the runs list.
    """
    from textual.screen import ModalScreen

    vm, hub, _fake = _make_vm()
    async with _PaneApp(vm, hub).run_test() as pilot:
        pane = pilot.app.query_one(JobRunsPane)
        await wait_until(lambda: "(no runs)" in _body_texts(pane), what="first rows refresh")
        pane._rows_refresh_pending = True  # type: ignore[attr-defined]  # its callback was lost
        vm._state = PaneState.ERROR  # type: ignore[attr-defined]

        pilot.app.push_screen(ModalScreen[None]())
        pilot.app.pop_screen()

        await wait_until(
            lambda: not pane._rows_refresh_pending,  # type: ignore[attr-defined]
            what="rows refresh queued again",
        )
        await wait_until(lambda: "error" in _placeholder_text(pane), what="the error shown")


def test_a_run_row_shows_its_creation_time_in_utc() -> None:
    """The row's time is converted to UTC, the zone its column header names."""
    created = datetime(2026, 6, 25, 14, 0, tzinfo=timezone(timedelta(hours=2)))
    run = JobRunSummary(
        application_id="a1",
        job_run_id="r1",
        name="nightly",
        state=JobRunState.SUCCESS,
        created_at=created,
        updated_at=created,
    )

    row = _JobRunRow(run, run_id="r1")
    cells = [str(cell.render()) for cell in row.compose()]

    assert "2026-06-25 12:00" in cells


async def test_the_column_header_names_the_utc_zone() -> None:
    """The datetime column's header says the zone its values are shown in."""
    vm, hub, _fake = _make_vm()
    async with _PaneApp(vm, hub).run_test(size=(120, 30)) as pilot:
        await pilot.pause()
        header = pilot.app.query_one(JobRunsPane).query_one(
            ".runs-column-header .runs-cell-datetime"
        )

        assert str(header.render()) == "DATE & TIME UTC"
