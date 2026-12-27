r"""ConfirmModal screen bound to :class:`ConfirmationVM`.

Custom-styled, bound-box modal with title + body lines + confirm/cancel
"buttons". The buttons are Static widgets (not :class:`Button`) because
the Textual default Button ships with heavy built-in CSS (ansi colors,
``\$border-blurred``, etc.) that fights theme overrides and makes the
labels overflow on narrow widths. Static + a small CSS class gives us
predictable layout + clean theme adoption.

Enter commits the focused button and Esc cancels. ``AwsTuiApp`` binds Enter,
Up, Down, Tab and Backspace at priority, so it routes those keys:
``action_descend`` presses the focused ``ModalButton`` (the press arrives here
as a ``Click``) or else calls ``action_commit_focused``; Tab and Shift+Tab call
``focus_next`` / ``focus_previous``; Backspace cancels; and
``AwsTuiApp._consumed_by_modal`` swallows a key that the modal has no handler
for, such as Up and Down. Left, Right and Esc reach this screen's own bindings:
``action_focus_prev`` / ``action_focus_next`` and ``action_cancel``.
"""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from typing import Any, Literal, TypeVar

from textual.app import App, ComposeResult
from textual.containers import Container, Horizontal
from textual.events import Click, DescendantFocus
from textual.screen import ModalScreen
from textual.widget import Widget
from textual.widgets import Static
from vmx import (
    DialogService,
    Dispatcher,
    FileFilter,
    Message,
    MessageHub,
    ModalVM,
    NotificationSeverity,
)

from aws_tui.ui.control_chars import escape_controls
from aws_tui.ui.widgets.modal_button import ModalButton as _ModalButton
from aws_tui.vm.chrome.confirm_vm import ConfirmationVM, ConfirmRequest

T = TypeVar("T")


class ConfirmModal(ModalScreen[bool]):
    """Yes/no modal driven by the VM's RelayCommands.

    Arrow-key nav: ``Left`` / ``Right`` (also ``Tab`` / ``Shift+Tab``)
    swap the focused button between Cancel and Confirm. ``Enter``
    commits whichever side is currently focused; ``Escape`` always
    cancels. The focused button gets the ``-focused`` CSS class so
    themes can highlight it (default: bold-reverse).
    """

    BINDINGS = [  # noqa: RUF012
        ("escape", "cancel", "Cancel"),
        ("enter", "commit_focused", "Confirm"),
        ("left,shift+tab", "focus_prev", "←"),
        ("right,tab", "focus_next", "→"),
    ]

    def __init__(
        self,
        vm: ConfirmationVM,
        request: ConfirmRequest,
        *,
        hub: MessageHub[Message],
    ) -> None:
        super().__init__()
        self._vm: ConfirmationVM = vm
        self._request: ConfirmRequest = request
        self._hub: MessageHub[Message] = hub
        # One answer only: Enter can reach the action and the button's click for one keypress.
        self._answered = False
        # Default focus = the primary (confirm) button — matches the
        # most common case where the user is about to hit Enter to
        # accept. For danger dialogs we start on Cancel instead so a
        # reflex Enter doesn't nuke data.
        #
        # The class that lights up the button visually (``-focused``)
        # is NOT applied on mount — both buttons start looking
        # deselected. The user must press an arrow key or Tab to make
        # the focus visible; hovering only paints the button. The logical
        # default is still kept here so a reflex Enter still routes
        # to the safe side without any navigation, but it doesn't
        # paint a "this button is selected" border at mount time
        # which the user found confusing because two buttons read
        # as "both selected" at a glance.
        self._focused_button_id: str = "cancel" if request.danger else "confirm"
        self._focus_visible: bool = False
        # Becomes True once the mount-time focus lands on the logical default;
        # Textual's automatic first focus may land on another button before it.
        self._mount_focus_settled = False
        if request.danger:
            self.add_class("-danger")

    @property
    def vm(self) -> ConfirmationVM:
        return self._vm

    @property
    def request(self) -> ConfirmRequest:
        return self._request

    def compose(self) -> ComposeResult:
        with Container():
            # ``markup=False`` on the title too — callers like
            # s3_connections_panel build titles via
            # ``f"Delete connection {name!r}?"`` where ``name`` can
            # come from a config.toml that allows quoted bracketed
            # keys (``[connections."minio[v2]"]``). R24 caught
            # body_lines and path; the title was the asymmetric
            # holdout.
            # ``escape_controls`` on every value too: a crafted first target
            # of a delete could move the cursor and rewrite the title.
            yield Static(escape_controls(self._request.title), classes="modal-title", markup=False)
            # ``markup=False`` on every user-/path-controlled Static.
            # Real filenames and S3 keys legally contain ``[`` and
            # ``]`` (``releases[2025].tar.gz``, ``report[draft].pdf``,
            # ``array[0].json``) which Rich would parse as style tags.
            # Without the guard the very next copy/delete confirmation
            # on such a name crashes the modal AND leaves the
            # ``ConfirmationVM.ask`` future un-resolved (the
            # caller's await never returns). body_lines also gets
            # the guard as defense-in-depth — call sites may surface
            # service messages with bracketed content (S3 error
            # quotations, ARNs, etc.) that we don't fully control.
            for path_entry in self._request.paths:
                label = escape_controls(path_entry.label)
                yield Static(label, classes="modal-path-label", markup=False)
                path = escape_controls(path_entry.path)
                yield Static(path, classes="modal-path-value", markup=False)
            for line in self._request.body_lines:
                # A body line may hold a line break on purpose: the rename
                # confirmation shows the connection above the path.
                body = escape_controls(line, keep_newlines=True)
                yield Static(body, classes="modal-body", markup=False)
            footer_classes = "modal-footer -danger" if self._request.danger else "modal-footer"
            with Horizontal(classes=footer_classes):
                yield _ModalButton(
                    self._request.cancel_label,
                    button_id="cancel",
                )
                primary_classes = "-danger" if self._request.danger else "-primary"
                yield _ModalButton(
                    self._request.confirm_label,
                    button_id="confirm",
                    classes=primary_classes,
                )

    def on_mount(self) -> None:
        # Keep Textual's real keyboard focus aligned with the safe logical
        # default. The custom ``-focused`` class remains hidden until the user
        # navigates, so this does not reintroduce the old double-selection look.
        self._focus_button_widget()

    def focus_next(self, selector: str | type[Any] = "*") -> Widget | None:
        """Move real focus as Textual does, then show it as the dialog's choice.

        The app's priority Tab binding calls ``screen.focus_next()``, so the
        ``tab`` binding above never runs in the real app. Before, Tab moved real
        focus to Confirm while the dialog still showed no choice, and Enter
        pressed the focused Confirm button.
        """
        return self._show_focused_choice(super().focus_next(selector))

    def focus_previous(self, selector: str | type[Any] = "*") -> Widget | None:
        """Shift+Tab counterpart of :meth:`focus_next`."""
        return self._show_focused_choice(super().focus_previous(selector))

    def on_descendant_focus(self, event: DescendantFocus) -> None:
        """Show a choice that focus reached another way, such as a mouse press.

        A press on a button that is released elsewhere focuses it without a
        Click, and Enter then presses it. Focus events during mount are ignored
        until focus lands on the logical default, which stays hidden. Once a
        choice is shown, the user is navigating, so focus is always followed.

        Each button's focus event arrives late, from that button's own queue.
        An event for a button that no longer has focus is stale and is ignored:
        after two quick Tab keys it arrived after focus was back on Cancel.
        """
        widget = event.widget
        if widget is not self.focused or not isinstance(widget, _ModalButton):
            return
        if not self._focus_visible and widget.button_id == self._focused_button_id:
            self._mount_focus_settled = True
            return
        if self._mount_focus_settled or self._focus_visible:
            self._show_focused_choice(widget)

    def _show_focused_choice(self, widget: Widget | None) -> Widget | None:
        if isinstance(widget, _ModalButton):
            self._focus_visible = True
            self._focused_button_id = widget.button_id
            for button in self.query(_ModalButton):
                button.set_class(button is widget, "-focused")
        return widget

    def action_cancel(self) -> None:
        if self._answered:
            return
        self._answered = True
        self._vm.cancel_command.execute()
        self.dismiss(False)

    def action_confirm(self) -> None:
        if self._answered:
            return
        self._answered = True
        self._vm.confirm_command.execute()
        self.dismiss(True)

    def action_commit_focused(self) -> None:
        """Enter commits whichever button currently holds focus."""
        if self._focused_button_id == "confirm":
            self.action_confirm()
        else:
            self.action_cancel()

    def action_focus_next(self) -> None:
        # right / tab is directional — first press lands on the
        # RIGHT button (confirm) regardless of which side was the
        # logical default. The user pressing ``right`` clearly
        # wants the right button. Subsequent presses toggle.
        if not self._focus_visible:
            self._focus_visible = True
            self._focused_button_id = "confirm"
        else:
            self._focused_button_id = "confirm" if self._focused_button_id == "cancel" else "cancel"
        self._apply_focus_class()

    def action_focus_prev(self) -> None:
        # left / shift+tab — first press lands on the LEFT button
        # (cancel). Same toggle behaviour on subsequent presses.
        if not self._focus_visible:
            self._focus_visible = True
            self._focused_button_id = "cancel"
        else:
            self._focused_button_id = "confirm" if self._focused_button_id == "cancel" else "cancel"
        self._apply_focus_class()

    def on_click(self, event: Click) -> None:
        # Walk up from the click target to find the button (if any).
        node: object | None = event.widget if hasattr(event, "widget") else None
        while node is not None:
            if isinstance(node, _ModalButton):
                if node.button_id == "confirm":
                    self.action_confirm()
                else:
                    self.action_cancel()
                return
            node = getattr(node, "parent", None)

    def _apply_focus_class(self) -> None:
        # When focus isn't visible yet (mount + before any arrow
        # press) we strip the class from every button — both look
        # deselected. Once the user navigates, the focused button
        # gets the class.
        for btn in self.query(_ModalButton):
            if self._focus_visible and btn.button_id == self._focused_button_id:
                btn.add_class("-focused")
            else:
                btn.remove_class("-focused")
        self._focus_button_widget()

    def _focus_button_widget(self) -> None:
        for button in self.query(_ModalButton):
            if button.button_id == self._focused_button_id:
                button.focus()
                return


class TextualDialogService(DialogService):
    """VMx dialog host that presents confirmation VMs in Textual."""

    def __init__(
        self,
        app: App[Any],
        vm: ConfirmationVM,
        *,
        hub: MessageHub[Message],
    ) -> None:
        self._app = app
        self._vm = vm
        self._hub = hub

    async def pick_file_to_open(
        self,
        filter: FileFilter | None = None,
        title: str | None = None,
    ) -> str | None:
        return None

    async def pick_file_to_save(
        self,
        filter: FileFilter | None = None,
        title: str | None = None,
        suggested_name: str | None = None,
    ) -> str | None:
        return None

    async def confirm(self, message: str, title: str | None = None) -> bool:
        return await self._vm.ask(
            ConfirmRequest(title=title or "Confirm", body_lines=(message,)),
            dialog_service=self,
        )

    async def notify(
        self,
        message: str,
        title: str | None = None,
        severity: NotificationSeverity = NotificationSeverity.INFO,
    ) -> None:
        severity_map: dict[NotificationSeverity, Literal["information", "warning", "error"]] = {
            NotificationSeverity.INFO: "information",
            NotificationSeverity.WARNING: "warning",
            NotificationSeverity.ERROR: "error",
        }
        textual_severity = severity_map[severity]
        self._app.notify(message, title=title or "", severity=textual_severity)

    async def present(self, modal_vm: ModalVM[T]) -> T:
        request = self._vm.request
        if request is None:
            raise RuntimeError("confirmation request is not open")
        screen = ConfirmModal(self._vm, request, hub=self._hub)
        try:
            await self._app.push_screen(screen)
            return await modal_vm.wait_result()
        except asyncio.CancelledError:
            modal_vm.dispose()
            if screen in self._app.screen_stack:
                await screen.dismiss(False)
            raise


def ask_confirmation(
    app: App[Any],
    vm: ConfirmationVM,
    request: ConfirmRequest,
    *,
    hub: MessageHub[Message],
) -> Coroutine[Any, Any, bool]:
    """Ask ``vm`` to show ``request`` through a Textual dialog service.

    Returns the ``ConfirmationVM.ask`` coroutine itself. This is a plain
    function on purpose: an ``async def`` wrapper would add a frame to the
    awaiting chain that ``test_emr_cancellation`` inspects.
    """
    return vm.ask(request, dialog_service=TextualDialogService(app, vm, hub=hub))


async def ask_with_scratch_confirmation(
    app: App[Any],
    request: ConfirmRequest,
    *,
    hub: MessageHub[Message],
    dispatcher: Dispatcher,
) -> bool:
    """Ask through a one-shot ``ConfirmationVM``.

    ``ConfirmationVM.ask`` refuses a second open ask, so a caller that may run
    while the app-wide confirmation is open builds its own.
    """
    confirmation = ConfirmationVM(hub=hub, dispatcher=dispatcher)
    confirmation.construct()
    try:
        return await ask_confirmation(app, confirmation, request, hub=hub)
    finally:
        confirmation.dispose()


__all__ = [
    "ConfirmModal",
    "TextualDialogService",
    "ask_confirmation",
    "ask_with_scratch_confirmation",
]
