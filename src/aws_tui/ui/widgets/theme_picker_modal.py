"""ThemePickerModal — keyboard-navigable theme picker.

Dedicated modal screen so the user can iterate themes with up/down/k/j
and apply with Enter (mouse still works too). Binds to the existing
:class:`ThemePickerVM`; each row mirrors a :class:`ThemeOptionVM`.

Binding strategy: every navigation key is declared **both** as a
``priority=True`` binding AND handled in :meth:`on_key` as
defense-in-depth. Textual checks priority bindings from the App down
(``App._check_bindings`` walks the binding chain *reversed*), so the
App's own priority bindings win: Up, Down and Enter reach this modal
through ``AwsTuiApp._consumed_by_modal`` (``action_move_up`` /
``action_move_down``) and ``AwsTuiApp.action_descend``
(``action_apply``). The default keymap binds printable keys and
Escape on the App without priority, so ``j`` / ``k`` / ``q`` / ``t``
and Escape reach the modal's own priority bindings first. The
:meth:`on_key` fallback covers the edge case where a key isn't
declared in the binding map.
"""

from __future__ import annotations

from typing import ClassVar

from reactivex.abc import DisposableBase
from textual.app import ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Vertical, VerticalScroll
from textual.events import Key
from textual.screen import ModalScreen
from textual.widgets import Static
from vmx import Message, MessageHub

from aws_tui.ui.widgets._subscriber import HubSubscriberMixin
from aws_tui.vm.chrome.theme_picker_vm import ThemeOptionVM, ThemePickerVM

_HELP_TEXT = "↑/↓ move · Enter apply · Esc close"


class _ThemeRow(HubSubscriberMixin, Static):
    """One selectable theme row. Owns no state — observes its
    :class:`ThemeOptionVM` for ``is_current`` and re-renders on change.

    Cursor highlight (the row the user is about to apply) is tracked by
    the modal via the ``-cursor`` CSS class — separate from
    ``is_current`` (the currently-applied theme)."""

    DEFAULT_CSS = """
    _ThemeRow {
        height: 1;
        padding: 0 2;
    }
    """

    def __init__(self, vm: ThemeOptionVM, *, hub: MessageHub[Message]) -> None:
        # User theme names come from file names, which may contain markup brackets.
        super().__init__(self._format(vm), markup=False)
        self._vm: ThemeOptionVM = vm
        self._hub: MessageHub[Message] = hub

    @property
    def theme_name(self) -> str:
        return self._vm.name

    @staticmethod
    def _format(vm: ThemeOptionVM) -> str:
        return f"  {vm.marker_glyph}  {vm.name}"

    def on_mount(self) -> None:
        self.subscribe_to_vm(
            hub=self._hub,
            vm=self._vm.inner,
            property_names=("is_current",),
            on_property_changed=self._on_property_changed,
        )

    def on_unmount(self) -> None:
        self.unsubscribe_from_vm()

    def _on_property_changed(self, property_name: str) -> None:
        if property_name == "is_current":
            self.update(self._format(self._vm))

    def set_cursor(self, value: bool) -> None:
        if value:
            self.add_class("-cursor")
        else:
            self.remove_class("-cursor")


class ThemePickerModal(ModalScreen[None]):
    """Modal that lets the user pick a theme by keyboard or mouse."""

    DEFAULT_CSS = """
    ThemePickerModal {
        align: center middle;
    }
    /* A failed preview replaces the help line. One line, so the layout stays. */
    ThemePickerModal #picker-help.-failed {
        text-wrap: nowrap;
        text-overflow: ellipsis;
    }
    """

    BINDINGS: ClassVar[list[BindingType]] = [
        # The App's priority bindings are checked first (Textual walks the
        # binding chain in reverse for priority lookups), so Up / Down / Enter
        # arrive through the App's forwarding to this modal's actions. These
        # priority bindings handle j / k / q / t and Escape, which the default
        # keymap binds on the App without priority.
        Binding("up,k", "move_up", "↑", show=False, priority=True),
        Binding("down,j", "move_down", "↓", show=False, priority=True),
        Binding("enter", "apply", "Apply", show=True, priority=True),
        Binding("escape,q,t", "close", "Close", show=True, priority=True),
    ]

    def __init__(self, *, picker: ThemePickerVM, hub: MessageHub[Message]) -> None:
        super().__init__()
        self._picker: ThemePickerVM = picker
        self._hub: MessageHub[Message] = hub
        names = [opt.name for opt in picker.options]
        try:
            self._cursor: int = names.index(picker.active_theme)
        except ValueError:
            self._cursor = 0
        self._original_theme: str = picker.active_theme
        self._rows: list[_ThemeRow] = []
        self._picker_sub: DisposableBase | None = None

    def compose(self) -> ComposeResult:
        with Vertical(id="picker-frame"):
            yield Static("Pick a theme", id="picker-title")
            with VerticalScroll():
                for opt in self._picker.options:
                    yield _ThemeRow(opt, hub=self._hub)
            # A failed preview shows here, and user theme names may contain markup brackets.
            yield Static(_HELP_TEXT, id="picker-help", markup=False)

    def on_mount(self) -> None:
        self._rows = list(self.query(_ThemeRow))
        self._sync_cursor_class()
        self._picker_sub = self._picker.on_property_changed.subscribe(
            on_next=self._on_picker_property_changed
        )
        self._sync_help_line()

    def on_unmount(self) -> None:
        if self._picker_sub is not None:
            self._picker_sub.dispose()
            self._picker_sub = None

    async def on_key(self, event: Key) -> None:
        """Defense-in-depth: if a priority-binding mismatch lets a key
        slip past the binding system, catch it here at the event layer."""
        if event.key in ("up", "k"):
            self._move_by(-1)
            event.stop()
        elif event.key in ("down", "j"):
            self._move_by(1)
            event.stop()
        elif event.key == "enter":
            self.action_apply()
            event.stop()

    def on_click(self, event: object) -> None:
        target = getattr(event, "control", None) or getattr(event, "widget", None)
        node: object | None = target
        while node is not None:
            if isinstance(node, _ThemeRow):
                self._picker.pick_theme_command.execute(node.theme_name)
                self.dismiss(None)
                return
            node = getattr(node, "parent", None)

    # ── Actions (non-parameterized so the action-router can dispatch them) ──

    def action_move_up(self) -> None:
        self._move_by(-1)

    def action_move_down(self) -> None:
        self._move_by(1)

    def action_apply(self) -> None:
        if not self._rows:
            self.dismiss(None)
            return
        row = self._rows[self._cursor]
        self._picker.pick_theme_command.execute(row.theme_name)
        self.dismiss(None)

    def action_close(self) -> None:
        # Esc: roll back to the theme that was active when the modal opened.
        if self._picker.active_theme != self._original_theme:
            self._picker.preview_command.execute(self._original_theme)
        self.dismiss(None)

    # ── Internal ────────────────────────────────────────────────────────────

    def _move_by(self, delta: int) -> None:
        if not self._rows:
            return
        new = max(0, min(self._cursor + delta, len(self._rows) - 1))
        if new == self._cursor:
            return
        self._cursor = new
        self._sync_cursor_class()
        # Live-preview the cursored theme so the user sees what they'd
        # commit. Esc (action_close) restores _original_theme.
        self._picker.preview_command.execute(self._rows[self._cursor].theme_name)

    def _on_picker_property_changed(self, property_name: str) -> None:
        if property_name == "preview_failure":
            self._sync_help_line()

    def _sync_help_line(self) -> None:
        # The picker dims the failure toast behind it, so show the failure here too.
        # Called from on_mount and from the VM subscription, which lives from
        # on_mount to on_unmount, so the help line always exists here.
        failure = self._picker.preview_failure
        help_line = self.query_one("#picker-help", Static)
        help_line.update(failure or _HELP_TEXT)
        help_line.set_class(bool(failure), "-failed")

    def _sync_cursor_class(self) -> None:
        for i, row in enumerate(self._rows):
            row.set_cursor(i == self._cursor)
        # Mount and theme previews can change layout. Reveal the current row
        # after refresh, rather than using stale geometry or a queued old row.
        self.call_after_refresh(self._reveal_cursor)

    def _reveal_cursor(self) -> None:
        if self.is_mounted and self.app.screen is self and self._rows:
            self._rows[self._cursor].scroll_visible(animate=False, immediate=True)


__all__ = ["ThemePickerModal"]
