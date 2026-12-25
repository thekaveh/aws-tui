"""TransfersOverlay — top-right floating box listing in-progress transfers.

Each :class:`TransferVM` in :class:`TransfersVM` gets one
:class:`TransferRowWidget`: a card with a state-colored left bar
(``$accent`` running / ``$success`` done / ``$danger`` failed),
title row, destination row, custom 10-cell progress bar + cancel chip,
and a meta row (bytes done/total + speed + eta).

Wiring: the overlay docks on the ``notifications`` layer (same one
ToastStack uses) so it floats above the dual-pane without taking flow
space. It binds to :attr:`TransfersVM.on_property_changed` (and to the
history VM's), never to the shared hub. A burst of changes schedules one
rebuild, which removes rows that are no longer shown and mounts the new
ones in one call. Each row binds to its own :class:`TransferVM`.
"""

from __future__ import annotations

import math
import os
from collections.abc import Callable
from typing import ClassVar, Literal

from reactivex.abc import DisposableBase
from textual.app import ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Horizontal, VerticalScroll
from textual.css.query import NoMatches
from textual.events import Key
from textual.widget import Widget
from textual.widgets import Button, Static
from vmx import Message, MessageHub

from aws_tui.ui.control_chars import escape_controls
from aws_tui.ui.formatters import humanize_bytes
from aws_tui.ui.widgets._deferred_refresh import requeue_pending_refresh_on_screen_change
from aws_tui.vm.file_manager.transfer_history_vm import TransferHistoryVM
from aws_tui.vm.file_manager.transfer_vm import TransferState, TransferVM
from aws_tui.vm.file_manager.transfers_vm import TransfersVM

# Seconds a completed/failed/cancelled transfer stays visible before it
# fades out. Long enough that the user notices completion; short enough
# that the box doesn't accumulate cruft. $AWS_TUI_TRANSFER_LINGER sets it; it
# is read once at import, and an invalid, negative or non-finite value uses
# the default. 0 removes a finished row after the next refresh.
_DEFAULT_LINGER_SECONDS = 3.0


def _read_linger_seconds() -> float:
    try:
        value = float(os.environ.get("AWS_TUI_TRANSFER_LINGER", _DEFAULT_LINGER_SECONDS))
    except (TypeError, ValueError):
        return _DEFAULT_LINGER_SECONDS
    return value if math.isfinite(value) and value >= 0 else _DEFAULT_LINGER_SECONDS


_LINGER_SECONDS = _read_linger_seconds()

#: Width of the custom progress bar in cells.
_BAR_CELLS: int = 10
_BAR_FILLED: str = "▰"  # ▰
_BAR_EMPTY: str = "▱"  # ▱


class _TransferCancelButton(Button):
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("enter", "press", show=False),
        Binding("space", "press", show=False),
    ]

    def __init__(self, *, disabled: bool) -> None:
        super().__init__(
            "x",
            id="cancel-btn",
            classes="transfer-cancel",
            compact=True,
            flat=True,
            tooltip="Cancel transfer",
            disabled=disabled,
        )


class _TransferHistoryButton(Button):
    """History or Recovery. Enter and Space both open it, as on the cancel control."""

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("enter", "press", show=False),
        Binding("space", "press", show=False),
    ]


def _last_segment(uri: str) -> str:
    """Shorten a label to just the trailing path segment for the overlay."""
    cleaned = uri.rstrip("/")
    if not cleaned or "/" not in cleaned:
        return cleaned or "?"
    return cleaned.rsplit("/", 1)[-1]


def _format_eta(seconds: float | None) -> str:
    """Human-readable mm:ss / h:mm:ss for the ETA cell."""
    if seconds is None:
        return "--:--"
    total = int(seconds)
    if total < 0:
        return "--:--"
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def _state_class(state: TransferState) -> str:
    """CSS modifier class corresponding to a transfer state."""
    return {
        TransferState.PENDING: "-pending",
        TransferState.RUNNING: "-running",
        TransferState.COMPLETED: "-done",
        TransferState.SKIPPED: "-cancelled",
        TransferState.FAILED: "-failed",
        TransferState.CANCELLED: "-cancelled",
    }.get(state, "-pending")


class TransferRowWidget(Widget):
    """One card-style row inside the overlay — bound to a :class:`TransferVM`.

    Binds to :attr:`TransferVM.on_property_changed`, the transfer's own
    Observable, so the bar / meta line / state class refresh without
    rebuilding the row. Deliberately NOT a hub subscriber: a hub filter per
    row made every message in the app cost one callback per row.
    """

    DEFAULT_CSS = """
    TransferRowWidget {
        height: 5;
        width: 100%;
        padding: 0 1;
        border-left: thick transparent;
    }
    TransferRowWidget > .transfer-title-row {
        height: 1;
        width: 100%;
        layout: horizontal;
    }
    TransferRowWidget > .transfer-dest-row {
        height: 1;
        width: 100%;
    }
    TransferRowWidget > .transfer-bar-row {
        height: 1;
        width: 100%;
        layout: horizontal;
    }
    TransferRowWidget > .transfer-meta-row {
        height: 1;
        width: 100%;
        layout: horizontal;
    }
    TransferRowWidget .transfer-name { width: 1fr; }
    TransferRowWidget .transfer-state-word { width: auto; text-align: right; }
    TransferRowWidget .transfer-bar { width: 1fr; }
    TransferRowWidget .transfer-cancel {
        width: 5;
        min-width: 5;
        height: 1;
        min-height: 1;
        text-align: center;
        margin: 0 0 0 1;
        padding: 0;
        border: none;
    }
    TransferRowWidget .transfer-bytes { width: 1fr; }
    TransferRowWidget .transfer-rate { width: auto; text-align: right; }
    """

    def __init__(self, transfer_vm: TransferVM) -> None:
        super().__init__(classes=f"transfer-row {_state_class(transfer_vm.state)}")
        self._vm: TransferVM = transfer_vm
        self._vm_sub: DisposableBase | None = None

    @property
    def transfer_vm(self) -> TransferVM:
        return self._vm

    def on_key(self, event: Key) -> None:
        if self.has_focus and event.key in {"enter", "space"}:
            # Exact session inspection focuses the card, never its cancel chip.
            event.stop()
            event.prevent_default()

    def compose(self) -> ComposeResult:
        with Horizontal(classes="transfer-title-row"):
            yield Static(self._name_text(), classes="transfer-name", markup=False)
            yield Static(self._state_word(), classes="transfer-state-word", markup=False)
        yield Static(self._dest_text(), classes="transfer-dest-row", markup=False)
        with Horizontal(classes="transfer-bar-row"):
            yield Static(self._bar_text(), classes="transfer-bar", markup=False)
            yield _TransferCancelButton(disabled=self._vm.is_finished)
        with Horizontal(classes="transfer-meta-row"):
            yield Static(self._bytes_text(), classes="transfer-bytes", markup=False)
            yield Static(self._rate_text(), classes="transfer-rate", markup=False)

    def on_mount(self) -> None:
        self._vm_sub = self._vm.on_property_changed.subscribe(on_next=self._on_vm_property_changed)

    def on_unmount(self) -> None:
        if self._vm_sub is not None:
            self._vm_sub.dispose()
            self._vm_sub = None

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id != "cancel-btn" or self._vm.is_finished:
            return
        event.stop()
        self._vm.cancel_command.execute()

    def _on_vm_property_changed(self, property_name: str) -> None:
        if property_name != "state":
            return
        # Refresh state-class modifier and the four lines.
        self._sync_state_class()
        self._refresh_lines()

    def _refresh_lines(self) -> None:
        try:
            self.query_one(".transfer-name", Static).update(self._name_text())
            self.query_one(".transfer-state-word", Static).update(self._state_word())
            self.query_one(".transfer-dest-row", Static).update(self._dest_text())
            self.query_one(".transfer-bar", Static).update(self._bar_text())
            self.query_one(".transfer-bytes", Static).update(self._bytes_text())
            self.query_one(".transfer-rate", Static).update(self._rate_text())
            cancel = self.query_one("#cancel-btn", Button)
            owner_screen = cancel.screen
            if owner_screen.focused is cancel and self._vm.is_finished:
                # Focus flags/events and Widget.focus() are deferred. Anchor
                # synchronously before disabling so a queued Enter cannot
                # reach a neighbor or the pane. Use the owning screen only:
                # background completion must not steal an active modal.
                overlay = next(
                    (node for node in self.ancestors if isinstance(node, TransfersOverlay)), None
                )
                if overlay is not None:
                    owner_screen.set_focus(overlay, scroll_visible=False)
            cancel.disabled = self._vm.is_finished
        except NoMatches:
            return

    def _sync_state_class(self) -> None:
        for cls in ("-pending", "-running", "-done", "-failed", "-cancelled"):
            self.remove_class(cls)
        self.add_class(_state_class(self._vm.state))

    def _name_text(self) -> str:
        return escape_controls(_last_segment(self._vm.model.source_label))

    def _dest_text(self) -> str:
        # Show the FULL destination URL (with scheme) rather than just
        # the trailing segment. The trailing segment is usually
        # identical to the source name, making the row ambiguous —
        # showing "s3://bucket/path/Snowpiercer" is unambiguous about
        # where the file is going. Long URLs are truncated with
        # ellipsis by the per-theme CSS (`text-wrap: nowrap;
        # text-overflow: ellipsis` on `.transfer-dest-row`).
        return f"→ {escape_controls(self._vm.model.destination_label)}"

    def _state_word(self) -> str:
        state = self._vm.state
        pct = self._percentage()
        if state is TransferState.RUNNING:
            return f"↑ {pct}%" if pct is not None else "↑ ..."
        if state is TransferState.COMPLETED:
            return "✓ done"
        if state is TransferState.SKIPPED:
            return "skipped"
        if state is TransferState.FAILED:
            return "✗ failed"
        if state is TransferState.CANCELLED:
            return "⊘ cancelled"
        return "..."

    def _bar_text(self) -> str:
        # Terminal states drive the bar directly so we never show an
        # empty bar on a done/failed/cancelled transfer just because
        # the underlying entry had no bytes_total (e.g. a directory
        # copy where LocalFS doesn't populate dir size).
        state = self._vm.state
        if state is TransferState.COMPLETED:
            return _BAR_FILLED * _BAR_CELLS
        pct = self._percentage()
        if pct is None:
            return _BAR_EMPTY * _BAR_CELLS
        filled = round(pct / 100.0 * _BAR_CELLS)
        filled = max(0, min(filled, _BAR_CELLS))
        return (_BAR_FILLED * filled) + (_BAR_EMPTY * (_BAR_CELLS - filled))

    def _bytes_text(self) -> str:
        done = self._vm.model.bytes_done
        total = self._vm.model.bytes_total
        state = self._vm.state
        # Terminal-state messaging is honest about what we know:
        # COMPLETED with no total → "✓ done"; SKIPPED / FAILED /
        # CANCELLED with no progress → just the state word (the bar +
        # left bar already convey what happened).
        if state is TransferState.COMPLETED and (total is None or total <= 0):
            return "✓ done"
        if state in (TransferState.SKIPPED, TransferState.FAILED, TransferState.CANCELLED) and (
            total is None or total <= 0
        ):
            return ""
        if total is None or total <= 0:
            return f"{humanize_bytes(done)} · streaming…"
        return f"{humanize_bytes(done)} / {humanize_bytes(total)}"

    def _rate_text(self) -> str:
        if self._vm.is_finished:
            return ""
        speed = self._vm.current_speed
        eta = self._vm.current_eta
        if speed is None:
            return ""
        speed_str = f"{humanize_bytes(int(speed))}/s"
        eta_str = _format_eta(eta)
        return f"{speed_str} · {eta_str}"

    def _percentage(self) -> int | None:
        total = self._vm.model.bytes_total
        if total is None or total <= 0:
            return None
        return int(self._vm.model.bytes_done / total * 100)


class TransfersOverlay(Widget, can_focus=True):
    """Top-right floating box that aggregates active + recently-finished
    transfers."""

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("escape", "leave_controls", "Return to service", show=False, priority=True),
    ]

    DEFAULT_CSS = """
    TransfersOverlay {
        layer: notifications;
        dock: right;
        offset: 0 2;
        width: 44;
        height: auto;
        max-height: 60%;
        padding: 1 0;
    }
    TransfersOverlay #transfers-history-controls { height: 1; padding: 0 1; }
    TransfersOverlay #transfers-history-controls Button {
        width: 1fr;
        min-width: 9;
        height: 1;
        min-height: 1;
        border: none;
        padding: 0;
    }
    TransfersOverlay.-hidden { display: none; }
    TransfersOverlay #transfers-overlay-inner {
        width: 100%;
        height: 1fr;
        min-height: 1;
    }
    TransfersOverlay #transfers-overlay-title {
        height: 1;
        width: 100%;
        padding: 0 2;
        text-style: bold;
    }
    """

    def __init__(
        self,
        vm: TransfersVM,
        *,
        hub: MessageHub[Message],
        id: str | None = None,
        classes: str | None = None,
        history_vm: TransferHistoryVM | None = None,
        open_history: Callable[[Literal["history", "recovery"]], None] | None = None,
        restore_focus: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(id=id, classes=classes)
        self._vm: TransfersVM = vm
        self._history_vm = history_vm
        self._open_history = open_history
        self._restore_focus = restore_focus
        # Retained, not subscribed to: the overlay and its rows bind to their
        # view models' own Observables. The hub stays on the signature because
        # every call site threads it through.
        self._hub: MessageHub[Message] = hub
        self._vm_subs: list[DisposableBase] = []
        # Rows by transfer id, in mount order. A handle map for the rebuild, so
        # it never walks the DOM; each row owns its appearance via its binding.
        self._row_by_id: dict[str, TransferRowWidget] = {}
        # One rebuild per burst: set when a rebuild is queued, cleared when it starts.
        self._rebuild_scheduled: bool = False
        self._expired_ids: set[str] = set()
        self._inspected_transfer_id: str | None = None
        # Tracks transfer ids whose linger timer is currently armed
        # but hasn't fired yet. Without this, every ``_rebuild`` call
        # would re-arm a fresh ``set_timer`` for the same id (the
        # early-return on ``_expired_ids`` only catches state AFTER
        # the timer has fired). A rapid sequence of rebuilds would
        # spawn a fan of independent timers all expiring at staggered
        # offsets.
        self._pending_linger_ids: set[str] = set()

    @property
    def vm(self) -> TransfersVM:
        return self._vm

    def compose(self) -> ComposeResult:
        yield Static("▌ TRANSFERS", id="transfers-overlay-title", markup=False)
        yield VerticalScroll(id="transfers-overlay-inner")
        if self._history_vm is not None:
            with Horizontal(id="transfers-history-controls"):
                yield _TransferHistoryButton(
                    "History", id="transfer-history-open", compact=True, flat=True
                )
                yield _TransferHistoryButton(
                    "Recovery", id="transfer-recovery-open", compact=True, flat=True
                )

    async def on_mount(self) -> None:
        self._vm_subs.append(
            self._vm.on_property_changed.subscribe(on_next=self._on_vm_property_changed)
        )
        if self._history_vm is not None:
            self._vm_subs.append(
                self._history_vm.on_property_changed.subscribe(
                    on_next=self._on_history_property_changed
                )
            )
        requeue_pending_refresh_on_screen_change(
            self, lambda: self._rebuild_scheduled, self._rebuild_if_still_pending
        )
        await self._rebuild()

    def on_unmount(self) -> None:
        for subscription in self._vm_subs:
            subscription.dispose()
        self._vm_subs.clear()
        # The rows leave the DOM with the overlay.
        self._row_by_id.clear()
        self._rebuild_scheduled = False

    def on_resize(self) -> None:
        if self.is_mounted:
            self.call_after_refresh(self._fit_content_height)
            self.call_after_refresh(self._reveal_focused_transfer)

    def _fit_content_height(self) -> None:
        if not self.is_attached or self.has_class("-hidden"):
            return
        container = self.query_one("#transfers-overlay-inner", VerticalScroll)
        # A fractional viewport fills the height cap even with one or no
        # cards. Fit measured content and fixed chrome first; max-height
        # still bounds large batches and leaves the viewport scrollable.
        chrome_height = sum(
            child.outer_size.height for child in self.children if child is not container
        )
        card_height = sum(child.outer_size.height for child in container.children)
        self.styles.height = max(1, card_height) + chrome_height + self.styles.gutter.height

    def _reveal_focused_transfer(self) -> None:
        if not self.is_attached:
            return
        focused = self.screen.focused
        container = self.query_one("#transfers-overlay-inner", VerticalScroll)
        if focused is not None and container in focused.ancestors:
            container.scroll_to_widget(focused, animate=False, immediate=True)

    def _on_vm_property_changed(self, property_name: str) -> None:
        if property_name == "transfers":
            self._schedule_rebuild()

    def _on_history_property_changed(self, property_name: str) -> None:
        if property_name in {"load_state", "error_text", "records", "inspection"}:
            self._schedule_rebuild()

    async def _rebuild_if_still_pending(self) -> None:
        """Run the re-queued rebuild only if the original callback was really lost."""
        if self._rebuild_scheduled:
            await self._run_scheduled_rebuild()

    def _schedule_rebuild(self) -> None:
        """Queue one rebuild for a burst of changes.

        Each progress message changes ``transfers``. A rebuild per change made
        300 queued transfers take seconds to show; the queued rebuild reads
        the view model when it runs, so one covers every change before it.
        """
        if self._rebuild_scheduled:
            return
        self._rebuild_scheduled = self.call_after_refresh(self._run_scheduled_rebuild)

    async def _run_scheduled_rebuild(self) -> None:
        self._rebuild_scheduled = False
        await self._rebuild()

    async def _rebuild(self) -> None:
        represented_ids = {transfer.id for transfer in self._vm.transfers}
        self._expired_ids.intersection_update(represented_ids)
        if self._inspected_transfer_id not in represented_ids:
            self._inspected_transfer_id = None
        try:
            container = self.query_one("#transfers-overlay-inner", VerticalScroll)
        except NoMatches:
            return

        visible: dict[str, TransferVM] = {}
        for t in self._vm.transfers:
            if t.id in self._expired_ids and t.id != self._inspected_transfer_id:
                continue
            if t.is_active or t.state is TransferState.PENDING:
                visible[t.id] = t
            elif t.is_finished:
                visible[t.id] = t
                self._arm_linger(t.id)

        # Update the handle map before any await, so a rebuild that runs while
        # this one awaits neither mounts a row twice nor removes one twice.
        stale = [
            row
            for transfer_id, row in self._row_by_id.items()
            if visible.get(transfer_id) is not row.transfer_vm
        ]
        for row in stale:
            del self._row_by_id[row.transfer_vm.id]
        added = [TransferRowWidget(t) for t in visible.values() if t.id not in self._row_by_id]
        for row in added:
            self._row_by_id[row.transfer_vm.id] = row
        if stale:
            await container.remove_children(stale)
        if added:
            # One mount call: a mount per row schedules a style update over all
            # displayed children each time, which is quadratic (see #227).
            await container.mount(*added)
        for row in self._row_by_id.values():
            inspected = row.transfer_vm.id == self._inspected_transfer_id
            if row.can_focus != inspected:
                row.can_focus = inspected

        if visible or (self._history_vm is not None and self._history_vm.records):
            self.remove_class("-hidden")
            self.call_after_refresh(self._fit_content_height)
        else:
            focused = self.app.focused
            if focused is not None and self in focused.ancestors_with_self:
                self.action_leave_controls()
            self.add_class("-hidden")

    def _enabled_controls(self) -> list[Button]:
        return [button for button in self.query(Button) if not button.disabled]

    def focus_controls(self) -> bool:
        """Enter active cancellation controls through the command palette."""
        if self.has_class("-hidden"):
            return False
        button = next(
            (button for button in self._enabled_controls() if button.has_class("transfer-cancel")),
            None,
        )
        if button is None:
            return False
        button.focus()
        return True

    def cycle_controls(self, *, reverse: bool = False) -> None:
        controls = self._enabled_controls()
        focused = self.app.focused
        if focused not in controls:
            if controls:
                controls[-1 if reverse else 0].focus()
            else:
                self.action_leave_controls()
            return
        index = controls.index(focused) + (-1 if reverse else 1)
        if 0 <= index < len(controls):
            controls[index].focus()
        else:
            self.action_leave_controls()

    def activate_focused(self) -> None:
        focused = self.app.focused
        if isinstance(focused, Button) and focused in self._enabled_controls():
            focused.press()

    def action_leave_controls(self) -> None:
        self._inspected_transfer_id = None
        self._schedule_rebuild()
        if self._restore_focus is not None:
            self._restore_focus()
        else:
            self.app.set_focus(None)

    async def reveal_session_transfer(self, transfer_id: str) -> bool:
        """Reveal an exact retained session card without a history read or mutation.

        Inspection temporarily overrides visual linger expiry, not retention.
        Escape releases inspection and the existing expiry state applies again.
        """
        retained = next(
            (transfer for transfer in self._vm.transfers if transfer.id == transfer_id), None
        )
        if retained is None:
            return False
        self._inspected_transfer_id = transfer_id
        await self._rebuild()
        row = next(
            (row for row in self.query(TransferRowWidget) if row.transfer_vm is retained),
            None,
        )
        if (
            row is None
            or self._inspected_transfer_id != transfer_id
            or not any(transfer is retained for transfer in self._vm.transfers)
        ):
            if self._inspected_transfer_id == transfer_id:
                self._inspected_transfer_id = None
                self._schedule_rebuild()
            return False
        row.focus()
        self.call_after_refresh(self._reveal_focused_transfer)
        return True

    def open_history(self, mode: Literal["history", "recovery"] = "history") -> None:
        """Keyboard/palette bridge remains usable even when the overlay is empty."""
        if self._open_history is not None:
            self._open_history(mode)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id in {"transfer-history-open", "transfer-recovery-open"}:
            event.stop()
            self.action_leave_controls()
            self.open_history(
                "recovery" if event.button.id == "transfer-recovery-open" else "history"
            )

    def _arm_linger(self, transfer_id: str) -> None:
        """Schedule ``transfer_id`` to expire from the overlay after the
        configured linger interval. Idempotent on repeat calls."""
        if transfer_id in self._expired_ids:
            return
        if transfer_id in self._pending_linger_ids:
            # A previous ``_rebuild`` already armed a timer for this id
            # — let it ride. Without this guard the docstring's
            # "idempotent" claim was a lie: every ``_rebuild`` for a
            # finished transfer queued a fresh timer, so a fan of
            # them all fired at staggered offsets.
            return
        self._pending_linger_ids.add(transfer_id)

        def _expire() -> None:
            self._pending_linger_ids.discard(transfer_id)
            self._expired_ids.add(transfer_id)
            self._schedule_rebuild()

        if _LINGER_SECONDS == 0:
            self.call_after_refresh(_expire)
        else:
            self.set_timer(_LINGER_SECONDS, _expire)


__all__ = ["TransferRowWidget", "TransfersOverlay"]
