"""One-row command hints bound to :class:`HintLegendVM`."""

from __future__ import annotations

from collections import Counter
from inspect import isawaitable
from typing import cast

from reactivex.abc import DisposableBase
from rich.cells import cell_len
from textual.app import ComposeResult
from textual.containers import Horizontal
from textual.events import Click, Resize
from textual.widget import Widget
from textual.widgets import Static
from vmx import Message, MessageHub

from aws_tui.ui.actions import ActionDispatcher
from aws_tui.ui.widgets._deferred_refresh import requeue_pending_refresh_on_screen_change
from aws_tui.ui.widgets._worker import run_owned_awaitable
from aws_tui.vm.chrome.hint_legend_vm import HintAction, HintLegendVM


def _action_width(action: HintAction) -> int:
    return cell_len(f"[{action.key_label}] {action.action_label}") + 1


def _fit_actions(actions: tuple[HintAction, ...], width: int) -> tuple[HintAction, ...]:
    """Return the source-ordered action hints that fit in one row."""
    regular = tuple(action for action in actions if not action.overflow_only)
    if sum(_action_width(action) for action in regular) <= width:
        return regular

    visible = list(actions)
    protected_ids = {"app.command_palette", "app.quit"}

    while sum(_action_width(action) for action in visible) > width:
        tab_counts = Counter(action.key_label.casefold() for action in visible)
        removable = [
            (index, action)
            for index, action in enumerate(visible)
            if action.action_id not in protected_ids
        ]
        if not removable:
            break
        index, _action = min(
            removable,
            key=lambda item: (
                0
                if item[1].key_label.casefold() == "tab"
                and tab_counts[item[1].key_label.casefold()] > 1
                else 1,
                -item[1].priority,
                0 if not item[1].enabled else 1,
                -item[0],
            ),
        )
        visible.pop(index)

    return tuple(visible)


class _HintChip(Horizontal):
    """Content-sized, non-focusable presentation for one hint action."""

    can_focus = False

    def __init__(self, action: HintAction) -> None:
        disabled_suffix = " -disabled" if not action.enabled else ""
        key = Static(
            f"[{action.key_label}]",
            classes=f"hint-key{disabled_suffix}",
            markup=False,
        )
        label = Static(
            action.action_label,
            classes=f"hint-label{disabled_suffix}",
        )
        super().__init__(key, label, classes="hint-chip")
        self.action = action
        self._key = key
        self._label = label
        self.tooltip = action.tooltip

    def on_click(self, event: Click) -> None:
        event.stop()
        if event.button != 1 or not self.action.enabled or not self.display:
            return
        result = cast(ActionDispatcher, self.app).action_dispatch(self.action.action_id)
        if isawaitable(result):
            run_owned_awaitable(self.app, result, group=f"hint-action:{self.action.action_id}")

    def retire(self) -> None:
        """Remove this chip from layout and semantic queries before pruning."""
        self.display = False
        self.remove_class("hint-chip")
        self.tooltip = None
        self._key.update("")
        self._label.update("")


class HintLegend(Widget):
    """Bottom command legend that always renders as one compact row."""

    DEFAULT_CSS = """
    HintLegend {
        height: 3;
        min-height: 3;
        margin: 0 1 1 1;
        border-title-align: left;
    }
    HintLegend > #hint-strip {
        width: 1fr;
        height: 1;
        layout: horizontal;
        align: center middle;
        overflow: hidden hidden;
    }
    HintLegend .hint-chip {
        width: auto;
        min-width: 0;
        height: 1;
        margin-right: 1;
    }
    HintLegend .hint-chip:last-child {
        margin-right: 0;
    }
    HintLegend .hint-key {
        width: auto;
        height: 1;
        text-style: bold;
    }
    HintLegend .hint-key.-disabled {
        text-style: dim;
    }
    HintLegend .hint-label {
        width: auto;
        height: 1;
        padding-left: 1;
    }
    HintLegend .hint-label.-disabled {
        text-style: dim;
    }
    """

    def __init__(
        self,
        vm: HintLegendVM,
        *,
        hub: MessageHub[Message],
        id: str | None = None,
        classes: str | None = None,
    ) -> None:
        super().__init__(id=id, classes=classes)
        self._vm = vm
        # Retained, not subscribed to: the legend binds to the VM's own Observable.
        self._hub = hub
        self._vm_sub: DisposableBase | None = None
        self._rebuild_generation = 0
        self._rebuild_scheduled = False
        self._initialized = False
        self.border_title = "Commands"

    @property
    def vm(self) -> HintLegendVM:
        return self._vm

    def compose(self) -> ComposeResult:
        yield Horizontal(id="hint-strip")

    def on_mount(self) -> None:
        self._vm_sub = self._vm.on_property_changed.subscribe(on_next=self._on_vm_property_changed)
        requeue_pending_refresh_on_screen_change(
            self, lambda: self._rebuild_scheduled, self._rebuild_if_still_pending
        )
        self._request_rebuild()

    def on_unmount(self) -> None:
        self._rebuild_generation += 1
        self._rebuild_scheduled = False
        self._initialized = False
        if self._vm_sub is not None:
            self._vm_sub.dispose()
            self._vm_sub = None

    async def on_resize(self, _event: Resize) -> None:
        if not self._initialized:
            self._rebuild_generation += 1
            await self._rebuild_chips()
            return
        self._request_rebuild()

    def _on_vm_property_changed(self, property_name: str) -> None:
        if property_name == "actions":
            self._request_rebuild()

    def _all_actions(self) -> tuple[HintAction, ...]:
        return tuple(self._vm.actions) + tuple(self._vm.global_actions)

    def _request_rebuild(self) -> None:
        self._rebuild_generation += 1
        if self._initialized:
            self._schedule_rebuild()

    async def _rebuild_if_still_pending(self) -> None:
        """Run the re-queued rebuild only if the original callback was really lost."""
        if self._rebuild_scheduled:
            await self._rebuild_chips()

    def _schedule_rebuild(self) -> None:
        if self._rebuild_scheduled or not self.is_attached:
            return
        self._rebuild_scheduled = self.call_after_refresh(self._rebuild_chips)

    async def _rebuild_chips(self) -> None:
        if not self.is_attached:
            self._rebuild_scheduled = False
            return
        started_generation = self._rebuild_generation
        replacement_completed = False
        try:
            strip = self.query_one("#hint-strip", Horizontal)
            actions = _fit_actions(self._all_actions(), self.content_region.width)
            old_chips = tuple(child for child in strip.children if isinstance(child, _HintChip))
            async with strip.batch():
                mounted = strip.mount(*(_HintChip(action) for action in actions))
                for chip in old_chips:
                    chip.retire()
                removed = strip.remove_children(old_chips)

                await mounted
                await removed
            if not self.is_attached:
                return
            replacement_completed = True
            self._initialized = True
        finally:
            self._rebuild_scheduled = False
            if (
                self.is_attached
                and replacement_completed
                and started_generation != self._rebuild_generation
            ):
                self._schedule_rebuild()


__all__ = ["HintLegend"]
