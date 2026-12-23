"""CommandPalette modal screen bound to :class:`CommandPaletteVM`.

Renders as a centered overlay: a prompt-line input on top of a vertical
list of palette items. ``Up`` / ``Down`` move the selection; ``Enter``
executes; ``Esc`` closes.

The screen binds to :attr:`CommandPaletteVM.on_property_changed`. A new
filter result rebuilds the list; a cursor move only moves the highlight.
"""

from __future__ import annotations

from reactivex.abc import DisposableBase
from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Vertical
from textual.screen import ModalScreen
from textual.widgets import Input, Static
from vmx import Message, MessageHub

from aws_tui.vm.chrome.action_catalog import (
    ActionPresentation,
    format_effective_keys,
    literal_display,
    scope_label,
)
from aws_tui.vm.chrome.command_palette_vm import CommandPaletteVM, PaletteEntry


class CommandPaletteItem(Static):
    """Single row inside the command palette list."""

    action_id: str
    presentation: ActionPresentation

    def __init__(
        self,
        entry: PaletteEntry,
        *,
        active_service_id: str | None = None,
        is_selected: bool = False,
    ) -> None:
        self.action_id = entry.id
        self.presentation = entry
        classes = "palette-item" + (" -selected" if is_selected else "")
        text = Text(format_effective_keys(entry.effective_keys))
        text.append("  ")
        text.append(literal_display(entry.label))
        text.append("  " + scope_label(entry.service_ids, active_service_id), style="dim")
        super().__init__(text, classes=classes)


class CommandPalette(ModalScreen[None]):
    """Modal palette screen."""

    DEFAULT_CSS = """
    CommandPalette .palette-list {
        overflow-y: auto;
    }
    """

    BINDINGS = [  # noqa: RUF012 - Textual expects a class-level mutable
        ("escape", "close", "Close"),
        ("enter", "execute", "Execute"),
        ("up", "move_up", "Up"),
        ("down", "move_down", "Down"),
    ]

    def __init__(
        self,
        vm: CommandPaletteVM,
        *,
        hub: MessageHub[Message],
    ) -> None:
        super().__init__()
        self._vm: CommandPaletteVM = vm
        # Retained, not subscribed to: the screen binds to the VM's own Observable.
        self._hub: MessageHub[Message] = hub
        self._vm_sub: DisposableBase | None = None
        self._rebuild_scheduled: bool = False

    @property
    def vm(self) -> CommandPaletteVM:
        return self._vm

    def compose(self) -> ComposeResult:
        with Vertical(id="palette-container"):
            yield Static(":", classes="palette-prompt")
            yield Input(placeholder="type a command...", id="palette-input")
            yield Vertical(id="palette-list", classes="palette-list")

    async def on_mount(self) -> None:
        await self._rebuild_list()
        self._vm_sub = self._vm.on_property_changed.subscribe(on_next=self._on_vm_property_changed)
        self.query_one("#palette-input", Input).focus()

    def on_unmount(self) -> None:
        if self._vm_sub is not None:
            self._vm_sub.dispose()
            self._vm_sub = None

    def on_input_changed(self, event: Input.Changed) -> None:
        self._vm.filter_text = event.value

    # ── Actions ─────────────────────────────────────────────────────────────

    def action_close(self) -> None:
        self._vm.close_command.execute()
        self.dismiss(None)

    def action_execute(self) -> None:
        command = self._vm.execute_selected_command
        if not command.can_execute():
            return
        command.execute()
        if not self._vm.is_open:
            self.dismiss(None)

    def action_move_up(self) -> None:
        self._vm.move_selection_command.execute(-1)

    def action_move_down(self) -> None:
        self._vm.move_selection_command.execute(1)

    # ── Internal ────────────────────────────────────────────────────────────

    def _on_vm_property_changed(self, property_name: str) -> None:
        if property_name == "filtered_entries":
            self._schedule_rebuild()
        elif property_name == "selected_index":
            self.call_after_refresh(self._sync_selection)

    def _schedule_rebuild(self) -> None:
        if self._rebuild_scheduled:
            return
        self._rebuild_scheduled = self.call_after_refresh(self._run_scheduled_rebuild)

    async def _run_scheduled_rebuild(self) -> None:
        self._rebuild_scheduled = False
        await self._rebuild_list()

    def _sync_selection(self) -> None:
        """Move the highlight to the selected row; the rows stay mounted.

        Remounting every row for a cursor move cost about 50 ms of work per
        arrow press with 120 commands. A queued rebuild applies the selection
        itself, so this waits for it.
        """
        if self._rebuild_scheduled:
            return
        try:
            container = self.query_one("#palette-list", Vertical)
        except Exception:
            return
        selected = self._vm.selected_index
        for index, item in enumerate(container.children):
            item.set_class(index == selected, "-selected")
        self._scroll_selected_into_view()

    async def _rebuild_list(self) -> None:
        try:
            container = self.query_one("#palette-list", Vertical)
        except Exception:
            return
        await container.remove_children()
        entries = self._vm.filtered_entries
        selected = self._vm.selected_index
        if entries:
            await container.mount(
                *(
                    CommandPaletteItem(
                        entry,
                        active_service_id=self._vm.active_service_id,
                        is_selected=(idx == selected),
                    )
                    for idx, entry in enumerate(entries)
                )
            )
        self.call_after_refresh(self._scroll_selected_into_view)

    def _scroll_selected_into_view(self) -> None:
        if self.is_mounted:
            selected = next(iter(self.query(".palette-item.-selected")), None)
            if selected is not None:
                selected.scroll_visible(animate=False, immediate=True)


__all__ = ["CommandPalette", "CommandPaletteItem"]
