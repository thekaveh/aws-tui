"""TransferVM — one transfer row.

A transfer is one of: upload (local → s3), download (s3 → local),
local-copy (local → local), or s3-copy (s3 → s3). The row is a
:class:`ComponentVMOf[TransferModel]` that publishes "model" and "state" on
the hub and on its own :attr:`TransferVM.on_property_changed`. A view binds to
the latter; the hub messages remain for the app-level subscribers.
"""

from __future__ import annotations

import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Literal

import reactivex as rx
from vmx import (
    ComponentVMOf,
    ConstructionStatus,
    Dispatcher,
    Message,
    MessageHub,
    RelayCommand,
)

from aws_tui.vm._observable import isolated, value_free_hub_sends
from aws_tui.vm.messages import (
    TransferCancelRequestedMessage,
    TransferState,  # canonical: re-exported for callers
)

#: Direction discriminator on a :class:`TransferModel`.
TransferDirection = Literal["upload", "download", "local-copy", "s3-copy"]


@dataclass(frozen=True, slots=True)
class TransferModel:
    """Immutable description of a single transfer's progress."""

    id: str
    direction: TransferDirection
    source_label: str
    destination_label: str
    bytes_done: int
    bytes_total: int | None
    state: TransferState
    error: str | None = None


class TransferVM(ComponentVMOf[TransferModel]):
    """One transfer entry: a ComponentVMOf whose model is the TransferModel."""

    def __init__(
        self,
        model: TransferModel,
        *,
        hub: MessageHub[Message],
        dispatcher: Dispatcher,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        super().__init__(
            name=f"transfer.{model.id}",
            hint="",
            initial_model=model,
            modeled_hinter=lambda _model: "",
            on_model_changed=None,
            hub=hub,
            dispatcher=dispatcher,
        )
        self._clock: Callable[[], float] = clock
        self._speed_window: deque[tuple[float, int]] = deque()

        self._cancel_command: RelayCommand = (
            RelayCommand.builder().predicate(self._can_cancel).task(self._cancel).build()
        )
        self._own(self._cancel_command)

    # ── Properties ──────────────────────────────────────────────────────────

    @property
    def id(self) -> str:
        return self.model.id

    @property
    def state(self) -> TransferState:
        return self.model.state

    @property
    def is_active(self) -> bool:
        return self.model.state is TransferState.RUNNING

    @property
    def is_finished(self) -> bool:
        return self.model.state in (
            TransferState.COMPLETED,
            TransferState.SKIPPED,
            TransferState.FAILED,
            TransferState.CANCELLED,
        )

    @property
    def current_speed(self) -> float | None:
        """Bytes-per-second over the last 5 seconds of samples.

        Returns ``None`` if fewer than 2 samples or the sample window
        spans less than 250 ms (too short for a stable speed estimate).
        """
        if len(self._speed_window) < 2:
            return None
        first_ts, first_bytes = self._speed_window[0]
        last_ts, last_bytes = self._speed_window[-1]
        span = last_ts - first_ts
        if span < 0.25:
            return None
        delta = last_bytes - first_bytes
        return delta / span

    @property
    def current_eta(self) -> float | None:
        """Seconds remaining at current speed, or ``None`` if unknowable."""
        speed = self.current_speed
        total = self.model.bytes_total
        if speed is None or speed <= 0 or total is None:
            return None
        remaining = total - self.model.bytes_done
        if remaining <= 0:
            return 0.0
        return remaining / speed

    @property
    def cancel_command(self) -> RelayCommand:
        return self._cancel_command

    @property
    def on_property_changed(self) -> rx.Observable[str]:
        """Property names this transfer publishes, and nothing from other transfers.

        The binding surface for one overlay row. A row that filtered the shared
        hub instead held one observer on a stream that carries every message
        in the app, so N rows made every message cost N callbacks. A disposed
        transfer never changes again, so binding to one yields an empty stream
        rather than the error VMx raises for a disposed subject.
        """
        if self.status is ConstructionStatus.DISPOSED:
            return rx.empty()
        return isolated(self.property_changed, self.name)

    # ── Mutators (driven by TransfersVM from the hub) ──────────────────────

    def apply_update(
        self,
        *,
        bytes_done: int,
        bytes_total: int | None,
        state: TransferState,
        error: str | None = None,
    ) -> None:
        # Terminal-state stickiness: once a transfer reaches
        # CANCELLED / COMPLETED / FAILED, a late RUNNING progress
        # event from the underlying provider must not clobber the
        # terminal flag — that's how the "I clicked cancel but the
        # row keeps reporting 73 %" bug would surface. We refuse the
        # update unless the new state is itself terminal (so a late
        # FAILED can still be recorded alongside a prior CANCELLED).
        #
        # There is no retry affordance today, so nothing legitimately
        # leaves a terminal state. Should one arrive it must NOT be added
        # to the allow-list below: it needs its own entry point through
        # ``_apply_update_unchecked``, or stale progress events from a
        # finished transfer's lingering generator would silently revive it.
        if self.is_finished:
            new_is_terminal = state in (
                TransferState.COMPLETED,
                TransferState.SKIPPED,
                TransferState.FAILED,
                TransferState.CANCELLED,
            )
            if not new_is_terminal:
                return
        self._apply_update_unchecked(
            bytes_done=bytes_done,
            bytes_total=bytes_total,
            state=state,
            error=error,
        )

    def _apply_update_unchecked(
        self,
        *,
        bytes_done: int,
        bytes_total: int | None,
        state: TransferState,
        error: str | None = None,
    ) -> None:
        """Lower-level mutator that skips terminal-state stickiness.

        Reserved for a user-initiated transition out of a terminal state,
        which no current caller performs; today only ``apply_update`` above
        and tests that need to drive arbitrary transitions use it.
        """
        self._record_sample(bytes_done)
        new = replace(
            self.model,
            bytes_done=bytes_done,
            bytes_total=bytes_total,
            state=state,
            error=error,
        )
        if new == self.model:
            return
        with value_free_hub_sends():
            self.model = new
            self._notify_property_changed("state")

    # ── Command predicates / handlers ──────────────────────────────────────

    def _can_cancel(self) -> bool:
        return self.model.state in (
            TransferState.PENDING,
            TransferState.RUNNING,
        )

    def _cancel(self) -> None:
        # Two-part cancel: (1) immediate VM-state transition so the
        # overlay row flips to CANCELLED right away (UI feedback);
        # (2) publish a TransferCancelRequestedMessage so DualPaneVM
        # (which owns the in-flight CrossFsCopy task) can actually
        # interrupt the copy. Without (2), the row reads CANCELLED but
        # bytes keep transferring until the copy finishes naturally —
        # the user-reported "cancel doesn't work" bug.
        self.apply_update(
            bytes_done=self.model.bytes_done,
            bytes_total=self.model.bytes_total,
            state=TransferState.CANCELLED,
        )
        self.hub.send(TransferCancelRequestedMessage(transfer_id=self.model.id))

    def _record_sample(self, bytes_done: int) -> None:
        """Append a sample to the rolling 5-second speed window."""
        now = self._clock()
        self._speed_window.append((now, bytes_done))
        # Prune samples older than 5 s. Always keep at least the most
        # recent sample so the next call still has a window.
        cutoff = now - 5.0
        while len(self._speed_window) > 1 and self._speed_window[0][0] < cutoff:
            self._speed_window.popleft()


__all__ = ["TransferDirection", "TransferModel", "TransferState", "TransferVM"]
