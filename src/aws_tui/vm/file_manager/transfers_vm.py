"""TransfersVM — composite of :class:`TransferVM` instances.

Subscribes to :class:`TransferProgressMessage` on the hub and updates the
matching :class:`TransferVM`. ``active_count`` is read by the app and by
``cancel_all``. Publishes "transfers" on the hub and on its own
:attr:`TransfersVM.on_property_changed`, which the overlay binds to; the overlay
reads each row's own model for its byte counts.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import reactivex as rx
from vmx import (
    CompositeVM,
    ConstructionStatus,
    Dispatcher,
    Message,
    MessageHub,
    PropertyChangedMessage,
    RelayCommand,
)

from aws_tui.vm._observable import ObserverSafeSubject, send_value_free
from aws_tui.vm.file_manager.transfer_vm import (
    TransferDirection,
    TransferModel,
    TransferState,
    TransferVM,
)
from aws_tui.vm.messages import TransferCancelRequestedMessage, TransferProgressMessage

if TYPE_CHECKING:
    from reactivex.abc import DisposableBase

_MAX_FINISHED_TRANSFERS = 100


class TransfersVM:
    """Composite + hub subscriber for active and finished transfers."""

    def __init__(
        self,
        *,
        hub: MessageHub[Message],
        dispatcher: Dispatcher,
    ) -> None:
        self._hub: MessageHub[Message] = hub
        self._dispatcher: Dispatcher = dispatcher
        self._disposed: bool = False

        self._inner: CompositeVM[TransferVM] = (
            CompositeVM[TransferVM]
            .builder()
            .name("transfers")
            .services(hub, dispatcher)
            .children(lambda: ())
            .auto_construct_on_add(True)
            .build()
        )

        self._cancel_all_command: RelayCommand = (
            RelayCommand.builder()
            .predicate(lambda: self.active_count > 0)
            .task(self._cancel_all)
            .build()
        )

        # Per-VM Observable: the overlay binds here instead of filtering the
        # shared hub, which carries every message in the app.
        self._on_property_changed: ObserverSafeSubject[str] = ObserverSafeSubject[str]()
        # Ids of finished transfers in the order they were seen to finish. The
        # rows keep their registration order; the trim uses this order.
        self._finish_order: dict[str, None] = {}

        self._subscription: DisposableBase = hub.messages.subscribe(on_next=self._on_message)

    # ── Properties ──────────────────────────────────────────────────────────

    @property
    def transfers(self) -> tuple[TransferVM, ...]:
        return tuple(self._rows())

    @property
    def active(self) -> tuple[TransferVM, ...]:
        return tuple(t for t in self._rows() if t.is_active or t.state == TransferState.PENDING)

    @property
    def finished(self) -> tuple[TransferVM, ...]:
        return tuple(t for t in self._rows() if t.is_finished)

    @property
    def finished_limit(self) -> int:
        """Retention bound for the session projection, independent of durable history."""
        return _MAX_FINISHED_TRANSFERS

    @property
    def active_count(self) -> int:
        return sum(1 for t in self._rows() if t.is_active or t.state == TransferState.PENDING)

    @property
    def cancel_all_command(self) -> RelayCommand:
        return self._cancel_all_command

    @property
    def on_property_changed(self) -> rx.Observable[str]:
        """Property names this VM publishes; today only ``transfers``."""
        return self._on_property_changed

    @property
    def status(self) -> ConstructionStatus:
        return self._inner.status

    @property
    def is_constructed(self) -> bool:
        return self._inner.is_constructed

    @property
    def name(self) -> str:
        return self._inner.name

    # ── Lifecycle ───────────────────────────────────────────────────────────

    def construct(self) -> None:
        self._inner.construct()

    def destruct(self) -> None:
        self._inner.destruct()

    def dispose(self) -> None:
        if self._disposed:
            return
        self._disposed = True
        self._subscription.dispose()
        self._cancel_all_command.dispose()
        self._on_property_changed.on_completed()
        self._on_property_changed.dispose()
        self._inner.dispose()

    # ── Public API ──────────────────────────────────────────────────────────

    def register(self, model: TransferModel) -> TransferVM:
        """Add a new transfer from a model; the caller-driven path."""
        existing = self._find(model.id)
        if existing is not None:
            return existing
        vm = TransferVM(model, hub=self._hub, dispatcher=self._dispatcher)
        return self.register_vm(vm)

    def register_vm(self, vm: TransferVM) -> TransferVM:
        """Register a pre-constructed :class:`TransferVM`.

        Lower-level primitive ``register(model)`` delegates to. Tests and
        snapshot harnesses use this directly to inject a TransferVM built
        with a custom clock (so ``current_speed`` / ``current_eta`` render
        deterministically). Idempotent on transfer-id collision — returns
        the existing VM and does NOT dispose the passed-in one (caller
        owns it in that case).
        """
        existing = self._find(vm.id)
        if existing is not None:
            return existing
        self._inner.append(vm)
        self._notify_transfers()
        self._trim_finished()
        return vm

    def cancel(self, transfer_id: str) -> None:
        target = self._find(transfer_id)
        if target is None:
            return
        target.cancel_command.execute()
        self._notify_transfers()

    def update(
        self,
        transfer_id: str,
        *,
        bytes_done: int,
        bytes_total: int | None,
        state: TransferState,
        error: str | None = None,
    ) -> None:
        target = self._find(transfer_id)
        if target is None:
            return
        target.apply_update(
            bytes_done=bytes_done,
            bytes_total=bytes_total,
            state=state,
            error=error,
        )
        self._trim_finished()
        self._notify_transfers()

    # ── Hub subscriber ──────────────────────────────────────────────────────

    def _on_message(self, msg: Message) -> None:
        if self._disposed:
            return
        if isinstance(msg, TransferCancelRequestedMessage):
            # TransferVM sets CANCELLED before it sends this. Record the finish
            # now, or a transfer that finishes later can be trimmed first.
            if self._trim_finished():
                self._notify_transfers()
            return
        if not isinstance(msg, TransferProgressMessage):
            return
        target = self._find(msg.transfer_id)
        # msg.state IS a TransferState (StrEnum) since the consolidation in
        # vm/messages.py; no lookup needed.
        new_state = msg.state
        if target is None:
            # First sighting — auto-register a placeholder so the bookkeeping
            # is symmetric whether the caller pre-registered or not. Infer the
            # direction from the source/destination URI prefixes: `s3://` on
            # exactly one side means upload or download; both s3 means
            # s3-copy; neither means local-copy.
            placeholder = TransferModel(
                id=msg.transfer_id,
                direction=_infer_direction(msg.source_label, msg.destination_label),
                source_label=msg.source_label,
                destination_label=msg.destination_label,
                bytes_done=msg.bytes_transferred,
                bytes_total=msg.bytes_total,
                state=new_state,
            )
            self.register(placeholder)
            return
        target.apply_update(
            bytes_done=msg.bytes_transferred,
            bytes_total=msg.bytes_total,
            state=new_state,
        )
        self._trim_finished()
        self._notify_transfers()

    # ── Internal ────────────────────────────────────────────────────────────

    def _notify_transfers(self) -> None:
        """Publish ``transfers`` on BOTH the hub and this VM's own Observable."""
        if self._disposed:
            return
        send_value_free(
            self._hub, PropertyChangedMessage.create(self, self._inner.name, "transfers")
        )
        self._on_property_changed.on_next("transfers")

    def _cancel_all(self) -> None:
        for t in list(self._rows()):
            if t.is_active or t.state == TransferState.PENDING:
                t.cancel_command.execute()
        self._notify_transfers()

    def _rows(self) -> tuple[TransferVM, ...]:
        return () if self._disposed else self._inner.snapshot()

    def _find(self, transfer_id: str) -> TransferVM | None:
        for t in self._rows():
            if t.id == transfer_id:
                return t
        return None

    def _trim_finished(self) -> bool:
        """Record newly finished transfers; drop the earliest past the cap.

        Return whether a transfer was dropped.
        """
        finished = {item.id: item for item in self._rows() if item.is_finished}
        # Known ids keep their place; newly finished ids go to the end.
        order = dict.fromkeys(item for item in self._finish_order if item in finished)
        order.update(dict.fromkeys(finished))
        self._finish_order = order
        excess = len(finished) - _MAX_FINISHED_TRANSFERS
        if excess <= 0:
            return False
        for transfer_id in list(order)[:excess]:
            order.pop(transfer_id, None)
            transfer = finished[transfer_id]
            if transfer in self._inner:
                self._inner.remove(transfer)
            transfer.dispose()
        return True


def _infer_direction(source_label: str, destination_label: str) -> TransferDirection:
    src_s3 = source_label.startswith("s3:")
    dst_s3 = destination_label.startswith("s3:")
    if src_s3 and dst_s3:
        return "s3-copy"
    if src_s3:
        return "download"
    if dst_s3:
        return "upload"
    return "local-copy"


__all__ = ["TransfersVM"]
