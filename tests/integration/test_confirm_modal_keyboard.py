"""Enter in a ConfirmModal must reach the modal even though the App binds
Enter to ``pane.descend`` at priority to navigate the dual-pane. When a modal
is on top of the stack, ``AwsTuiApp.action_descend`` presses the modal's
focused ``ModalButton``, or else calls the modal's ``action_commit_focused``.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from textual.widgets import Switch, TextArea
from textual.widgets.text_area import Selection

from aws_tui.app import AwsTuiApp
from aws_tui.demo.in_memory_fs import InMemoryFS
from aws_tui.domain.emr_logs import DEFAULT_LOG_FILTER
from aws_tui.domain.filesystem import PathRef
from aws_tui.ui.widgets.confirm_modal import ConfirmModal
from aws_tui.ui.widgets.crash_modal import CrashModal
from aws_tui.ui.widgets.emr_serverless.log_filter_modal import LogFilterModal
from aws_tui.vm.chrome.crash_vm import CrashChoice, CrashReport, CrashVM
from aws_tui.vm.chrome.focus_coordinator_vm import FocusSlot
from tests.helpers import drain_workers, focus_and_settle, wait_until
from tests.integration.conftest import AppContextBuilder
from tests.integration.test_copy_delete_actions import (
    _wait_until_destination_is_ready,
    _wait_until_dialog_focuses,
    _wait_until_focused_pane_shows,
)


async def _stream(data: bytes) -> AsyncIterator[bytes]:
    yield data


async def _seed() -> InMemoryFS:
    fs = InMemoryFS()
    await fs.write_stream(PathRef(("alpha.txt",)), _stream(b"a" * 10))
    await fs.write_stream(PathRef(("beta.txt",)), _stream(b"b" * 100))
    return fs


@pytest.mark.asyncio
async def test_enter_on_copy_confirm_modal_runs_copy(
    app_context_factory: AppContextBuilder,
) -> None:
    """Press c to open the modal, then Enter to confirm. Without the
    forward, Enter would descend into the cursor row instead."""
    fs = await _seed()
    ctx = app_context_factory(fs=fs)
    app = AwsTuiApp(ctx)
    async with app.run_test(size=(120, 40)) as pilot:
        await _wait_until_focused_pane_shows(app, "alpha.txt")
        await _wait_until_destination_is_ready(app)
        await pilot.press("c")
        await wait_until(
            lambda: (
                (isinstance(app.screen, ConfirmModal))
                and (ctx.confirm_vm.is_open)
                and (app.screen.vm is ctx.confirm_vm)
            ),
            what="copy confirmation modal and view model to open",
        )
        await _wait_until_dialog_focuses(app, "confirm")
        # Modal should be on the stack.
        assert isinstance(app.screen, ConfirmModal)
        assert ctx.confirm_vm.is_open
        assert app.screen.vm is ctx.confirm_vm
        await pilot.press("enter")
        await wait_until(
            lambda: (not isinstance(app.screen, ConfirmModal)) and (not ctx.confirm_vm.is_open),
            what="Enter to close the copy confirmation",
        )
        # Modal closed — Enter forwarded to action_confirm.
        assert not isinstance(app.screen, ConfirmModal), "Enter didn't close the confirm modal"
        assert not ctx.confirm_vm.is_open
        dual = ctx.root_vm.content_host.current
        assert dual is not None
        # Confirmation spawns the copy worker; await that whole chain before
        # reading the destination instead of budgeting scheduler yields.
        await drain_workers(app)
        names = [entry.name for entry in await dual.right.provider.list(PathRef(()))]
        assert "alpha.txt" in names
        assert app._crash_report is None  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_escape_on_delete_modal_cancels(
    app_context_factory: AppContextBuilder,
) -> None:
    fs = await _seed()
    ctx = app_context_factory(fs=fs)
    app = AwsTuiApp(ctx)
    async with app.run_test(size=(120, 40)) as pilot:
        await _wait_until_focused_pane_shows(app, "alpha.txt")
        await pilot.press("d")
        await _wait_until_dialog_focuses(app, "cancel")
        assert isinstance(app.screen, ConfirmModal)
        await pilot.press("escape")
        await wait_until(
            lambda: (not isinstance(app.screen, ConfirmModal)) and (app._crash_report is None),
            what="Escape to close the delete confirmation",
        )
        assert not isinstance(app.screen, ConfirmModal)
        # No crash.
        assert app._crash_report is None  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_repeated_copy_input_does_not_open_a_second_confirmation(
    app_context_factory: AppContextBuilder,
) -> None:
    fs = await _seed()
    ctx = app_context_factory(fs=fs)
    app = AwsTuiApp(ctx)
    async with app.run_test(size=(120, 40)) as pilot:
        await _wait_until_focused_pane_shows(app, "alpha.txt")
        await _wait_until_destination_is_ready(app)
        await pilot.press("c")
        await _wait_until_dialog_focuses(app, "confirm")
        first_modal = app.screen

        await pilot.press("c")
        # A key that changes nothing gives no state to wait for. Watch for a short time
        # instead: the repeated copy key must not push another modal.
        with pytest.raises(AssertionError, match="never settled"):
            await wait_until(
                lambda: app.screen is not first_modal,
                what="the repeated copy key to push another modal",
                timeout=0.5,
            )

        assert app.screen is first_modal
        assert ctx.confirm_vm.is_open
        assert app._crash_report is None  # type: ignore[attr-defined]
        await pilot.press("escape")


@pytest.mark.asyncio
async def test_enter_in_modal_text_area_inserts_newline(
    app_context_factory: AppContextBuilder,
) -> None:
    ctx = app_context_factory()
    app = AwsTuiApp(ctx)
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        modal = LogFilterModal(DEFAULT_LOG_FILTER)
        await app.push_screen(modal)
        editor = modal.query_one("#log-patterns", TextArea)
        await focus_and_settle(editor)
        before = editor.text

        await pilot.press("enter")
        await wait_until(
            lambda: (app.screen is modal) and (editor.text == "\n" + before),
            what="Enter to insert a newline in the modal editor",
        )

        assert app.screen is modal
        assert editor.text == "\n" + before


@pytest.mark.asyncio
@pytest.mark.parametrize("switch_id", ["show-all-switch", "match-case-switch"])
async def test_enter_on_a_log_filter_switch_toggles_it_and_keeps_the_dialog_open(
    app_context_factory: AppContextBuilder, switch_id: str
) -> None:
    # Enter is the app's priority key; without the dialog's own handler it
    # applied and closed the dialog with the switch unchanged.
    ctx = app_context_factory()
    app = AwsTuiApp(ctx)
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        modal = LogFilterModal(DEFAULT_LOG_FILTER)
        await app.push_screen(modal)
        switch = modal.query_one(f"#{switch_id}", Switch)
        before = switch.value
        await focus_and_settle(switch)

        await pilot.press("enter")
        await wait_until(
            lambda: switch.value is (not before),
            what="Enter to toggle the focused log filter switch",
        )
        await pilot.press("enter")
        await wait_until(
            lambda: switch.value is before,
            what="a second Enter to toggle the switch back",
        )

        assert app.screen is modal


@pytest.mark.asyncio
async def test_modal_text_area_keeps_arrow_navigation(
    app_context_factory: AppContextBuilder,
) -> None:
    ctx = app_context_factory()
    app = AwsTuiApp(ctx)
    async with app.run_test(size=(120, 40)) as pilot:
        modal = LogFilterModal(DEFAULT_LOG_FILTER)
        await app.push_screen(modal)
        editor = modal.query_one("#log-patterns", TextArea)
        editor.text = "first\nsecond"
        editor.cursor_location = (1, 0)
        await focus_and_settle(editor)

        await pilot.press("up")
        await wait_until(
            lambda: (app.screen is modal) and (editor.cursor_location == (0, 0)),
            what="Up to move the modal editor cursor",
        )

        assert app.screen is modal
        assert editor.cursor_location == (0, 0)


@pytest.mark.asyncio
async def test_modal_text_area_keeps_backspace_editing(
    app_context_factory: AppContextBuilder,
) -> None:
    ctx = app_context_factory()
    app = AwsTuiApp(ctx)
    async with app.run_test(size=(120, 40)) as pilot:
        modal = LogFilterModal(DEFAULT_LOG_FILTER)
        await app.push_screen(modal)
        editor = modal.query_one("#log-patterns", TextArea)
        editor.text = "ab"
        editor.cursor_location = (0, 2)
        await focus_and_settle(editor)

        await pilot.press("backspace")
        await wait_until(
            lambda: (app.screen is modal) and (editor.text == "a"),
            what="Backspace to edit the modal text",
        )

        assert app.screen is modal
        assert editor.text == "a"


@pytest.mark.asyncio
async def test_tab_stays_inside_modal_and_tracks_vmx_modal_focus(
    app_context_factory: AppContextBuilder,
) -> None:
    ctx = app_context_factory()
    app = AwsTuiApp(ctx)
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        ctx.focus_coordinator.set_focused_slot(FocusSlot.S3_LEFT)
        assert ctx.focus_coordinator.focused_slot is FocusSlot.S3_LEFT
        modal = LogFilterModal(DEFAULT_LOG_FILTER)
        await app.push_screen(modal)
        editor = modal.query_one("#log-patterns", TextArea)
        await focus_and_settle(editor)
        assert ctx.focus_coordinator.is_modal

        await pilot.press("tab")
        await wait_until(
            lambda: (
                app.focused is not None
                and app.focused is not editor
                and modal in app.focused.ancestors_with_self
            ),
            what="Tab to move focus within the modal",
        )

        assert app.screen is modal
        assert app.focused is not None
        assert modal in app.focused.ancestors_with_self
        assert ctx.focus_coordinator.is_modal

        modal.dismiss(None)
        await wait_until(
            lambda: ctx.focus_coordinator.focused_slot is FocusSlot.S3_LEFT,
            what="modal dismissal to restore the S3 left focus slot",
        )
        assert ctx.focus_coordinator.focused_slot is FocusSlot.S3_LEFT


@pytest.mark.asyncio
async def test_deferred_focus_restore_does_not_override_new_modal(
    app_context_factory: AppContextBuilder,
) -> None:
    ctx = app_context_factory()
    app = AwsTuiApp(ctx)
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        ctx.focus_coordinator.set_focused_slot(FocusSlot.S3_LEFT)
        modal = LogFilterModal(DEFAULT_LOG_FILTER)
        await app.push_screen(modal)
        editor = modal.query_one("#log-patterns", TextArea)
        await focus_and_settle(editor)
        assert ctx.focus_coordinator.is_modal

        app._restore_focus_after_modal(FocusSlot.S3_LEFT)
        # Run deferred focus restoration before checking that the new modal retains focus.
        await pilot.pause()

        assert app.screen is modal
        assert ctx.focus_coordinator.is_modal
        assert app.focused is not None
        assert modal in app.focused.ancestors_with_self


@pytest.mark.asyncio
async def test_enter_on_crash_modal_uses_safe_default(
    app_context_factory: AppContextBuilder,
) -> None:
    ctx = app_context_factory()
    app = AwsTuiApp(ctx)
    report = CrashReport(
        timestamp=datetime(2026, 8, 2, tzinfo=UTC),
        exception_type="RuntimeError",
        exception_message="test",
        traceback_short="trace",
        dump_path=Path("/tmp/aws-tui-test-crash.txt"),
        can_continue=True,
    )
    vm = CrashVM(report, hub=ctx.hub, dispatcher=ctx.dispatcher)
    vm.construct()
    choices: list[CrashChoice] = []
    try:
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause()
            # Awaiting the push waits for the dialog to mount; Enter does not depend on focus.
            await app.push_screen(CrashModal(vm), callback=choices.append)

            await pilot.press("enter")
            await wait_until(
                lambda: choices == [CrashChoice.CONTINUE],
                what="crash modal Enter to choose Continue",
            )

            assert choices == [CrashChoice.CONTINUE]
    finally:
        vm.dispose()


@pytest.mark.asyncio
async def test_failed_service_switch_keeps_existing_view_mounted(
    app_context_factory: AppContextBuilder,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = app_context_factory()
    app = AwsTuiApp(ctx)
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        host = app.query_one("#content-host")
        prior_children = tuple(host.children)

        async def fail_switch(_service_id: str) -> None:
            raise RuntimeError("service build failed")

        monkeypatch.setattr(ctx.root_vm, "switch_service", fail_switch)
        generation = app.service_navigation.generation
        with app.service_navigation.suppress_selection("settings"):
            ctx.root_vm.services_menu.switch_service_command.execute("settings")
        assert ctx.root_vm.services_menu.selected_id == "settings"
        assert app.service_navigation.generation == generation
        result = await app._mount_service_view("s3")

        assert result is False
        assert tuple(host.children) == prior_children
        assert ctx.root_vm.services_menu.selected_id == "s3"
        assert "pane.copy" in {
            action.action_id for action in ctx.root_vm.chrome.hint_legend.actions
        }


@pytest.mark.asyncio
async def test_failed_settings_adoption_restores_current_service_chrome(
    app_context_factory: AppContextBuilder,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = app_context_factory()
    app = AwsTuiApp(ctx)
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        generation = app.service_navigation.generation
        with app.service_navigation.suppress_selection("settings"):
            ctx.root_vm.services_menu.switch_service_command.execute("settings")
        assert ctx.root_vm.services_menu.selected_id == "settings"
        assert app.service_navigation.generation == generation

        async def fail_set_content(*args: object, **kwargs: object) -> None:
            del args, kwargs
            raise RuntimeError("settings build failed")

        monkeypatch.setattr(ctx.root_vm.content_host, "set_content", fail_set_content)
        await app._mount_settings_view()

        assert ctx.root_vm.services_menu.selected_id == "s3"
        assert "pane.copy" in {
            action.action_id for action in ctx.root_vm.chrome.hint_legend.actions
        }


@pytest.mark.asyncio
async def test_cancelled_settings_adoption_keeps_existing_view_mounted(
    app_context_factory: AppContextBuilder,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = app_context_factory()
    app = AwsTuiApp(ctx)
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        host = app.query_one("#content-host")
        prior_children = tuple(host.children)
        started = asyncio.Event()

        async def stalled_set_content(*args: object, **kwargs: object) -> None:
            del args, kwargs
            started.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(ctx.root_vm.content_host, "set_content", stalled_set_content)
        task = asyncio.create_task(app._mount_settings_view())
        await started.wait()
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

        assert tuple(host.children) == prior_children


@pytest.mark.asyncio
@pytest.mark.parametrize("reverse", [False, True])
async def test_enter_in_modal_text_area_replaces_selection(
    app_context_factory: AppContextBuilder,
    reverse: bool,
) -> None:
    ctx = app_context_factory()
    app = AwsTuiApp(ctx)
    async with app.run_test(size=(120, 40)) as pilot:
        modal = LogFilterModal(DEFAULT_LOG_FILTER)
        await app.push_screen(modal)
        editor = modal.query_one("#log-patterns", TextArea)
        editor.load_text("prefix selected suffix")
        await focus_and_settle(editor)
        endpoints = ((0, 7), (0, 15))
        editor.selection = Selection(*(reversed(endpoints) if reverse else endpoints))

        await pilot.press("enter")
        await pilot.pause()

        assert app.screen is modal
        assert editor.text == "prefix \n suffix"
        assert editor.selection == Selection.cursor((1, 0))
        assert app._crash_report is None
