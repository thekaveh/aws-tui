"""ConfirmModal keeps its highlighted choice on the button Enter will press."""

from __future__ import annotations

import pytest
from textual.app import App, ComposeResult
from textual.widgets import Static
from vmx import NULL_DISPATCHER, MessageHub

from aws_tui.ui.widgets.confirm_modal import ConfirmModal
from aws_tui.ui.widgets.modal_button import ModalButton
from aws_tui.vm.chrome.confirm_vm import ConfirmationVM, ConfirmRequest
from tests.helpers import wait_until


class _Host(App[None]):
    def __init__(self) -> None:
        super().__init__()
        self.hub: MessageHub = MessageHub()
        self.vm = ConfirmationVM(hub=self.hub, dispatcher=NULL_DISPATCHER)

    def compose(self) -> ComposeResult:
        yield Static("behind the dialog")


def _highlighted(modal: ConfirmModal) -> list[str]:
    return [b.button_id for b in modal.query(ModalButton) if b.has_class("-focused")]


@pytest.mark.asyncio
async def test_a_key_typed_before_mount_focus_does_not_stop_following_pointer_focus() -> None:
    """Left before the mount-time focus landed left the dialog unsettled, so a
    later pointer focus on Copy was not shown while Enter would press it."""
    app = _Host()
    async with app.run_test(size=(100, 30)) as pilot:
        app.vm.construct()
        modal = ConfirmModal(
            app.vm, ConfirmRequest(title="Copy 1 item?", confirm_label="Copy"), hub=app.hub
        )
        await app.push_screen(modal)
        modal.action_focus_prev()  # before the deferred mount-time focus runs
        await wait_until(lambda: _highlighted(modal) == ["cancel"], what="Left shows Cancel")
        confirm = next(b for b in modal.query(ModalButton) if b.button_id == "confirm")
        await pilot.mouse_down(confirm)
        await pilot.mouse_up(modal.query_one(".modal-title"))
        await wait_until(lambda: app.focused is confirm, what="pointer focus on Copy")
        await wait_until(
            lambda: _highlighted(modal) == ["confirm"], what="Copy shown as the choice"
        )
        app.vm.dispose()
