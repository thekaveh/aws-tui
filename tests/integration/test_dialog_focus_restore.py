"""A closed dialog gives the focus back without a stop on the navigation menu.

Textual focuses a screen's first focusable widget when the screen resumes with nothing focused.
Over the file panes, nothing focused is the normal state, because panes do not take Textual
focus. So each closed dialog focused the navigation menu until the app's own restore ran one
refresh later, and a key pressed in that interval acted on the menu.
"""

from __future__ import annotations

import asyncio

import pytest
from textual.widgets import Input

from aws_tui.app import AwsTuiApp
from aws_tui.ui.widgets.help_modal import HelpModal
from aws_tui.ui.widgets.pane_listing_controls import FilterPaneModal
from aws_tui.vm.chrome.focus_coordinator_vm import FocusSlot
from tests.helpers import drain_workers
from tests.integration.test_copy_delete_actions import _use_injected_s3_connection
from tests.integration.test_keyboard_selection import seeded

# The interim focus appeared on the first loop turn after the dismissal and lasted one turn.
_LOOP_TURNS = 20


@pytest.mark.asyncio
async def test_closing_a_dialog_over_the_file_panes_never_focuses_the_navigation_menu(
    app_context_factory,
):
    ctx = app_context_factory(fs=await seeded())
    _use_injected_s3_connection(ctx)
    app = AwsTuiApp(ctx)
    async with app.run_test(size=(120, 40)) as pilot:
        await drain_workers(app)
        assert app.focused is None
        assert ctx.focus_coordinator.focused_slot is FocusSlot.S3_LEFT
        await pilot.press("question_mark")
        assert isinstance(app.screen, HelpModal)
        slots: list[FocusSlot] = []
        subscription = ctx.focus_coordinator.on_focused_slot_changed.subscribe(slots.append)
        focus_seen = []
        try:
            app.screen.dismiss()
            for _ in range(_LOOP_TURNS):
                focus_seen.append(app.focused)
                await asyncio.sleep(0)
            await pilot.pause()
        finally:
            subscription.dispose()
        assert len(app.screen_stack) == 1
        assert focus_seen == [None] * _LOOP_TURNS
        assert FocusSlot.NAV_MENU not in slots
        assert app.focused is None
        assert ctx.focus_coordinator.focused_slot is FocusSlot.S3_LEFT


@pytest.mark.asyncio
@pytest.mark.parametrize("turns", range(4))
async def test_palette_opened_as_a_dialog_closes_lists_the_file_pane_commands(
    app_context_factory, turns
):
    """The palette decides which commands apply from the focus at the moment it opens."""
    ctx = app_context_factory(fs=await seeded())
    _use_injected_s3_connection(ctx)
    app = AwsTuiApp(ctx)
    async with app.run_test(size=(120, 40)) as pilot:
        await drain_workers(app)
        await pilot.press("question_mark")
        assert isinstance(app.screen, HelpModal)
        app.screen.dismiss()
        for _ in range(turns):
            await asyncio.sleep(0)
        assert len(app.screen_stack) == 1
        # The action that ":" runs, called directly so that it runs at this exact loop turn.
        app.action_command_palette()
        await pilot.press(*"Filter loaded entries")
        assert [e.id for e in ctx.command_palette_vm.filtered_entries] == ["pane.filter"]
        await pilot.press("enter")
        await pilot.pause()
        assert isinstance(app.screen, FilterPaneModal)
        assert isinstance(app.focused, Input)


@pytest.mark.asyncio
@pytest.mark.parametrize("turns", range(4))
async def test_filter_key_handled_as_a_dialog_closes_opens_the_filter(app_context_factory, turns):
    ctx = app_context_factory(fs=await seeded())
    _use_injected_s3_connection(ctx)
    app = AwsTuiApp(ctx)
    async with app.run_test(size=(120, 40)) as pilot:
        await drain_workers(app)
        await pilot.press("question_mark")
        assert isinstance(app.screen, HelpModal)
        app.screen.dismiss()
        for _ in range(turns):
            await asyncio.sleep(0)
        assert len(app.screen_stack) == 1
        # The handler that "/" runs, called directly so that it runs at this exact loop turn.
        app._listing_control("filter")
        await pilot.pause()
        assert isinstance(app.screen, FilterPaneModal)


@pytest.mark.asyncio
async def test_a_lost_focus_restore_does_not_keep_auto_focus_off(app_context_factory, monkeypatch):
    """The base screen skips Textual's auto-focus only while a restore is pending.

    Textual runs a deferred callback on the screen that is current when it is processed. A
    restore that never runs must not leave the base screen without auto-focus for good.
    """
    ctx = app_context_factory(fs=await seeded())
    _use_injected_s3_connection(ctx)
    app = AwsTuiApp(ctx)
    async with app.run_test(size=(120, 40)) as pilot:
        await drain_workers(app)
        base = app.screen_stack[0]
        schedule = app.call_after_refresh
        dropped = []

        def drop_first_restore(callback, *args, **kwargs):
            if callback == app._restore_focus_after_modal and not dropped:
                dropped.append(args)
                return True
            return schedule(callback, *args, **kwargs)

        monkeypatch.setattr(app, "call_after_refresh", drop_first_restore)
        await pilot.press("question_mark")
        app.screen.dismiss()
        await pilot.pause()
        assert dropped
        assert base._restore_pending()

        await pilot.press("question_mark")
        assert isinstance(app.screen, HelpModal)
        app.screen.dismiss()
        await pilot.pause()
        assert len(app.screen_stack) == 1
        assert not base._restore_pending()
        assert ctx.focus_coordinator.focused_slot is FocusSlot.S3_LEFT
