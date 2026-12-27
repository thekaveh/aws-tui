from __future__ import annotations

import asyncio
import gc
from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import ClassVar

import pytest
from rich.text import Text
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.coordinate import Coordinate
from textual.errors import NoWidget
from textual.widgets import Button, DataTable, Static
from textual.worker import NoActiveWorker, Worker, get_current_worker
from vmx import NULL_DISPATCHER, Message, MessageHub

from aws_tui.domain.data_catalog import TableFormat
from aws_tui.domain.iceberg import IcebergDataFile
from aws_tui.infra.connection_resolver import Connection
from aws_tui.infra.duckdb import DuckDbOutcome, DuckDbPort, InMemoryDuckDb
from aws_tui.ui.widgets.glue.iceberg_view import GlueIcebergView
from aws_tui.ui.widgets.glue.page import GluePage
from aws_tui.vm.chrome.focus_coordinator_vm import FocusCoordinatorVM, FocusSlot
from aws_tui.vm.file_manager.pane_vm import PaneState
from aws_tui.vm.glue.page_vm import GluePageVM
from tests.helpers import (
    DATA_CONTROL_SEQUENCES,
    DATA_CONTROL_SEQUENCES_SHOWN,
    EVENT_TIMEOUT_SECONDS,
    assert_no_data_control_sequences,
    drain_workers,
    focus_and_settle,
    terminal_frame,
    wait_for_queued_callbacks,
    wait_until,
)
from tests.unit.vm.glue._fake_glue import InMemoryGlue
from tests.unit.vm.glue.test_iceberg_vm import ICEBERG_REF, OTHER_REF, RecordingInspector


def _build_vm(
    *,
    iceberg: bool = True,
    profile: str | None = "dev",
    duckdb_port: DuckDbPort | None = None,
) -> tuple[GluePageVM, RecordingInspector]:
    fake = InMemoryGlue()
    table = fake.add_table("analytics", "events")
    if iceberg:
        fake.table_details[table.ref] = replace(
            fake.table_details[table.ref],
            table_format=TableFormat.ICEBERG,
        )
    inspector = RecordingInspector()
    hub: MessageHub[Message] = MessageHub()
    vm = GluePageVM(
        client=fake,
        iceberg_inspector=inspector,
        connection=Connection(
            name="dev",
            kind="aws",
            region="us-east-1",
            source="test",
            profile=profile,
        ),
        hub=hub,
        dispatcher=NULL_DISPATCHER,
        # Never a real engine in a unit test: the widget tests that click the
        # Peek tab inject rows through this double.
        duckdb_port=duckdb_port or InMemoryDuckDb(),
    )
    vm.construct()
    return vm, inspector


async def _click(pilot: object, selector: str) -> None:
    """Click ``selector`` once the view shows it there, and fail if the click misses.

    The view shows, enables and moves its controls from the view model in a later
    refresh. A click sent before that lands on whatever is at that point, and
    ``Pilot.click`` reports a miss only through its return value.
    """
    app = pilot.app  # type: ignore[attr-defined]
    widget = app.query_one(selector)

    def clickable() -> bool:
        if widget.disabled or not widget.region.area:
            return False
        try:
            return app.get_widget_at(*widget.region.offset)[0] is widget
        except NoWidget:
            return False

    what = f"{selector} is shown where a click reaches it"
    await wait_until(clickable, what=what)
    # The screen runs its queued callbacks only after it has applied a pending
    # layout, so after this the position is the one the click will hit.
    await wait_for_queued_callbacks(app.screen)
    await wait_until(clickable, what=what)
    assert await pilot.click(selector)  # type: ignore[attr-defined]


async def _snapshots_selectable(pilot: object, vm: GluePageVM) -> DataTable:
    """Wait until the Snaps table shows the loaded snapshots and follows its cursor.

    The view selects a snapshot from the table's row highlight. It drops the
    highlight while the table or the view model lacks that row, and until a
    refresh re-arms highlights in a later callback. A refresh still queued moves
    the cursor back to the selected snapshot. A cursor moved before all of that
    has settled selects nothing, however long the test waits.
    """
    view = pilot.app.query_one(GlueIcebergView)  # type: ignore[attr-defined]
    table = view.query_one("#glue-iceberg-table", DataTable)
    await wait_until(
        lambda: (
            vm.catalog.iceberg.active_view == "snapshots"
            and len(vm.catalog.iceberg.snapshots) > 1
            and table.row_count == len(vm.catalog.iceberg.snapshots)
            and not view._refresh_pending
            and not view._suppress_highlight
        ),
        what="the Snaps table shows the snapshot rows and follows its cursor",
    )
    return table


class _GlueIcebergApp(App[None]):
    BINDINGS: ClassVar[list[Binding]] = [
        Binding("enter", "activate_enter", "", show=False, priority=True),
        Binding("space", "activate_space", "", show=False, priority=True),
    ]

    def __init__(
        self,
        vm: GluePageVM,
        *,
        dispatcher: Callable[[str], Awaitable[None] | None] | None = None,
    ) -> None:
        super().__init__()
        self._vm = vm
        self._dispatcher = dispatcher
        self.action_ids: list[str] = []
        self.focus_coordinator = FocusCoordinatorVM(
            hub=vm.hub,
            dispatcher=NULL_DISPATCHER,
        )
        self.focus_coordinator.construct()

    def compose(self) -> ComposeResult:
        yield GluePage(
            self._vm,
            hub=self._vm.hub,
            focus_coordinator=self.focus_coordinator,
        )

    def on_unmount(self) -> None:
        self.focus_coordinator.dispose()

    def action_activate_enter(self) -> None:
        self.query_one(GluePage).activate_focused(space=False)

    def action_activate_space(self) -> None:
        self.query_one(GluePage).activate_focused(space=True)

    def action_dispatch(self, action_id: str) -> Awaitable[None] | None:
        self.action_ids.append(action_id)
        if self._dispatcher is not None:
            return self._dispatcher(action_id)
        return None


async def _peek_repainted(pilot: object, vm: GluePageVM) -> None:
    """Wait for the Peek pane to repaint what the view model already holds.

    The view model settling and the widget repainting are two different events:
    `_refresh` is scheduled, so waiting on `preview.state` and then pausing once
    asserts against whichever the scheduler happened to reach first. That is how
    the footer assertion read "0 rows" against a fully loaded pane on the Windows
    runners while passing on every other platform.
    """
    preview = vm.catalog.iceberg.preview
    table = pilot.app.query_one("#glue-iceberg-table", DataTable)  # type: ignore[attr-defined]
    expected = len(preview.rows)
    await wait_until(
        lambda: table.row_count == len(preview.rows),
        what=f"the Peek table to repaint {expected} rows",
    )


@pytest.mark.asyncio
async def test_iceberg_metadata_region_is_hidden_for_non_iceberg_table() -> None:
    vm, _inspector = _build_vm(iceberg=False)
    await vm.setup()

    async with _GlueIcebergApp(vm).run_test() as pilot:
        await wait_until(
            lambda: not pilot.app.query_one(GlueIcebergView).display,
            what="non-Iceberg metadata region rendered hidden",
        )

        assert not vm.catalog.iceberg.available
        assert not pilot.app.query_one(GlueIcebergView).display


def test_iceberg_view_coalesces_property_bursts_into_one_refresh() -> None:
    vm, _inspector = _build_vm()
    view = GlueIcebergView(vm.catalog.iceberg)
    scheduled: list[Callable[[], None]] = []
    refreshes: list[None] = []
    view.call_after_refresh = scheduled.append  # type: ignore[method-assign]
    view._refresh = lambda: refreshes.append(None)  # type: ignore[method-assign]

    view._on_vm_changed("items")
    view._on_vm_changed("state")
    view._on_vm_changed("has_more")

    assert len(scheduled) == 1
    scheduled[0]()
    assert refreshes == [None]

    view._on_vm_changed("selected_snapshot_id")
    assert len(scheduled) == 2


@pytest.mark.asyncio
async def test_iceberg_view_composes_compact_tabs_table_and_time_travel_control() -> None:
    vm, inspector = _build_vm()
    await vm.setup()

    async with _GlueIcebergApp(vm).run_test(size=(140, 42)) as pilot:
        await pilot.pause()
        iceberg = pilot.app.query_one(GlueIcebergView)

        assert iceberg.display
        # Six metadata tabs plus Peek, present because this fixture's table
        # has an S3 location and the connection carries a profile.
        assert len(list(iceberg.query(".glue-iceberg-tab"))) == 7
        assert iceberg.query_one("#glue-iceberg-table", DataTable)
        assert iceberg.query_one("#glue-iceberg-time-travel", Button).disabled
        assert inspector.calls == []


@pytest.mark.asyncio
async def test_selecting_snapshot_tab_loads_rows_and_enables_time_travel() -> None:
    vm, inspector = _build_vm()
    await vm.setup()

    async with _GlueIcebergApp(vm).run_test(size=(140, 42)) as pilot:
        await _click(pilot, "#glue-iceberg-tab-snapshots")
        table = pilot.app.query_one("#glue-iceberg-table", DataTable)
        await wait_until(lambda: table.row_count == 3, what="the snapshot rows painted")

        assert inspector.calls == [("snapshots", vm.catalog.table_detail.summary.ref)]

        await focus_and_settle(table)
        await wait_until(
            lambda: (
                vm.catalog.iceberg.active_view == "snapshots"
                and len(vm.catalog.iceberg.snapshots) > 1
            ),
            what="the view model holds the snapshot rows",
        )
        table.move_cursor(row=0)
        # Row 0 is already the default selection here, so a stale read would
        # pass for the wrong reason. Wait for the cursor and assert the
        # selection the highlight produced.
        await wait_until(
            lambda: table.cursor_row == 0,
            what="the cursor settled on row 0",
        )
        await wait_until(
            lambda: (
                vm.catalog.iceberg.selected_snapshot_id == 43
                and not pilot.app.query_one("#glue-iceberg-time-travel", Button).disabled
            ),
            what="snapshot highlight selected 43 and enabled time travel",
        )

        assert vm.catalog.iceberg.selected_snapshot_id == 43
        assert not pilot.app.query_one("#glue-iceberg-time-travel", Button).disabled


@pytest.mark.asyncio
async def test_time_travel_button_dispatches_the_registry_action_once() -> None:
    vm, _inspector = _build_vm()
    await vm.setup()

    async with _GlueIcebergApp(vm).run_test(size=(140, 42)) as pilot:
        await _click(pilot, "#glue-iceberg-tab-snapshots")
        await pilot.pause()

        await _click(pilot, "#glue-iceberg-time-travel")
        await wait_until(
            lambda: pilot.app.action_ids == ["glue.time_travel_in_athena"],
            what="time-travel button dispatched its registry action",
        )

        assert pilot.app.action_ids == ["glue.time_travel_in_athena"]


@pytest.mark.asyncio
async def test_time_travel_async_dispatch_is_created_and_completed_by_its_worker(
    recwarn: pytest.WarningsRecorder,
) -> None:
    vm, _inspector = _build_vm()
    await vm.setup()
    started = asyncio.Event()
    release = asyncio.Event()
    created_by: list[Worker[object] | None] = []
    completed: list[str] = []

    def dispatch(action_id: str) -> Awaitable[None]:
        try:
            created_by.append(get_current_worker())
        except NoActiveWorker:
            created_by.append(None)

        async def complete() -> None:
            started.set()
            await release.wait()
            completed.append(action_id)

        return complete()

    async with _GlueIcebergApp(vm, dispatcher=dispatch).run_test(size=(140, 42)) as pilot:
        await _click(pilot, "#glue-iceberg-tab-snapshots")
        await pilot.pause()
        await _click(pilot, "#glue-iceberg-time-travel")
        await asyncio.wait_for(started.wait(), timeout=EVENT_TIMEOUT_SECONDS)

        release.set()
        await pilot.app.workers.wait_for_complete()

        assert pilot.app.action_ids == ["glue.time_travel_in_athena"]
        assert len(created_by) == 1
        assert created_by[0] is not None
        assert completed == ["glue.time_travel_in_athena"]

    gc.collect()
    assert not [
        warning
        for warning in recwarn
        if issubclass(warning.category, RuntimeWarning)
        and "was never awaited" in str(warning.message)
    ]


@pytest.mark.asyncio
async def test_replaced_time_travel_async_dispatch_cancels_only_the_superseded_worker(
    recwarn: pytest.WarningsRecorder,
) -> None:
    vm, _inspector = _build_vm()
    await vm.setup()
    first_started = asyncio.Event()
    first_cancelled = asyncio.Event()
    second_started = asyncio.Event()
    release_second = asyncio.Event()
    created_by: list[Worker[object] | None] = []
    completed: list[str] = []
    calls = 0

    def dispatch(action_id: str) -> Awaitable[None]:
        nonlocal calls
        calls += 1
        try:
            created_by.append(get_current_worker())
        except NoActiveWorker:
            created_by.append(None)
        current_call = calls

        async def complete() -> None:
            if current_call == 1:
                first_started.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    first_cancelled.set()
                    raise
            else:
                second_started.set()
                await release_second.wait()
                completed.append(action_id)

        return complete()

    async with _GlueIcebergApp(vm, dispatcher=dispatch).run_test(size=(140, 42)) as pilot:
        await _click(pilot, "#glue-iceberg-tab-snapshots")
        await pilot.pause()
        view = pilot.app.query_one(GlueIcebergView)
        view._time_travel_selected()
        await asyncio.wait_for(first_started.wait(), timeout=EVENT_TIMEOUT_SECONDS)

        view._time_travel_selected()
        await asyncio.wait_for(first_cancelled.wait(), timeout=EVENT_TIMEOUT_SECONDS)
        await asyncio.wait_for(second_started.wait(), timeout=EVENT_TIMEOUT_SECONDS)

        release_second.set()
        await wait_until(
            lambda: completed == ["glue.time_travel_in_athena"],
            what="the second handoff completed",
        )
        # Second handoff completion is already awaited; drain callbacks to detect extra dispatch or coroutine warnings.
        await pilot.pause()

        assert pilot.app.action_ids == [
            "glue.time_travel_in_athena",
            "glue.time_travel_in_athena",
        ]
        assert len(created_by) == 2
        assert all(worker is not None for worker in created_by)
        assert completed == ["glue.time_travel_in_athena"]

    gc.collect()
    assert not [
        warning
        for warning in recwarn
        if issubclass(warning.category, RuntimeWarning)
        and "was never awaited" in str(warning.message)
    ]


@pytest.mark.asyncio
async def test_switching_metadata_tabs_preserves_loaded_pane_and_focus_targets() -> None:
    vm, inspector = _build_vm()
    await vm.setup()

    async with _GlueIcebergApp(vm).run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        await _click(pilot, "#glue-iceberg-tab-refs")
        await pilot.pause()
        await _click(pilot, "#glue-iceberg-tab-files")
        await pilot.pause()
        await _click(pilot, "#glue-iceberg-tab-refs")
        await pilot.pause()
        await _click(pilot, "#glue-iceberg-tab-snapshots")
        await wait_until(
            lambda: (
                [call[0] for call in inspector.calls] == ["refs", "files", "snapshots"]
                and not pilot.app.query_one("#glue-iceberg-time-travel", Button).disabled
            ),
            what="snapshot tab loaded after cached metadata tabs and enabled time travel",
        )

        assert [call[0] for call in inspector.calls] == ["refs", "files", "snapshots"]
        iceberg = pilot.app.query_one(GlueIcebergView)
        focus_ids = {
            widget.id
            for widget in pilot.app.screen.focus_chain
            if iceberg in widget.ancestors_with_self
        }
        assert "glue-iceberg-table" in focus_ids
        assert "glue-iceberg-time-travel" in focus_ids
        assert {
            "glue-iceberg-tab-snapshots",
            "glue-iceberg-tab-history",
            "glue-iceberg-tab-manifests",
            "glue-iceberg-tab-files",
            "glue-iceberg-tab-partitions",
            "glue-iceberg-tab-refs",
        }.issubset(focus_ids)


@pytest.mark.asyncio
async def test_enabled_iceberg_surface_is_in_the_glue_typed_focus_ring() -> None:
    vm, _inspector = _build_vm()
    vm.catalog.iceberg._page_size = 1  # type: ignore[attr-defined]
    await vm.setup()

    async with _GlueIcebergApp(vm).run_test(size=(100, 30)) as pilot:
        await _click(pilot, "#glue-iceberg-tab-snapshots")
        page = pilot.app.query_one(GluePage)
        expected = {
            "glue-iceberg-tab-snapshots",
            "glue-iceberg-tab-history",
            "glue-iceberg-tab-manifests",
            "glue-iceberg-tab-files",
            "glue-iceberg-tab-partitions",
            "glue-iceberg-tab-refs",
            "glue-iceberg-table",
            "glue-iceberg-more",
            "glue-iceberg-time-travel",
        }
        # The pager and time travel are enabled by the refresh after the load.
        await wait_until(
            lambda: (
                expected.issubset({widget.id for _slot, widget in page._focus_targets()})
                and pilot.app.focus_coordinator.focused_slot is FocusSlot.GLUE_ICEBERG_SNAPSHOTS
            ),
            what="the loaded snapshot surface joined the Glue focus ring",
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["enter", "space"])
async def test_enter_and_space_activate_focused_iceberg_tab(key: str) -> None:
    vm, inspector = _build_vm()
    await vm.setup()

    async with _GlueIcebergApp(vm).run_test(size=(100, 30)) as pilot:
        tab = pilot.app.query_one("#glue-iceberg-tab-history")
        await focus_and_settle(tab)
        await pilot.press(key)
        await wait_until(
            lambda: len(inspector.calls) == 1,
            what="the history tab issued its inspector call",
        )

        assert vm.catalog.iceberg.active_view == "history"
        assert inspector.calls == [("history", vm.catalog.table_detail.summary.ref)]


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["enter", "space"])
@pytest.mark.parametrize("delayed_focus", [False, True], ids=["normal", "delayed-focus"])
async def test_enter_and_space_press_all_enabled_iceberg_buttons(
    key: str, delayed_focus: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    deferred_focus = GluePage._deferred_maybe_focus_active
    held_focus: list[tuple[GluePage, FocusSlot]] = []

    def hold_snapshot_focus(page: GluePage, reference: FocusSlot | None = None) -> None:
        if reference is FocusSlot.GLUE_ICEBERG_SNAPSHOTS:
            held_focus.append((page, reference))
            return
        deferred_focus(page, reference)

    if delayed_focus:
        monkeypatch.setattr(GluePage, "_deferred_maybe_focus_active", hold_snapshot_focus)
    vm, inspector = _build_vm()
    vm.catalog.iceberg._page_size = 1  # type: ignore[attr-defined]
    inspector.errors["snapshots"] = PermissionError("denied")
    await vm.setup()
    async with _GlueIcebergApp(vm).run_test(size=(100, 30)) as pilot:
        snapshot_tab = pilot.app.query_one("#glue-iceberg-tab-snapshots")
        await focus_and_settle(snapshot_tab)
        await pilot.press(key)
        await wait_until(
            lambda: vm.catalog.iceberg.error_text is not None,
            what="the denied snapshot load surfaced an error",
        )
        await pilot.pause()

        inspector.errors.pop("snapshots")
        retry = pilot.app.query_one("#glue-iceberg-retry", Button)
        assert not retry.disabled
        await focus_and_settle(retry, require_focusable=True)
        await pilot.press(key)
        await wait_until(
            lambda: len(vm.catalog.iceberg.snapshots) == 1,
            what="the retry loaded the first snapshot page",
        )
        await wait_until(
            lambda: not pilot.app.query_one("#glue-iceberg-more", Button).disabled,
            what="retried snapshots rendered an enabled pager",
        )
        assert len(vm.catalog.iceberg.snapshots) == 1

        more = pilot.app.query_one("#glue-iceberg-more", Button)
        assert not more.disabled
        await focus_and_settle(more, require_focusable=True)
        if delayed_focus:
            # Release real callbacks queued by the earlier snapshot load only
            # after the user has moved from Retry to the enabled pager.
            assert held_focus
            for page, reference in held_focus:
                pilot.app.screen.call_after_refresh(deferred_focus, page, reference)
            await pilot.pause()
        await pilot.press(key)
        await wait_until(
            lambda: len(vm.catalog.iceberg.snapshots) == 2,
            what="the pager loaded the second snapshot page",
        )
        await wait_until(
            lambda: not pilot.app.query_one("#glue-iceberg-time-travel", Button).disabled,
            what="paged snapshots rendered time travel enabled",
        )
        assert len(vm.catalog.iceberg.snapshots) == 2

        time_travel = pilot.app.query_one("#glue-iceberg-time-travel", Button)
        assert not time_travel.disabled
        await focus_and_settle(time_travel, require_focusable=True)
        await pilot.press(key)
        await wait_until(
            lambda: pilot.app.action_ids == ["glue.time_travel_in_athena"],
            what="keyboard time travel dispatched its registry action",
        )
        assert pilot.app.action_ids == ["glue.time_travel_in_athena"]


@pytest.mark.asyncio
async def test_glue_page_does_not_swallow_unhandled_iceberg_descendants() -> None:
    vm, _inspector = _build_vm()
    await vm.setup()

    async with _GlueIcebergApp(vm).run_test(size=(100, 30)) as pilot:
        await _click(pilot, "#glue-iceberg-tab-snapshots")
        await pilot.pause()
        table = pilot.app.query_one("#glue-iceberg-table", DataTable)
        await focus_and_settle(table)
        # Assert the precondition rather than assume it: without focus on the
        # table, ``activate_focused`` returns False for the wrong reason and the
        # test passes while proving nothing.
        page = pilot.app.query_one(GluePage)

        assert page.activate_focused(space=False) is False
        assert page.activate_focused(space=True) is False


@pytest.mark.asyncio
async def test_page_activation_readiness_uses_enabled_iceberg_targets_without_dispatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    vm, _inspector = _build_vm()
    await vm.setup()
    async with _GlueIcebergApp(vm).run_test(size=(100, 30)) as pilot:
        await _click(pilot, "#glue-iceberg-tab-snapshots")
        page = pilot.app.query_one(GluePage)
        iceberg = page.query_one(GlueIcebergView)
        tab = iceberg.query_one("#glue-iceberg-tab-history")
        button = iceberg.query_one("#glue-iceberg-time-travel", Button)
        table = iceberg.query_one("#glue-iceberg-table", DataTable)
        await wait_until(lambda: table.row_count > 0, what="the snapshot rows painted")
        calls = []
        monkeypatch.setattr(tab, "action_select", lambda: calls.append("tab"))
        monkeypatch.setattr(button, "press", lambda: calls.append("button"))
        assert page.can_activate_focused(tab)
        button.disabled = False
        assert page.can_activate_focused(button)
        button.disabled = True
        assert not page.can_activate_focused(button)
        assert table.row_count > 0
        assert not page.can_activate_focused(table)
        assert not page.can_activate_focused(Static())
        assert not page.can_activate_focused(None)
        assert calls == []


@pytest.mark.asyncio
async def test_switching_from_snapshots_disables_time_travel_control() -> None:
    vm, _inspector = _build_vm()
    await vm.setup()

    async with _GlueIcebergApp(vm).run_test(size=(100, 30)) as pilot:
        button = pilot.app.query_one("#glue-iceberg-time-travel", Button)
        assert button.disabled
        await _click(pilot, "#glue-iceberg-tab-snapshots")
        await wait_until(lambda: not button.disabled, what="snapshot load enabled time travel")

        await _click(pilot, "#glue-iceberg-tab-history")
        await wait_until(
            lambda: (
                vm.catalog.iceberg.active_view == "history"
                and vm.catalog.iceberg.selected_snapshot_id is None
                and button.disabled
            ),
            what="history tab cleared snapshot selection and disabled time travel",
        )

        assert vm.catalog.iceberg.selected_snapshot_id is None
        assert not vm.catalog.iceberg.can_time_travel_in_athena
        assert button.disabled


@pytest.mark.asyncio
async def test_older_snapshot_selection_survives_refresh_and_drives_time_travel() -> None:
    vm, _inspector = _build_vm()
    await vm.setup()
    notifications: list[str] = []
    selection_subscription = vm.catalog.iceberg.on_property_changed.subscribe(
        on_next=lambda name: notifications.append(name)
    )

    async with _GlueIcebergApp(vm).run_test(size=(100, 30)) as pilot:
        await _click(pilot, "#glue-iceberg-tab-snapshots")
        await pilot.pause()
        iceberg = pilot.app.query_one(GlueIcebergView)
        table = iceberg.query_one("#glue-iceberg-table", DataTable)

        # `on_data_table_row_highlighted` DROPS the event when
        # `vm.active_view != "snapshots"` or `cursor_row >= len(vm.snapshots)`
        # (iceberg_view.py:226-234), and the snapshots load through a lifecycle
        # worker started by the tab click. So moving the cursor before the view
        # model holds the rows fires a highlight that is silently discarded --
        # the selection then never changes, no matter how long anything waits.
        # That is what failed on windows-latest as `assert 43 == 42`, and what
        # made a 15s wait for the selection time out rather than settle.
        # The table itself must show those rows and take highlights again, too.
        await _snapshots_selectable(pilot, vm)

        table.move_cursor(row=1)
        # The cursor moves synchronously; the view model is updated from the
        # `RowHighlighted` event, so the selection still reads the row-0
        # snapshot (43) on the line after the move.
        await wait_until(
            lambda: vm.catalog.iceberg.selected_snapshot_id == 42,
            what="the row-1 highlight reached the view model",
        )
        assert vm.catalog.iceberg.selected_snapshot_id == 42
        selection_notifications = notifications.count("selected_snapshot_id")

        iceberg._refresh()
        # `_refresh` re-arms `_enable_highlight` through `call_after_refresh`, so
        # the deferred callback lands a frame after the refresh itself, and a
        # highlight the table posts reaches the view through the table's queue.
        # Wait for both, so an extra highlight notification would be counted.
        await wait_for_queued_callbacks(table)
        await wait_for_queued_callbacks(iceberg)
        assert not iceberg._suppress_highlight

        await wait_until(lambda: table.cursor_row == 1, what="cursor settled on row 1")
        assert vm.catalog.iceberg.selected_snapshot_id == 42
        assert notifications.count("selected_snapshot_id") == selection_notifications
        assert pilot.app.action_ids == []
        await _click(pilot, "#glue-iceberg-time-travel")
        # The button handler dispatches through `run_worker`; without draining it
        # the assertions below race the dispatch.
        await wait_until(
            lambda: pilot.app.action_ids == ["glue.time_travel_in_athena"],
            what="time travel dispatched its registry action",
        )
        await drain_workers(pilot.app)
        assert vm.catalog.iceberg.selected_snapshot_id == 42
        assert pilot.app.action_ids == ["glue.time_travel_in_athena"]
    selection_subscription.dispose()


@pytest.mark.asyncio
async def test_snapshot_pagination_preserves_selection_and_removed_row_falls_back() -> None:
    vm, inspector = _build_vm()
    vm.catalog.iceberg._page_size = 1  # type: ignore[attr-defined]
    await vm.setup()

    async with _GlueIcebergApp(vm).run_test(size=(100, 30)) as pilot:
        await _click(pilot, "#glue-iceberg-tab-snapshots")
        await _click(pilot, "#glue-iceberg-more")
        await pilot.pause()
        table = pilot.app.query_one("#glue-iceberg-table", DataTable)
        # `on_data_table_row_highlighted` DROPS the event when
        # `vm.active_view != "snapshots"` or `cursor_row >= len(vm.snapshots)`
        # (iceberg_view.py:226-234), and the snapshots load through a lifecycle
        # worker started by the tab click. So moving the cursor before the view
        # model holds the rows fires a highlight that is silently discarded --
        # the selection then never changes, no matter how long anything waits.
        # That is what failed on windows-latest as `assert 43 == 42`, and what
        # made a 15s wait for the selection time out rather than settle.
        # The table itself must show those rows and take highlights again, too.
        await _snapshots_selectable(pilot, vm)

        table.move_cursor(row=1)
        # The cursor moves synchronously; the view model is updated from the
        # `RowHighlighted` event, so the selection still reads the row-0
        # snapshot (43) on the line after the move.
        await wait_until(
            lambda: vm.catalog.iceberg.selected_snapshot_id == 42,
            what="the row-1 highlight reached the view model",
        )
        assert vm.catalog.iceberg.selected_snapshot_id == 42
        assert table.cursor_row == 1

        inspector.snapshots = tuple(row for row in inspector.snapshots if row.snapshot_id != 42)
        await vm.catalog.iceberg.retry()

        await wait_until(
            lambda: table.cursor_row == 0,
            what="cursor fell back to row 0 after the selected row vanished",
        )
        assert vm.catalog.iceberg.selected_snapshot_id == 43


@pytest.mark.asyncio
async def test_load_more_keeps_the_cursor_and_scroll_on_a_metadata_tab() -> None:
    """Load more cleared the table and added every row again.

    The cursor went back to the first row and the table scrolled to the top, so
    the user lost their place in a long Manifests list.
    """
    from aws_tui.domain.iceberg import IcebergManifest

    vm, inspector = _build_vm()
    inspector.manifests = tuple(
        IcebergManifest(f"s3://w/metadata/m-{i}.avro", 100 + i, 0, 43, 1, 0, 0, None)
        for i in range(80)
    )
    await vm.setup()

    async with _GlueIcebergApp(vm).run_test(size=(120, 40)) as pilot:
        await _click(pilot, "#glue-iceberg-tab-manifests")
        iceberg = vm.catalog.iceberg
        table = pilot.app.query_one("#glue-iceberg-table", DataTable)
        await wait_until(
            lambda: iceberg.active_view == "manifests" and table.row_count == 50,
            what="first manifests page shown",
        )
        assert iceberg.has_more
        table.focus()
        table.move_cursor(row=45, animate=False)
        await wait_until(lambda: table.scroll_y > 0, what="cursor row scrolled into view")
        scrolled = table.scroll_y

        await pilot.app.query_one(GluePage).action_load_more()
        await wait_until(lambda: table.row_count == 80, what="second manifests page shown")
        await wait_for_queued_callbacks(pilot.app.query_one(GlueIcebergView))

        assert table.cursor_row == 45
        assert table.scroll_y == scrolled
        assert str(table.get_row_at(79)[0]).endswith("m-79.avro")


def _shown_table(table: DataTable) -> tuple[tuple[str, ...], list[str]]:
    """Return the column labels and the first cell of each row the table shows."""
    labels = tuple(str(column.label) for column in table.ordered_columns)
    return labels, [str(table.get_row_at(row)[0]) for row in range(table.row_count)]


@pytest.mark.asyncio
async def test_a_longer_re_read_with_a_changed_first_row_rebuilds_the_table() -> None:
    """Only a list that starts with the rows shown may be appended.

    A re-read can return more rows and also change the earlier ones. Appending
    then kept the old first rows and added only a tail of the new list.
    """
    from aws_tui.domain.iceberg import IcebergManifest

    def manifests(*names: str) -> tuple[IcebergManifest, ...]:
        return tuple(
            IcebergManifest(f"s3://w/metadata/{name}.avro", 100, 0, 43, 1, 0, 0, None)
            for name in names
        )

    vm, inspector = _build_vm()
    inspector.manifests = manifests("old-0", "old-1")
    await vm.setup()

    async with _GlueIcebergApp(vm).run_test(size=(120, 40)) as pilot:
        await _click(pilot, "#glue-iceberg-tab-manifests")
        iceberg = vm.catalog.iceberg
        table = pilot.app.query_one("#glue-iceberg-table", DataTable)
        await wait_until(
            lambda: iceberg.active_view == "manifests" and table.row_count == 2,
            what="first manifests read shown",
        )
        inspector.manifests = manifests("new-0", "old-1", "new-2")

        assert await iceberg.retry()
        await wait_until(lambda: len(iceberg.items) == 3, what="the re-read rows in the VM")
        await wait_for_queued_callbacks(pilot.app.query_one(GlueIcebergView))

        assert _shown_table(table)[1] == [
            "s3://w/metadata/new-0.avro",
            "s3://w/metadata/old-1.avro",
            "s3://w/metadata/new-2.avro",
        ]


@pytest.mark.asyncio
async def test_switching_from_an_empty_metadata_tab_to_a_loaded_one_shows_its_columns() -> None:
    """Rows are appended only on the tab that showed them.

    An empty tab's rows are a prefix of any list. Going back to a loaded tab
    appended its rows and kept the empty tab's columns over them.
    """
    vm, inspector = _build_vm()
    inspector.refs = ()
    await vm.setup()

    async with _GlueIcebergApp(vm).run_test(size=(120, 40)) as pilot:
        iceberg = vm.catalog.iceberg
        table = pilot.app.query_one("#glue-iceberg-table", DataTable)
        await _click(pilot, "#glue-iceberg-tab-files")
        await wait_until(
            lambda: iceberg.active_view == "files" and table.row_count == 1,
            what="the Files tab loaded",
        )
        await _click(pilot, "#glue-iceberg-tab-refs")
        await wait_until(
            lambda: (
                iceberg.active_view == "refs"
                and iceberg.state is PaneState.EMPTY
                and _shown_table(table)[0][0] == "Name"
            ),
            what="the empty Refs tab shown",
        )

        await _click(pilot, "#glue-iceberg-tab-files")
        await wait_until(
            lambda: iceberg.active_view == "files" and table.row_count == 1,
            what="the Files row shown again",
        )
        await wait_for_queued_callbacks(pilot.app.query_one(GlueIcebergView))

        assert [view for view, _ref in inspector.calls].count("files") == 1
        assert _shown_table(table) == (
            ("Path", "Format", "Spec", "Records", "Bytes", "Content"),
            ["s3://warehouse/data/a.parquet"],
        )


@pytest.mark.asyncio
async def test_retry_and_load_more_buttons_run_current_view_actions() -> None:
    vm, inspector = _build_vm()
    vm.catalog.iceberg._page_size = 1  # type: ignore[attr-defined]
    inspector.errors["snapshots"] = PermissionError("denied")
    await vm.setup()

    async with _GlueIcebergApp(vm).run_test(size=(100, 30)) as pilot:
        await _click(pilot, "#glue-iceberg-tab-snapshots")
        retry = pilot.app.query_one("#glue-iceberg-retry", Button)
        await wait_until(
            lambda: retry.display and not retry.disabled and retry in pilot.app.screen.focus_chain,
            what="the denied snapshot load offered Retry",
        )
        assert retry in {widget for _slot, widget in pilot.app.query_one(GluePage)._focus_targets()}

        inspector.errors.pop("snapshots")
        await _click(pilot, "#glue-iceberg-retry")
        await wait_until(
            lambda: (
                vm.catalog.iceberg.state.name == "IDLE"
                and len(vm.catalog.iceberg.snapshots) == 1
                and pilot.app.query_one("#glue-iceberg-more", Button)
                in pilot.app.screen.focus_chain
            ),
            what="snapshot retry loaded rows and exposed its pager",
        )
        assert vm.catalog.iceberg.state.name == "IDLE"
        assert len(vm.catalog.iceberg.snapshots) == 1
        assert pilot.app.query_one("#glue-iceberg-more", Button) in pilot.app.screen.focus_chain

        # Hiding Retry moves More as the footer expands. Focusability updates
        # before layout, and click() samples coordinates before its own pause,
        # so wait until the layout no longer holds Retry.
        await wait_until(lambda: not retry.region.area, what="the footer laid out without Retry")
        await _click(pilot, "#glue-iceberg-more")
        await wait_until(
            lambda: len(vm.catalog.iceberg.snapshots) == 2,
            what="snapshot load-more appended its second page",
        )
        assert len(vm.catalog.iceberg.snapshots) == 2


@pytest.mark.asyncio
async def test_compact_tab_labels_are_distinct_and_untruncated_at_80_columns() -> None:
    vm, _inspector = _build_vm()
    await vm.setup()

    async with _GlueIcebergApp(vm).run_test(size=(80, 24)) as pilot:
        await pilot.pause()
        labels = [
            str(tab.render())
            for tab in pilot.app.query(GlueIcebergView).first().query(".glue-iceberg-tab")
        ]

        assert labels == ["Snaps", "Hist", "Mnfst", "Files", "Parts", "Refs", "Peek"]


@pytest.mark.asyncio
async def test_peek_tab_is_present_for_an_iceberg_table() -> None:
    vm, _ = _build_vm()
    await vm.setup()

    async with _GlueIcebergApp(vm).run_test(size=(100, 30)) as pilot:
        await pilot.pause()

        tab = pilot.app.query_one("#glue-iceberg-tab-preview")
        assert tab.display is True


@pytest.mark.asyncio
async def test_peek_tab_is_hidden_without_an_aws_profile() -> None:
    # The table itself is Iceberg-formatted (the metadata tabs stay visible);
    # only the profile is missing. Visibility must be honest: the Peek tab is
    # hidden, not present and broken. The tab is still *composed* -- always,
    # like its six siblings -- so that availability changing after mount (see
    # below) has something to turn visible.
    vm, _ = _build_vm(profile=None)
    await vm.setup()

    async with _GlueIcebergApp(vm).run_test(size=(100, 30)) as pilot:
        await wait_until(
            lambda: not pilot.app.query_one("#glue-iceberg-tab-preview").display,
            what="Peek tab rendered hidden without an AWS profile",
        )

        assert vm.catalog.iceberg.available
        assert not vm.catalog.iceberg.preview.available
        tab = pilot.app.query_one("#glue-iceberg-tab-preview")
        assert tab.display is False


@pytest.mark.asyncio
async def test_peek_tab_appears_after_navigating_to_an_iceberg_table() -> None:
    """Presence is decided at compose time; availability changes after mount.

    Landing on a non-Iceberg table first is the common case, so a tab that is
    only created when `available` happens to be true at mount is a feature the
    user can never reach.
    """
    vm, _ = _build_vm(iceberg=False)
    await vm.setup()
    app = _GlueIcebergApp(vm)
    async with app.run_test(size=(100, 30)):
        iceberg = vm.catalog.iceberg
        assert iceberg.preview.available is False
        view = app.query_one(GlueIcebergView)
        tab = app.query_one("#glue-iceberg-tab-preview")
        await wait_until(lambda: not view.display, what="the Iceberg region starts hidden")

        await iceberg.bind_table(
            ICEBERG_REF, table_format=TableFormat.ICEBERG, location="s3://bkt/t"
        )
        await wait_until(
            lambda: iceberg.preview.available,
            what="the preview became available after selecting an Iceberg table",
        )

        await wait_until(lambda: view.display and tab.display is True, what="the Peek tab is shown")


@pytest.mark.asyncio
async def test_peek_falls_back_to_the_first_tab_when_it_stops_being_available() -> None:
    port = InMemoryDuckDb(columns=("id",), rows=(("1",),))
    vm, _ = _build_vm(duckdb_port=port)
    await vm.setup()

    async with _GlueIcebergApp(vm).run_test(size=(100, 30)) as pilot:
        # Establish a non-default active metadata view first, so landing on
        # "snapshots" below proves the fallback goes to the *first* tab, not
        # merely back to whatever was active before Peek.
        await _click(pilot, "#glue-iceberg-tab-refs")
        await pilot.pause()
        await _click(pilot, "#glue-iceberg-tab-preview")
        await wait_until(
            lambda: vm.catalog.iceberg.preview.state is PaneState.IDLE,
            what="the preview pane finished loading",
        )
        await _peek_repainted(pilot, vm)

        # Navigate to a different Iceberg table with no usable S3 location:
        # the pane stays visible (still Iceberg-formatted), but Peek stops
        # being available.
        await vm.catalog.iceberg.bind_table(
            OTHER_REF, table_format=TableFormat.ICEBERG, location="not-s3"
        )
        await wait_until(
            lambda: not vm.catalog.iceberg.preview.available,
            what="the preview became unavailable on the new table",
        )
        await wait_until(
            lambda: vm.catalog.iceberg.active_view == "snapshots",
            what="the active view fell back to the first tab",
        )

        snapshots_tab = pilot.app.query_one("#glue-iceberg-tab-snapshots")
        refs_tab = pilot.app.query_one("#glue-iceberg-tab-refs")
        preview_tab = pilot.app.query_one("#glue-iceberg-tab-preview")
        # The view model settling and the widget repainting are two different
        # events: `-active` is applied by the scheduled `_refresh`, so waiting on
        # `active_view` alone and then pausing once asserts on whichever the
        # scheduler happened to reach first.
        await wait_until(
            lambda: snapshots_tab.has_class("-active"),
            what="the first tab to repaint as active",
        )
        assert snapshots_tab.has_class("-active")
        assert not refs_tab.has_class("-active")
        assert not preview_tab.has_class("-active")
        assert preview_tab.display is False
        footer = pilot.app.query_one("#glue-iceberg-footer", Static)
        assert "unknown" in str(footer.render())


@pytest.mark.asyncio
async def test_peek_renders_rows_and_keeps_null_distinct() -> None:
    port = InMemoryDuckDb(
        columns=("id", "name"),
        rows=(("1", "alice"), ("2", None)),
    )
    vm, _ = _build_vm(duckdb_port=port)
    await vm.setup()

    async with _GlueIcebergApp(vm).run_test(size=(100, 30)) as pilot:
        await _click(pilot, "#glue-iceberg-tab-preview")
        await wait_until(
            lambda: vm.catalog.iceberg.preview.state is PaneState.IDLE,
            what="the preview pane finished loading",
        )
        await _peek_repainted(pilot, vm)
        table = pilot.app.query_one("#glue-iceberg-table", DataTable)

        assert table.row_count == 2
        real_cell = table.get_cell_at(Coordinate(0, 1))
        assert real_cell.plain == "alice"
        assert real_cell.style == ""
        null_cell = table.get_cell_at(Coordinate(1, 1))
        # A real SQL NULL renders dimmed, never as the four literal
        # characters, so it is never confused with a column that genuinely
        # contains the string "NULL".
        assert null_cell.plain == "NULL"
        assert null_cell.style == "dim italic"


@pytest.mark.asyncio
async def test_peek_footer_reports_rows_and_limit_without_more_available_phrasing() -> None:
    port = InMemoryDuckDb(columns=("id",), rows=(("1",), ("2",)))
    vm, _ = _build_vm(duckdb_port=port)
    await vm.setup()

    async with _GlueIcebergApp(vm).run_test(size=(100, 30)) as pilot:
        await _click(pilot, "#glue-iceberg-tab-preview")
        await wait_until(
            lambda: vm.catalog.iceberg.preview.state is PaneState.IDLE,
            what="the preview pane finished loading",
        )
        await _peek_repainted(pilot, vm)
        footer = pilot.app.query_one("#glue-iceberg-footer", Static)

        assert str(footer.render()) == "2 rows · limit 100"
        assert "more available" not in str(footer.render())


@pytest.mark.asyncio
async def test_peek_more_button_reruns_the_query_at_the_next_row_limit() -> None:
    # A full page of exactly the current limit: honest paging, not a widened
    # local window -- ``has_more`` is real, and clicking the button issues a
    # genuinely new DuckDB scan at the next row-limit step.
    port = InMemoryDuckDb(columns=("id",), rows=tuple((str(i),) for i in range(100)))
    vm, _ = _build_vm(duckdb_port=port)
    await vm.setup()

    async with _GlueIcebergApp(vm).run_test(size=(100, 30)) as pilot:
        await _click(pilot, "#glue-iceberg-tab-preview")
        await wait_until(
            lambda: vm.catalog.iceberg.preview.state is PaneState.IDLE,
            what="the preview pane finished loading",
        )
        await _peek_repainted(pilot, vm)
        more = pilot.app.query_one("#glue-iceberg-more", Button)
        assert not more.disabled
        assert vm.catalog.iceberg.preview.limit == 100

        await _click(pilot, "#glue-iceberg-more")
        await wait_until(
            lambda: vm.catalog.iceberg.preview.limit == 1000,
            what="load-more advanced to the next row-limit step",
        )
        await wait_until(
            lambda: vm.catalog.iceberg.preview.state is PaneState.IDLE,
            what="the second preview scan finished",
        )
        await wait_until(
            lambda: (
                len(port.queries) == 2
                and pilot.app.query_one("#glue-iceberg-more", Button).disabled
            ),
            what="second Peek scan rendered the exhausted pager",
        )

        assert [sql.endswith("LIMIT 100") for sql, _profile, _region in port.queries] == [
            True,
            False,
        ]
        assert port.queries[1][0].endswith("LIMIT 1000")
        # The canned double never grows past 100 rows, so the pane is
        # honestly out of pages after the second scan.
        assert pilot.app.query_one("#glue-iceberg-more", Button).disabled


@pytest.mark.asyncio
async def test_peek_pins_the_snapshot_selected_on_snaps_when_loaded_from_the_tab() -> None:
    # I1: the pane's stated goal is a preview "pinned to the selected
    # snapshot when one is chosen" -- this drives the whole path through the
    # widget (tab click, DataTable row selection, tab click) rather than
    # calling the VM directly, because the bug was in the *view*'s wiring:
    # ``on__iceberg_tab_selected`` called ``preview.load`` with no snapshot
    # at all, even though ``selected_snapshot_id`` was already read for the
    # Snaps table highlight one line away.
    port = InMemoryDuckDb(columns=("id",), rows=(("1",),))
    vm, _ = _build_vm(duckdb_port=port)
    await vm.setup()

    async with _GlueIcebergApp(vm).run_test(size=(100, 30)) as pilot:
        await _click(pilot, "#glue-iceberg-tab-snapshots")
        table = await _snapshots_selectable(pilot, vm)
        table.focus()
        # Row 0 is snapshot 43 (the newest, and already the default
        # selection) -- picking row 1 instead proves the pin tracks a
        # deliberate selection rather than passing on the coincidence that
        # row 0 was selected anyway.
        table.move_cursor(row=1)
        await wait_until(
            lambda: vm.catalog.iceberg.selected_snapshot_id == 42,
            what="the Snaps table selection landed on snapshot 42",
        )
        await pilot.pause()

        await _click(pilot, "#glue-iceberg-tab-preview")
        await wait_until(
            lambda: vm.catalog.iceberg.preview.state is PaneState.IDLE,
            what="the preview pane finished loading",
        )
        await _peek_repainted(pilot, vm)

        assert len(port.queries) == 1
        assert "snapshot_from_id := 42" in port.queries[0][0]
        footer = pilot.app.query_one("#glue-iceberg-footer", Static)
        assert "· snapshot 42" in str(footer.render())


@pytest.mark.asyncio
async def test_peek_load_more_keeps_the_pinned_snapshot() -> None:
    # I1's second broken site: the "more" button re-ran the scan with no
    # snapshot at all.
    port = InMemoryDuckDb(columns=("id",), rows=tuple((str(i),) for i in range(100)))
    vm, _ = _build_vm(duckdb_port=port)
    await vm.setup()

    async with _GlueIcebergApp(vm).run_test(size=(100, 30)) as pilot:
        await _click(pilot, "#glue-iceberg-tab-snapshots")
        table = await _snapshots_selectable(pilot, vm)
        # `focus_and_settle`, not a bare `focus()`: the request is dropped
        # silently while the table is not yet focusable (#276), and an unfocused
        # DataTable does not drive the row-highlight that selects the snapshot --
        # which is how this read as "the Snaps table selection landed on snapshot
        # 42" never settling on a Windows leg.
        await focus_and_settle(table)
        table.move_cursor(row=1)
        await wait_until(
            lambda: vm.catalog.iceberg.selected_snapshot_id == 42,
            what="the Snaps table selection landed on snapshot 42",
        )
        await pilot.pause()

        await _click(pilot, "#glue-iceberg-tab-preview")
        await wait_until(
            lambda: vm.catalog.iceberg.preview.state is PaneState.IDLE,
            what="the preview pane finished loading",
        )
        await _peek_repainted(pilot, vm)

        await _click(pilot, "#glue-iceberg-more")
        await wait_until(
            lambda: vm.catalog.iceberg.preview.limit == 1000,
            what="load-more advanced to the next row-limit step",
        )
        await wait_until(
            lambda: vm.catalog.iceberg.preview.state is PaneState.IDLE,
            what="the second preview scan finished",
        )

        assert len(port.queries) == 2
        assert "snapshot_from_id := 42" in port.queries[1][0]


@pytest.mark.asyncio
async def test_peek_retry_keeps_the_pinned_snapshot() -> None:
    # I1's third broken site: retry passed ``preview.snapshot_id``, which is
    # never set by anything but ``load`` itself -- always None in practice.
    error_port = InMemoryDuckDb(outcome=DuckDbOutcome.FAILED)
    vm, _ = _build_vm(duckdb_port=error_port)
    await vm.setup()

    async with _GlueIcebergApp(vm).run_test(size=(100, 30)) as pilot:
        await _click(pilot, "#glue-iceberg-tab-snapshots")
        table = await _snapshots_selectable(pilot, vm)
        # `focus_and_settle`, not a bare `focus()`: the request is dropped
        # silently while the table is not yet focusable (#276), and an unfocused
        # DataTable does not drive the row-highlight that selects the snapshot --
        # which is how this read as "the Snaps table selection landed on snapshot
        # 42" never settling on a Windows leg.
        await focus_and_settle(table)
        table.move_cursor(row=1)
        await wait_until(
            lambda: vm.catalog.iceberg.selected_snapshot_id == 42,
            what="the Snaps table selection landed on snapshot 42",
        )
        await pilot.pause()

        await _click(pilot, "#glue-iceberg-tab-preview")
        await wait_until(
            lambda: vm.catalog.iceberg.preview.state is PaneState.ERROR,
            what="the preview pane finished failing",
        )
        await pilot.pause()

        await _click(pilot, "#glue-iceberg-retry")
        await wait_until(
            lambda: len(error_port.queries) == 2,
            what="retry re-ran the scan",
        )

        assert "snapshot_from_id := 42" in error_port.queries[1][0]


@pytest.mark.asyncio
async def test_peek_loads_the_newly_selected_table_while_it_stays_active() -> None:
    """Navigating A -> B with Peek active must read B, not sit blank.

    The pane only ever asked for a scan from tab selection, and selecting a
    different Iceberg table does not re-fire that -- so the rebind cleared the
    table and nothing reloaded it. The retry button was hidden on EMPTY too, so
    the pane offered no way out.
    """
    port = InMemoryDuckDb(columns=("id",), rows=(("1",),))
    vm, _ = _build_vm(duckdb_port=port)
    await vm.setup()

    async with _GlueIcebergApp(vm).run_test(size=(100, 30)) as pilot:
        await _click(pilot, "#glue-iceberg-tab-preview")
        table = pilot.app.query_one("#glue-iceberg-table", DataTable)
        await wait_until(lambda: table.row_count == 1, what="the first table's rows to render")

        port.rows = (("7",), ("8",))
        await vm.catalog.iceberg.bind_table(
            OTHER_REF, table_format=TableFormat.ICEBERG, location="s3://bkt/other"
        )

        await wait_until(
            lambda: table.row_count == 2,
            what="the newly selected table's rows to render",
        )
        assert vm.catalog.iceberg.preview.state is PaneState.IDLE


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["truncated", "complete", "unknown"])
async def test_running_footer_distinguishes_cached_rows_and_coverage(status) -> None:
    from aws_tui.domain.filesystem import ProviderError
    from aws_tui.domain.iceberg import IcebergCoverage, IcebergInspection
    from tests.unit.vm.glue.test_iceberg_vm import _coverage_rows

    vm, inspector = _build_vm()
    inspector.snapshots = _coverage_rows("snapshots", 100)
    original = inspector._load

    async def structured(view, ref):
        rows = await original(view, ref)
        cap = 100
        return IcebergInspection(rows, IcebergCoverage(status, cap, view, ref))

    inspector._load = structured
    await vm.setup()
    async with _GlueIcebergApp(vm).run_test(size=(150, 44)) as pilot:
        await _click(pilot, "#glue-iceberg-tab-snapshots")
        footer = pilot.app.query_one("#glue-iceberg-footer", Static)
        await wait_until(lambda: "50 visible" in str(footer.render()), what="coverage footer")
        assert "100 fetched" in str(footer.render())
        assert status in str(footer.render())
        assert "snapshots" in str(footer.render())
        assert "limit 100" in str(footer.render())
        assert footer.content_size.height > 0
        await vm.catalog.iceberg.load_more()
        await wait_until(lambda: "100 visible" in str(footer.render()), what="revealed footer")
        assert status in str(footer.render())
        assert len(inspector.calls) == 1
        started = inspector.block("snapshots")
        refreshing = asyncio.create_task(vm.catalog.iceberg.retry())
        await started.wait()
        # "100 visible" contains "0 visible", so match the start of the footer.
        await wait_until(
            lambda: str(footer.render()).startswith("0 visible"), what="loading footer"
        )
        assert "100 fetched" in str(footer.render())
        assert status in str(footer.render())
        refreshing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await refreshing
        inspector.blocked.clear()
        inspector.errors["snapshots"] = ProviderError("refresh failed")
        await vm.catalog.iceberg.retry()
        await wait_until(lambda: "0 visible" in str(footer.render()), what="failed refresh footer")
        assert "100 fetched" in str(footer.render())
        assert status in str(footer.render())


@pytest.mark.asyncio
async def test_narrow_footer_has_room_for_coverage_collection_and_limit() -> None:
    vm, _ = _build_vm()
    await vm.setup()
    async with _GlueIcebergApp(vm).run_test(size=(80, 24)) as pilot:
        await _click(pilot, "#glue-iceberg-tab-snapshots")
        footer = pilot.app.query_one("#glue-iceberg-footer", Static)
        await wait_until(lambda: "snapshots" in str(footer.render()), what="narrow coverage")
        assert footer.content_size.width >= len("metadata row limit 100")
        assert footer.content_size.height >= 3


@pytest.mark.asyncio
async def test_empty_complete_footer_and_switching_tabs_repaints_coverage() -> None:
    from aws_tui.domain.iceberg import IcebergCoverage, IcebergInspection
    from aws_tui.vm.glue.iceberg_vm import _ROW_LIMITS

    vm, inspector = _build_vm()
    original = inspector._load

    async def structured(view, ref):
        rows = await original(view, ref)
        return IcebergInspection(
            () if view == "snapshots" else rows,
            IcebergCoverage("complete", _ROW_LIMITS[view], view, ref),
        )

    inspector._load = structured
    await vm.setup()
    async with _GlueIcebergApp(vm).run_test(size=(150, 44)) as pilot:
        footer = pilot.app.query_one("#glue-iceberg-footer", Static)
        for view in _ROW_LIMITS:
            await _click(pilot, f"#glue-iceberg-tab-{view}")
            await wait_until(
                lambda selected=view: f"complete {selected}" in str(footer.render()),
                what=f"{view} coverage footer",
            )
            assert f"metadata row limit {_ROW_LIMITS[view]}" in str(footer.render())
            if view == "snapshots":
                assert "0 visible" in str(footer.render())
                assert "0 fetched" in str(footer.render())


@pytest.mark.asyncio
async def test_narrow_coverage_footer_keeps_metadata_table_and_controls_usable() -> None:
    vm, _ = _build_vm()
    await vm.setup()
    async with _GlueIcebergApp(vm).run_test(size=(80, 24)) as pilot:
        await _click(pilot, "#glue-iceberg-tab-snapshots")
        table = pilot.app.query_one("#glue-iceberg-table", DataTable)
        await wait_until(lambda: table.row_count == 3, what="narrow rows")
        assert table.content_size.height >= 2
        assert pilot.app.query_one("#glue-iceberg-time-travel", Button).region.bottom <= 24


@pytest.mark.asyncio
async def test_a_preview_column_with_brackets_shows_its_literal_name() -> None:
    """A column named like markup was parsed as markup and its text lost, or the view failed.

    DataTable parses a plain string label as markup. ``status[x]`` lost its bracket group and
    ``a[/x]`` raised. The labels are plain text now.
    """
    port = InMemoryDuckDb(columns=("status[x]", "a[/x]"), rows=(("1", "2"),))
    vm, _ = _build_vm(duckdb_port=port)
    await vm.setup()

    async with _GlueIcebergApp(vm).run_test(size=(100, 30)) as pilot:
        await _click(pilot, "#glue-iceberg-tab-preview")
        await wait_until(
            lambda: vm.catalog.iceberg.preview.state is PaneState.IDLE,
            what="the preview pane finished loading",
        )
        await _peek_repainted(pilot, vm)
        table = pilot.app.query_one("#glue-iceberg-table", DataTable)
        labels = [str(column.label.plain) for column in table.columns.values()]

    assert "status[x]" in labels
    assert "a[/x]" in labels


@pytest.mark.asyncio
async def test_iceberg_tables_show_control_sequences_as_escapes() -> None:
    """Iceberg data with ESC or an 8-bit CSI reached the terminal as written.

    A Peek column name or value, or a metadata cell such as a data file path, could
    write a hyperlink, colour the screen or move the cursor.
    """
    port = InMemoryDuckDb(columns=(DATA_CONTROL_SEQUENCES,), rows=((DATA_CONTROL_SEQUENCES,),))
    vm, inspector = _build_vm(duckdb_port=port)
    inspector.files = (
        IcebergDataFile(
            0, f"s3://warehouse/{DATA_CONTROL_SEQUENCES}", "PARQUET", 0, None, 10, 100, None, 0
        ),
    )
    await vm.setup()

    async with _GlueIcebergApp(vm).run_test(size=(160, 42)) as pilot:
        await _click(pilot, "#glue-iceberg-tab-preview")
        await wait_until(
            lambda: vm.catalog.iceberg.preview.state is PaneState.IDLE,
            what="the preview pane finished loading",
        )
        await _peek_repainted(pilot, vm)
        frame = terminal_frame(pilot.app)

        assert_no_data_control_sequences(frame)
        assert frame.count(DATA_CONTROL_SEQUENCES_SHOWN) >= 2

        await _click(pilot, "#glue-iceberg-tab-files")
        table = pilot.app.query_one("#glue-iceberg-table", DataTable)
        await wait_until(
            lambda: len(table.columns) == 6 and table.row_count == 1,
            what="the Files table painted",
        )
        frame = terminal_frame(pilot.app)

        assert_no_data_control_sequences(frame)
        assert f"s3://warehouse/{DATA_CONTROL_SEQUENCES_SHOWN}" in frame


# Athena NameString has no pattern, so a federated catalog can name a database
# with ESC or an 8-bit CSI and a table with a line feed.
_CONTROL_REF = replace(
    ICEBERG_REF, database_name=f"db{DATA_CONTROL_SEQUENCES}", table_name="ev\nFORGED"
)


@pytest.mark.asyncio
async def test_info_identity_shows_control_characters_in_the_table_ref_as_escapes() -> None:
    """The Info dialog showed the table identity as written, so ESC and an 8-bit
    CSI reached the terminal and a line feed drew a forged identity line."""
    from aws_tui.ui.widgets.glue.iceberg_info import IcebergInfoModal

    vm, _inspector = _build_vm()
    await vm.setup()
    await vm.catalog.iceberg.bind_table(_CONTROL_REF, table_format=TableFormat.ICEBERG)
    async with _GlueIcebergApp(vm).run_test(size=(160, 42)) as pilot:
        await _click(pilot, "#glue-iceberg-tab-snapshots")
        await wait_until(
            lambda: vm.catalog.iceberg.state is PaneState.IDLE, what="snapshots loaded"
        )
        await drain_workers(pilot.app)
        await _click(pilot, "#glue-iceberg-info")
        await wait_until(lambda: isinstance(pilot.app.screen, IcebergInfoModal), what="Info")
        identity = str(pilot.app.screen.query_one("#iceberg-info-identity", Static).render())

        assert_no_data_control_sequences(terminal_frame(pilot.app))
        assert f"db{DATA_CONTROL_SEQUENCES_SHOWN}.ev\\nFORGED" in identity
        assert len(identity.splitlines()) == 3, "the table name drew a forged identity line"


@pytest.mark.asyncio
async def test_plan_tooltip_shows_control_characters_in_the_table_ref_as_escapes() -> None:
    """The plan footer tooltip showed the table identity and the SQL as written, so
    ESC and an 8-bit CSI reached the terminal and a line feed drew forged lines."""
    vm, _inspector = _build_vm()
    await vm.setup()
    await vm.catalog.iceberg.bind_table(_CONTROL_REF, table_format=TableFormat.ICEBERG)
    async with _GlueIcebergApp(vm).run_test(size=(160, 42)) as pilot:
        view = pilot.app.query_one(GlueIcebergView)
        footer = pilot.app.query_one("#glue-iceberg-footer", Static)
        tooltips: list[str] = []
        acknowledge = view._acknowledge_plan_paint

        def record_tooltip(plan, pending):
            tooltip = footer.tooltip
            tooltips.append(tooltip.plain if isinstance(tooltip, Text) else str(tooltip))
            acknowledge(plan, pending)

        view._acknowledge_plan_paint = record_tooltip  # type: ignore[method-assign]
        await _click(pilot, "#glue-iceberg-tab-snapshots")
        await wait_until(lambda: bool(tooltips), what="plan tooltip painted")
        tooltip = tooltips[0]

        assert_no_data_control_sequences(tooltip)
        assert f"db{DATA_CONTROL_SEQUENCES_SHOWN}.ev\\nFORGED" in tooltip
        assert f'"db{DATA_CONTROL_SEQUENCES_SHOWN}"."ev\\nFORGED$snapshots"' in tooltip
        assert len(tooltip.splitlines()) == 3, "the table name drew a forged tooltip line"


@pytest.mark.asyncio
async def test_a_lost_refresh_is_queued_again_after_a_screen_change() -> None:
    """Textual drops a refresh queued on a dialog's screen when the dialog closes first.

    The pending flag then blocked every later refresh of the Iceberg view.
    """
    from textual.screen import ModalScreen

    vm, _inspector = _build_vm(iceberg=True)
    await vm.setup()
    async with _GlueIcebergApp(vm).run_test() as pilot:
        view = pilot.app.query_one(GlueIcebergView)
        await wait_until(lambda: not view._refresh_pending, what="first refresh")
        view._refresh_pending = True  # its queued callback was lost

        pilot.app.push_screen(ModalScreen[None]())
        pilot.app.pop_screen()

        await wait_until(lambda: not view._refresh_pending, what="refresh queued again")
