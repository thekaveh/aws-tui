"""File-operation prompts return intent without performing filesystem work."""

from typing import ClassVar

import pytest
from textual.app import App
from textual.binding import Binding
from textual.containers import VerticalScroll
from textual.widgets import Input, Static

from tests.helpers import (
    DATA_CONTROL_SEQUENCES,
    DATA_CONTROL_SEQUENCES_SHOWN,
    assert_no_data_control_sequences,
    terminal_frame,
    wait_until,
)


class Host(App):
    result = "pending"

    def done(self, result):
        self.result = result


class ForwardingHost(Host):
    """Exercise the same priority forwarding entry points as AwsTuiApp."""

    BINDINGS: ClassVar[list[Binding]] = [
        Binding("enter", "modal_commit", priority=True),
        Binding("tab", "modal_next", priority=True),
        Binding("shift+tab", "modal_prev", priority=True),
        Binding("escape", "modal_cancel", priority=True),
    ]

    def action_modal_commit(self):
        self.screen.action_commit_focused()

    def action_modal_next(self):
        self.screen.action_focus_next()

    def action_modal_prev(self):
        self.screen.action_focus_prev()

    def action_modal_cancel(self):
        self.screen.action_cancel()


@pytest.mark.asyncio
async def test_name_prompt_rejects_paths_then_returns_literal_basename():
    from aws_tui.ui.widgets.file_operation_modals import FileNameModal

    app = Host()
    async with app.run_test() as pilot:
        modal = FileNameModal(title="New folder", location="local · /synthetic", initial="")
        await app.push_screen(modal, app.done)
        field = modal.query_one(Input)
        field.value = "../escape"
        await pilot.press("enter")
        assert app.screen is modal
        assert app.result == "pending"
        assert "single path segment" in str(modal.query_one("#file-name-error", Static).render())
        field.value = " 日本語 folder "
        await pilot.press("enter")
        assert app.result == " 日本語 folder "


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["move", "rename"])
async def test_move_review_returns_only_the_explicit_choice(operation):
    from aws_tui.ui.widgets.file_operation_modals import MoveReviewModal

    app = Host()
    async with app.run_test(size=(80, 24)) as pilot:
        modal = MoveReviewModal(
            source_identity="AWS · east",
            destination_identity="Local",
            source_paths=("/bucket/[bold]literal",),
            destination_path="/synthetic/destination",
        )
        await app.push_screen(modal, app.done)
        text = str(modal.query_one("#file-move-review", Static).render())
        assert "[bold]literal" in text
        assert "1 item" in text
        assert "ERROR" in text
        assert "AWS · east" in text
        assert "Local" in text
        assert await pilot.click(f"#file-operation-{operation}")
        assert app.result == operation


@pytest.mark.asyncio
async def test_batch_review_cannot_rename_and_cancel_returns_no_intent():
    from aws_tui.ui.widgets.file_operation_modals import MoveReviewModal
    from aws_tui.ui.widgets.modal_button import ModalButton

    app = Host()
    async with app.run_test() as pilot:
        modal = MoveReviewModal(
            source_identity="source",
            destination_identity="destination",
            source_paths=("/a", "/b"),
            destination_path="/target",
        )
        await app.push_screen(modal, app.done)
        assert modal.query_one("#file-operation-rename", ModalButton).disabled
        await pilot.press("escape")
        assert app.result is None


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["", "   ", ".", "..", "a/b", "a\\b", "a\0b", "a\nb", "a\x7fb"])
async def test_name_prompt_shows_inline_error_without_closing(name):
    from aws_tui.ui.widgets.file_operation_modals import FileNameModal

    app = ForwardingHost()
    async with app.run_test() as pilot:
        modal = FileNameModal(title="Rename [literal]", location="local · /[literal]", initial="")
        await app.push_screen(modal, app.done)
        modal.query_one(Input).value = name
        await pilot.press("enter")
        assert app.screen is modal
        assert app.result == "pending"
        assert str(modal.query_one("#file-name-error", Static).render())


@pytest.mark.asyncio
async def test_name_prompt_forwarded_tab_can_cancel_and_accept_literal_value():
    from aws_tui.ui.widgets.file_operation_modals import FileNameModal
    from aws_tui.ui.widgets.modal_button import ModalButton

    app = ForwardingHost()
    async with app.run_test() as pilot:
        modal = FileNameModal(title="New folder", location="Local", initial=" [literal] ")
        await app.push_screen(modal, app.done)
        assert isinstance(app.focused, Input)
        await pilot.press("tab")
        assert isinstance(app.focused, ModalButton)
        assert app.focused.button_id == "review"
        await pilot.press("tab")
        assert app.focused.button_id == "cancel"
        await pilot.press("shift+tab", "enter")
        assert app.result == " [literal] "

        modal = FileNameModal(title="New folder", location="Local", initial="unused")
        await app.push_screen(modal, app.done)
        await pilot.press("shift+tab", "shift+tab", "enter")
        assert app.result is None


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [1, 2])
async def test_move_review_forwarded_keyboard_skips_disabled_rename(count):
    from aws_tui.ui.widgets.file_operation_modals import MoveReviewModal

    app = ForwardingHost()
    async with app.run_test() as pilot:
        modal = MoveReviewModal(
            source_identity="source",
            destination_identity="target",
            source_paths=tuple(f"/item-{i}" for i in range(count)),
            destination_path="/target",
        )
        await app.push_screen(modal, app.done)
        assert app.focused.button_id == "move"
        await pilot.press("tab")
        assert app.focused.button_id == ("rename" if count == 1 else "cancel")
        await pilot.press("enter")
        assert app.result == ("rename" if count == 1 else None)


@pytest.mark.asyncio
async def test_move_review_long_paths_scroll_with_visible_footer_at_80_by_24():
    from aws_tui.ui.widgets.file_operation_modals import MoveReviewModal
    from aws_tui.ui.widgets.modal_button import ModalButton

    paths = tuple(f"/source/{'long-directory/' * 12}entry-{i}[literal]" for i in range(20))
    destination = f"/destination/{'long-directory/' * 12}final[literal]"
    app = ForwardingHost()
    async with app.run_test(size=(80, 24)) as pilot:
        modal = MoveReviewModal(
            source_identity="source [literal]",
            destination_identity="target [literal]",
            source_paths=paths,
            destination_path=destination,
        )
        await app.push_screen(modal, app.done)
        await pilot.pause()
        review = modal.query_one("#file-move-review", Static)
        rendered = str(review.render())
        assert all(path in rendered for path in paths)
        assert destination in rendered
        assert "20 items" in rendered
        scroll = modal.query_one(VerticalScroll)
        assert scroll.max_scroll_y > 0
        await pilot.press("shift+tab")
        assert app.focused is scroll
        await pilot.press("end")
        await pilot.pause()
        assert scroll.scroll_y == scroll.max_scroll_y
        for button in modal.query(ModalButton):
            assert 0 <= button.region.y < button.region.bottom <= 24
            assert 0 <= button.region.x < button.region.right <= 80
        assert await pilot.click("#file-operation-cancel")
        assert app.result is None


@pytest.mark.asyncio
async def test_operation_reviews_show_control_sequences_in_paths_as_escapes():
    """ESC and 8-bit CSI in a path reached the terminal in the name and move prompts.

    The location keeps its line break: it shows the connection above the path.
    """
    from aws_tui.ui.widgets.file_operation_modals import FileNameModal, MoveReviewModal

    app = Host()
    async with app.run_test(size=(120, 30)) as pilot:
        modal = FileNameModal(title="New folder", location=f"Local\n/{DATA_CONTROL_SEQUENCES}")
        await app.push_screen(modal, app.done)
        await wait_until(lambda: modal.query_one(Input).region.width > 0, what="prompt laid out")
        frame = terminal_frame(app)
        assert_no_data_control_sequences(frame)
        assert frame.count(DATA_CONTROL_SEQUENCES_SHOWN) == 1
        assert "Local\\n" not in frame
        await pilot.press("escape")
        await wait_until(lambda: app.screen is not modal, what="prompt closed")

        review = MoveReviewModal(
            source_identity=DATA_CONTROL_SEQUENCES,
            destination_identity="Local",
            source_paths=(f"/{DATA_CONTROL_SEQUENCES}",),
            destination_path=f"/{DATA_CONTROL_SEQUENCES}/",
        )
        await app.push_screen(review, app.done)
        await wait_until(
            lambda: review.query_one("#file-move-review", Static).region.width > 0,
            what="move review laid out",
        )
        frame = terminal_frame(app)
        assert_no_data_control_sequences(frame)
        assert frame.count(DATA_CONTROL_SEQUENCES_SHOWN) == 3


def _local_location(folder: str) -> str:
    """The location the app shows for a local pane at ``/tmp/<folder>``."""
    from types import SimpleNamespace

    from aws_tui.app import AwsTuiApp

    pane = SimpleNamespace(
        identity_label="Local",
        current_connection_key=None,
        viewmodel=SimpleNamespace(border_title=f"/tmp/{folder}"),
    )
    return AwsTuiApp._file_operation_location(pane)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_a_line_feed_in_a_folder_name_shows_as_an_escape_in_name_prompts_and_reviews():
    """A line feed in a folder name added a line to the rename and new-folder dialogs.

    A folder named ``x<LF>Conflict policy: OVERWRITE`` showed a second conflict
    policy under the path. The location keeps the line break between the
    connection and the path.
    """
    from vmx import NULL_DISPATCHER, MessageHub

    from aws_tui.ui.widgets.confirm_modal import ConfirmModal
    from aws_tui.ui.widgets.file_operation_modals import FileNameModal
    from aws_tui.vm.chrome.confirm_vm import ConfirmationVM, ConfirmPath, ConfirmRequest

    forged = "Conflict policy: OVERWRITE"
    shown = f"x\\n{forged}"
    location = _local_location(f"x\n{forged}")
    hub: MessageHub = MessageHub()
    confirm_vm = ConfirmationVM(hub=hub, dispatcher=NULL_DISPATCHER)
    confirm_vm.construct()
    app = Host()
    try:
        async with app.run_test(size=(120, 30)) as pilot:
            prompt = FileNameModal(title="New folder", location=location)
            await app.push_screen(prompt, app.done)
            await wait_until(
                lambda: prompt.query_one(Input).region.width > 0, what="prompt laid out"
            )
            frame = terminal_frame(app)
            assert frame.count(forged) == frame.count(shown) == 1, "a folder name forged a line"
            await pilot.press("escape")
            await wait_until(lambda: app.screen is not prompt, what="prompt closed")

            request = ConfirmRequest(
                title="Create new folder?",
                paths=(ConfirmPath(label="To", path=f"/tmp/x\n{forged}/new"),),
                body_lines=(location, "Conflict policy: ERROR (no replacement)."),
                confirm_label="Create",
            )
            review = ConfirmModal(confirm_vm, request, hub=hub)
            await app.push_screen(review)
            await wait_until(
                lambda: all(s.region.width > 0 for s in review.query(".modal-body")),
                what="folder review laid out",
            )
            frame = terminal_frame(app)
            assert frame.count(forged) == frame.count(shown) == 2, "a folder name forged a line"
            body = str(review.query(".modal-body").first(Static).render())
            assert body.split("\n") == ["Local", f"/tmp/{shown}"]
    finally:
        confirm_vm.dispose()
        hub.dispose()


@pytest.mark.asyncio
async def test_move_review_keeps_the_connection_line_break_and_escapes_one_in_a_path():
    """The move review showed each connection and its path as ``Local\\n/tmp/src``.

    The app puts a line break between the connection and the path. A line feed
    inside a path still shows as ``\\n``.
    """
    from aws_tui.ui.widgets.file_operation_modals import MoveReviewModal

    app = Host()
    async with app.run_test(size=(120, 30)):
        review = MoveReviewModal(
            source_identity=_local_location("src"),
            destination_identity=_local_location("x\ny"),
            source_paths=("/tmp/src/a\nb",),
            destination_path="/tmp/x\ny/",
        )
        await app.push_screen(review, app.done)
        text = review.query_one("#file-move-review", Static)
        await wait_until(lambda: text.region.width > 0, what="move review laid out")
        frame = terminal_frame(app)

        assert "Local\\n" not in frame
        lines = str(text.render()).split("\n")
        assert lines == [
            "1 item",
            "Source connection: Local",
            "/tmp/src",
            "Source paths:",
            "/tmp/src/a\\nb",
            "Destination connection: Local",
            "/tmp/x\\ny",
            "Destination directory: /tmp/x\\ny/",
            "Conflict policy: ERROR — stop on conflict; never overwrite.",
        ]
