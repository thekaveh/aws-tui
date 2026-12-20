"""A focus restore that reaches a service page while the page is removed does nothing.

The app restores the focus one refresh after a dialog closes. Leaving the service removes
the page's children one at a time, so the restore can find the page attached while one of
its controls is already gone. The full suite once crashed this way in
test_cancel_or_leave_during_complete_export_never_publishes_partial_output[True].
"""

from __future__ import annotations

import pytest

from aws_tui.ui.widgets.athena.page import AthenaPage
from aws_tui.ui.widgets.glue.page import GluePage
from aws_tui.vm.chrome.focus_coordinator_vm import FocusSlot
from tests.integration.test_athena_page import _mounted_athena_app
from tests.integration.test_glue_page_routing import _mounted_glue_app


@pytest.mark.asyncio
@pytest.mark.parametrize("slot", [FocusSlot.ATHENA_WORKGROUP, FocusSlot.ATHENA_PRIMARY])
async def test_athena_focus_projection_with_a_control_removed_does_nothing(tmp_path, slot):
    async with _mounted_athena_app(tmp_path) as (app, _ctx, _vm, _client, pilot):
        page = app.query_one(AthenaPage)
        await page.query_one("#athena-workgroup").remove()
        assert page.is_attached
        assert page.is_running
        focused = app.focused
        page.project_focus_slot(slot)
        await pilot.pause()
        assert app.focused is focused


@pytest.mark.asyncio
async def test_glue_focus_projection_with_a_control_removed_does_nothing(app_context_factory):
    async with _mounted_glue_app(app_context_factory) as (app, _vm, _fake, pilot):
        page = app.query_one(GluePage)
        await page.query_one("#glue-view-tabs").remove()
        assert page.is_attached
        assert page.is_running
        focused = app.focused
        page.project_focus_slot(FocusSlot.GLUE_PRIMARY)
        await pilot.pause()
        assert app.focused is focused
