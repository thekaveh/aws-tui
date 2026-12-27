"""The theme picker's help line names a failed preview, as written."""

from __future__ import annotations

import pytest
from textual.app import App
from textual.widgets import Static
from vmx import NULL_DISPATCHER

from aws_tui.infra.theme_store import ThemeStore
from aws_tui.ui.widgets.theme_picker_modal import ThemePickerModal
from aws_tui.vm.chrome.theme_picker_vm import ThemePickerVM
from tests.helpers import new_hub, wait_until

BROKEN = "my[draft]"


@pytest.mark.asyncio
async def test_a_failed_preview_before_the_picker_opens_shows_its_name_as_written() -> None:
    hub = new_hub()
    picker = ThemePickerVM(
        themes=("carbon", BROKEN),
        active_theme="carbon",
        on_pick=lambda _name: True,
        on_preview=lambda name: name != BROKEN,
        hub=hub,
        dispatcher=NULL_DISPATCHER,
    )
    picker.construct()
    picker.preview_command.execute(BROKEN)
    assert picker.preview_failure == f"Could not apply {BROKEN}"
    app: App[None] = App()
    app.CSS = ThemeStore().load("carbon")
    try:
        async with app.run_test() as pilot:
            await app.push_screen(ThemePickerModal(picker=picker, hub=hub))
            await wait_until(
                lambda: isinstance(app.screen, ThemePickerModal), what="the theme picker"
            )
            help_line = app.screen.query_one("#picker-help", Static)
            # The brackets in a user theme name are text, not markup.
            await wait_until(
                lambda: str(help_line.render()) == f"Could not apply {BROKEN}",
                what="the earlier failed preview in the help line",
            )
            assert help_line.has_class("-failed")
            await pilot.press("escape")
    finally:
        picker.dispose()
        hub.dispose()
