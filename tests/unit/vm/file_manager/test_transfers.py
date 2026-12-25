"""Tests for TransferVM + TransfersVM."""

from __future__ import annotations

import pytest
from vmx import NULL_DISPATCHER, ComponentVMOf, ConstructionStatus, PropertyChangedMessage

from aws_tui.vm.file_manager.transfer_vm import TransferModel, TransferState, TransferVM
from aws_tui.vm.file_manager.transfers_vm import TransfersVM
from aws_tui.vm.messages import TransferProgressMessage
from tests.helpers import new_hub, record_hub, record_properties


def _model(
    *,
    id: str = "t1",
    state: TransferState = TransferState.PENDING,
    bytes_done: int = 0,
    bytes_total: int | None = 1000,
) -> TransferModel:
    return TransferModel(
        id=id,
        direction="upload",
        source_label=f"local:///{id}",
        destination_label=f"s3://bucket/{id}",
        bytes_done=bytes_done,
        bytes_total=bytes_total,
        state=state,
    )


def test_transfer_vm_construct_dispose() -> None:
    vm = TransferVM(_model(), hub=new_hub(), dispatcher=NULL_DISPATCHER)
    vm.construct()
    assert vm.is_constructed
    vm.dispose()
    assert vm.status == ConstructionStatus.DISPOSED


def test_transfer_vm_apply_update_publishes() -> None:
    hub = new_hub()
    received: list[str] = []
    hub.messages.subscribe(
        on_next=lambda m: received.append(getattr(m, "property_name", "")) if m else None
    )
    vm = TransferVM(_model(), hub=hub, dispatcher=NULL_DISPATCHER)
    vm.construct()
    vm.apply_update(bytes_done=500, bytes_total=1000, state=TransferState.RUNNING)
    assert vm.state == TransferState.RUNNING
    assert "state" in received
    vm.dispose()


def test_transfer_vm_cancel_command() -> None:
    vm = TransferVM(_model(state=TransferState.RUNNING), hub=new_hub(), dispatcher=NULL_DISPATCHER)
    vm.construct()
    assert vm.cancel_command.can_execute()
    vm.cancel_command.execute()
    assert vm.state == TransferState.CANCELLED
    assert not vm.cancel_command.can_execute()
    vm.dispose()


def test_transfer_vm_is_finished_property_covers_terminal_states() -> None:
    """``is_finished`` is True for COMPLETED / SKIPPED / FAILED / CANCELLED and
    False for PENDING / RUNNING — the contract used by the
    Pass-1 terminal-stickiness guard in ``apply_update``."""
    for terminal in (
        TransferState.COMPLETED,
        TransferState.SKIPPED,
        TransferState.FAILED,
        TransferState.CANCELLED,
    ):
        vm = TransferVM(_model(state=terminal), hub=new_hub(), dispatcher=NULL_DISPATCHER)
        vm.construct()
        assert vm.is_finished, f"{terminal} must be finished"
        vm.dispose()
    for active in (TransferState.PENDING, TransferState.RUNNING):
        vm = TransferVM(_model(state=active), hub=new_hub(), dispatcher=NULL_DISPATCHER)
        vm.construct()
        assert not vm.is_finished, f"{active} must NOT be finished"
        vm.dispose()


def test_transfer_vm_terminal_state_is_sticky() -> None:
    """A late RUNNING progress event after CANCELLED must not clobber
    the terminal flag — otherwise the row reverts to ``... 73 %`` after
    the user clicked cancel."""
    vm = TransferVM(_model(state=TransferState.RUNNING), hub=new_hub(), dispatcher=NULL_DISPATCHER)
    vm.construct()
    # User cancels — TransferVM transitions to CANCELLED.
    vm.cancel_command.execute()
    assert vm.state == TransferState.CANCELLED
    # A stale in-flight progress event arrives a moment later.
    vm.apply_update(bytes_done=730, bytes_total=1000, state=TransferState.RUNNING)
    # State must STAY cancelled.
    assert vm.state == TransferState.CANCELLED
    # A non-terminal PENDING update must not revive the row either.
    vm.apply_update(bytes_done=730, bytes_total=1000, state=TransferState.PENDING)
    assert vm.state == TransferState.CANCELLED
    vm.dispose()


def test_transfer_vm_terminal_to_terminal_is_allowed() -> None:
    """A terminal → terminal transition (e.g. FAILED arriving while
    already CANCELLED) is allowed so the final error can be recorded.
    """
    vm = TransferVM(
        _model(state=TransferState.CANCELLED), hub=new_hub(), dispatcher=NULL_DISPATCHER
    )
    vm.construct()
    vm.apply_update(
        bytes_done=0,
        bytes_total=1000,
        state=TransferState.FAILED,
        error="boom",
    )
    assert vm.state == TransferState.FAILED
    assert vm.model.error == "boom"
    vm.dispose()


def test_transfers_vm_bounds_finished_history() -> None:
    vm = TransfersVM(hub=new_hub(), dispatcher=NULL_DISPATCHER)
    vm.construct()

    for index in range(105):
        vm.register(_model(id=f"t{index}", state=TransferState.COMPLETED))

    assert len(vm.finished) == 100
    assert vm.finished[0].id == "t5"
    vm.dispose()


def test_transfers_vm_register_and_active_count() -> None:
    hub = new_hub()
    tvms = TransfersVM(hub=hub, dispatcher=NULL_DISPATCHER)
    tvms.construct()
    tvms.register(_model(id="a", state=TransferState.RUNNING))
    tvms.register(_model(id="b", state=TransferState.RUNNING))
    tvms.register(_model(id="c", state=TransferState.PENDING))
    assert tvms.active_count == 3
    # Complete one — active_count drops to 2.
    tvms.update("a", bytes_done=1000, bytes_total=1000, state=TransferState.COMPLETED)
    assert tvms.active_count == 2
    assert len(tvms.finished) == 1
    tvms.dispose()


def test_transfers_vm_subscribes_to_progress_messages() -> None:
    hub = new_hub()
    tvms = TransfersVM(hub=hub, dispatcher=NULL_DISPATCHER)
    tvms.construct()
    tvms.register(_model(id="a", state=TransferState.RUNNING))
    hub.send(
        TransferProgressMessage(
            transfer_id="a",
            bytes_transferred=750,
            bytes_total=1000,
            state=TransferState.RUNNING,
        )
    )
    a = tvms.transfers[0]
    assert a.model.bytes_done == 750
    hub.send(
        TransferProgressMessage(
            transfer_id="a",
            bytes_transferred=1000,
            bytes_total=1000,
            state=TransferState.COMPLETED,
        )
    )
    assert a.state == TransferState.COMPLETED
    tvms.dispose()


def test_transfers_vm_auto_registers_unknown_id() -> None:
    hub = new_hub()
    tvms = TransfersVM(hub=hub, dispatcher=NULL_DISPATCHER)
    tvms.construct()
    hub.send(
        TransferProgressMessage(
            transfer_id="new",
            bytes_transferred=10,
            bytes_total=100,
            state=TransferState.RUNNING,
        )
    )
    assert tvms.active_count == 1
    assert tvms.transfers[0].id == "new"
    tvms.dispose()


def test_transfers_cancel_all_command() -> None:
    hub = new_hub()
    tvms = TransfersVM(hub=hub, dispatcher=NULL_DISPATCHER)
    tvms.construct()
    tvms.register(_model(id="a", state=TransferState.RUNNING))
    tvms.register(_model(id="b", state=TransferState.PENDING))
    tvms.register(_model(id="c", state=TransferState.COMPLETED))
    assert tvms.cancel_all_command.can_execute()
    tvms.cancel_all_command.execute()
    states = {t.id: t.state for t in tvms.transfers}
    assert states["a"] == TransferState.CANCELLED
    assert states["b"] == TransferState.CANCELLED
    assert states["c"] == TransferState.COMPLETED  # untouched
    tvms.dispose()


def test_auto_register_infers_direction_from_uri_schemes() -> None:
    """When a TransferProgressMessage arrives for an unknown transfer
    id, ``TransfersVM`` auto-registers a placeholder ``TransferModel``
    and must infer the ``direction`` from the ``source_label`` /
    ``destination_label`` URI schemes — not hard-code one direction.

    Locks in the V4-001 producer→consumer wiring fix:
    ``DualPaneVM._pane_uri`` now emits a scheme-prefixed URI
    (``s3://...`` for S3 panes, plain ``/...`` for local) so
    ``TransfersVM._infer_direction`` can correctly classify the
    transfer as upload / download / s3-copy / local-copy.
    """
    pairs = [
        ("upload", "/Users/kaveh/foo.txt", "s3://bucket/foo.txt"),
        ("download", "s3://bucket/foo.txt", "/Users/kaveh/foo.txt"),
        ("s3-copy", "s3://src-bucket/foo.txt", "s3://dst-bucket/foo.txt"),
        ("local-copy", "/Users/kaveh/foo.txt", "/Users/kaveh/bar.txt"),
    ]
    for expected, src, dst in pairs:
        hub = new_hub()
        tvms = TransfersVM(hub=hub, dispatcher=NULL_DISPATCHER)
        tvms.construct()
        hub.send(
            TransferProgressMessage(
                transfer_id="x",
                bytes_transferred=0,
                bytes_total=100,
                state=TransferState.PENDING,
                source_label=src,
                destination_label=dst,
            )
        )
        assert tvms.transfers, f"placeholder not auto-registered for {src!r}→{dst!r}"
        actual = tvms.transfers[0].model.direction
        assert actual == expected, (
            f"{src!r} → {dst!r}: expected direction={expected!r}, got {actual!r}"
        )
        tvms.dispose()


def test_transfers_register_vm_accepts_prebuilt_transfer_vm() -> None:
    """register_vm(vm) lets a caller (notably the snapshot harness)
    construct a TransferVM with a custom clock and register it directly,
    bypassing register(model) which builds its own production-clock VM.
    """
    hub = new_hub()
    tvms = TransfersVM(hub=hub, dispatcher=NULL_DISPATCHER)
    tvms.construct()
    # Pre-build a TransferVM with a fake clock; populate the speed window.
    ticks = iter([0.0, 1.0])
    vm = TransferVM(
        _model(id="custom", state=TransferState.RUNNING, bytes_done=0, bytes_total=1_000_000),
        hub=hub,
        dispatcher=NULL_DISPATCHER,
        clock=lambda: next(ticks),
    )
    vm.construct()
    vm.apply_update(bytes_done=0, bytes_total=1_000_000, state=TransferState.RUNNING)
    vm.apply_update(bytes_done=500_000, bytes_total=1_000_000, state=TransferState.RUNNING)

    returned = tvms.register_vm(vm)
    assert returned is vm  # identity preserved
    assert any(t.id == "custom" for t in tvms.transfers)
    # Speed survived because the pre-built VM kept its clock + samples.
    assert returned.current_speed == 500_000.0

    # Idempotent on id collision — re-registering returns the same VM, doesn't dupe.
    duplicate = TransferVM(
        _model(id="custom", state=TransferState.RUNNING),
        hub=hub,
        dispatcher=NULL_DISPATCHER,
    )
    duplicate.construct()
    assert tvms.register_vm(duplicate) is vm  # original wins
    assert sum(1 for t in tvms.transfers if t.id == "custom") == 1
    tvms.dispose()


def test_transfers_register_vm_before_parent_construction_attaches_once() -> None:
    hub = new_hub()
    tvms = TransfersVM(hub=hub, dispatcher=NULL_DISPATCHER)
    child = TransferVM(
        _model(id="early", state=TransferState.RUNNING),
        hub=hub,
        dispatcher=NULL_DISPATCHER,
    )

    tvms.register_vm(child)
    tvms.construct()

    assert tvms.is_constructed
    assert child.is_constructed
    assert tvms.transfers == (child,)
    tvms.dispose()


def test_dispose_detaches_the_vm_from_the_hub() -> None:
    """Disposal must release the subscription, not just set a flag.

    ``_on_message`` short-circuits on ``self._disposed``, so a leaked
    subscription is invisible from the outside: messages keep arriving and are
    ignored. Dropping ``self._subscription.dispose()`` therefore survived the
    whole repo suite while the disposed VM stayed attached to the hub's observer
    list for the process lifetime. Assert the detachment itself by counting the
    hub's observers.
    """
    hub = new_hub()
    tvms = TransfersVM(hub=hub, dispatcher=NULL_DISPATCHER)
    tvms.construct()
    subscription = tvms._subscription  # type: ignore[attr-defined]
    assert not subscription.is_disposed

    tvms.dispose()

    assert subscription.is_disposed, "disposed TransfersVM is still attached to the hub"


def test_finished_history_at_exactly_the_cap_is_not_trimmed() -> None:
    """The boundary itself: 100 finished transfers must all survive.

    Note the sweep's `excess <= 0` -> `excess < 0` mutant is EQUIVALENT, not a
    defect: at ``excess == 0`` the mutant iterates a ``[:0]`` slice, so no test
    can distinguish it. This pins the cap against a constant mutation instead —
    an off-by-one in ``_MAX_FINISHED_TRANSFERS`` itself would trim a transfer
    here.
    """
    vm = TransfersVM(hub=new_hub(), dispatcher=NULL_DISPATCHER)
    vm.construct()
    try:
        for index in range(100):
            vm.register(_model(id=f"t{index}", state=TransferState.COMPLETED))

        assert len(vm.finished) == 100
        assert vm.finished[0].id == "t0", "a transfer was trimmed at the cap"
        assert vm.finished[-1].id == "t99"
    finally:
        vm.dispose()


def test_trim_drops_the_earliest_finished_not_the_earliest_registered_transfer() -> None:
    """A long transfer that finishes after 100 others stays; the earliest-finished goes.

    The rows keep their registration order: the long transfer stays first.
    """
    vm = TransfersVM(hub=new_hub(), dispatcher=NULL_DISPATCHER)
    vm.construct()
    try:
        vm.register(_model(id="long", state=TransferState.RUNNING))
        for index in range(100):
            vm.register(_model(id=f"t{index}", state=TransferState.COMPLETED))
        first_finished = vm.finished[0]

        vm.update("long", bytes_done=1000, bytes_total=1000, state=TransferState.COMPLETED)

        ids = [transfer.id for transfer in vm.transfers]
        assert len(vm.finished) == 100
        assert ids[0] == "long", "the transfer that finished last was trimmed"
        assert "t0" not in ids
        assert ids[1:] == [f"t{index}" for index in range(1, 100)]
        assert first_finished.status is ConstructionStatus.DISPOSED
    finally:
        vm.dispose()


@pytest.mark.parametrize("cancel", ["row", "transfers"])
def test_a_transfer_cancelled_first_is_trimmed_before_one_that_finished_later(
    cancel: str,
) -> None:
    """A cancelled transfer kept no finish place until the next trim.

    No cancel path ran the trim, so a transfer that finished after the cancel
    could be trimmed first: the next trim saw both finished and kept their
    registration order.
    """
    vm = TransfersVM(hub=new_hub(), dispatcher=NULL_DISPATCHER)
    vm.construct()
    try:
        finished_later = vm.register(_model(id="a", state=TransferState.RUNNING))
        cancelled = vm.register(_model(id="b", state=TransferState.PENDING))
        for index in range(98):
            vm.register(_model(id=f"t{index}", state=TransferState.COMPLETED))
        if cancel == "row":
            cancelled.cancel_command.execute()
        else:
            vm.cancel("b")
        vm.update("a", bytes_done=1000, bytes_total=1000, state=TransferState.COMPLETED)

        # 99 more finished transfers evict the 98 earlier ones and then one more.
        for index in range(98, 197):
            vm.register(_model(id=f"t{index}", state=TransferState.COMPLETED))

        assert cancelled.status is ConstructionStatus.DISPOSED
        assert finished_later.status is not ConstructionStatus.DISPOSED
        assert len(vm.finished) == 100
    finally:
        vm.dispose()


def test_a_row_cancel_that_trims_a_transfer_publishes_the_transfers() -> None:
    """The overlay hears of the transfer that a cancel from a row trims."""
    vm = TransfersVM(hub=new_hub(), dispatcher=NULL_DISPATCHER)
    vm.construct()
    try:
        running = vm.register(_model(id="running", state=TransferState.RUNNING))
        for index in range(100):
            vm.register(_model(id=f"t{index}", state=TransferState.COMPLETED))

        with record_properties(vm) as heard:
            running.cancel_command.execute()

        assert heard == ["transfers"]
        assert len(vm.finished) == 100
        assert "t0" not in [transfer.id for transfer in vm.transfers]
    finally:
        vm.dispose()


def test_transfer_vm_is_a_component_vm_of() -> None:
    vm = TransferVM(_model(), hub=new_hub(), dispatcher=NULL_DISPATCHER)
    try:
        assert isinstance(vm, ComponentVMOf)
        assert not hasattr(vm, "inner")
    finally:
        vm.dispose()


def test_transfer_update_messages_name_the_transfer_as_sender() -> None:
    hub = new_hub()
    seen: list[tuple[str, object]] = []
    hub.messages.subscribe(
        on_next=lambda m: (
            seen.append((m.property_name, m.sender_object))
            if isinstance(m, PropertyChangedMessage)
            else None
        )
    )
    vm = TransferVM(_model(), hub=hub, dispatcher=NULL_DISPATCHER)
    vm.construct()
    seen.clear()
    vm.apply_update(bytes_done=500, bytes_total=1000, state=TransferState.RUNNING)
    assert [name for name, _sender in seen] == ["model", "state"]
    assert all(sender is vm for _name, sender in seen)
    vm.dispose()


def test_transfers_vm_disposes_its_transfers() -> None:
    vm = TransfersVM(hub=new_hub(), dispatcher=NULL_DISPATCHER)
    vm.construct()
    rows = [vm.register(_model(id=f"t{i}", state=TransferState.RUNNING)) for i in range(2)]
    vm.dispose()
    assert all(row.status is ConstructionStatus.DISPOSED for row in rows)
    assert vm.transfers == ()


def test_trim_disposes_the_oldest_finished_transfer(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("aws_tui.vm.file_manager.transfers_vm._MAX_FINISHED_TRANSFERS", 1)
    vm = TransfersVM(hub=new_hub(), dispatcher=NULL_DISPATCHER)
    vm.construct()
    first = vm.register(_model(id="t0", state=TransferState.COMPLETED))
    second = vm.register(_model(id="t1", state=TransferState.COMPLETED))
    assert first.status is ConstructionStatus.DISPOSED
    assert vm.transfers == (second,)
    vm.dispose()


# ── Per-VM observables (the binding surface for the transfers overlay) ─────


def test_transfer_vm_publishes_state_on_its_own_observable_and_on_the_hub() -> None:
    """A row binds to its transfer, not to the hub, and the hub keeps its contract."""
    hub = new_hub()
    with record_hub(hub) as hub_seen:
        vm = TransferVM(_model(), hub=hub, dispatcher=NULL_DISPATCHER)
        vm.construct()
        with record_properties(vm) as local:
            hub_seen.clear()
            vm.apply_update(bytes_done=500, bytes_total=1000, state=TransferState.RUNNING)
    assert "state" in local
    assert [
        m.property_name
        for m in hub_seen
        if isinstance(m, PropertyChangedMessage) and m.sender_object is vm
    ] == ["model", "state"]
    vm.dispose()


def test_transfer_vm_observable_carries_only_its_own_changes() -> None:
    hub = new_hub()
    first = TransferVM(_model(id="t1"), hub=hub, dispatcher=NULL_DISPATCHER)
    second = TransferVM(_model(id="t2"), hub=hub, dispatcher=NULL_DISPATCHER)
    first.construct()
    second.construct()
    with record_properties(second) as heard_by_second:
        first.apply_update(bytes_done=10, bytes_total=1000, state=TransferState.RUNNING)
    assert heard_by_second == []
    first.dispose()
    second.dispose()


def test_a_disposed_transfer_vm_can_be_bound_and_stays_silent() -> None:
    """The overlay can mount a row after a trim disposed its transfer."""
    vm = TransferVM(_model(), hub=new_hub(), dispatcher=NULL_DISPATCHER)
    vm.construct()
    vm.dispose()
    with record_properties(vm) as heard:
        vm.apply_update(bytes_done=1, bytes_total=1000, state=TransferState.RUNNING)
    assert heard == []


def test_transfers_vm_publishes_transfers_on_its_own_observable_and_on_the_hub() -> None:
    hub = new_hub()
    vm = TransfersVM(hub=hub, dispatcher=NULL_DISPATCHER)
    vm.construct()
    with record_hub(hub) as hub_seen, record_properties(vm) as local:
        vm.register(_model(id="t1"))
        hub.send(
            TransferProgressMessage(
                transfer_id="t1",
                bytes_transferred=10,
                bytes_total=1000,
                state=TransferState.RUNNING,
            )
        )
        vm.update("t1", bytes_done=20, bytes_total=1000, state=TransferState.RUNNING)
        vm.cancel("t1")
    hub_names = [
        m.property_name
        for m in hub_seen
        if isinstance(m, PropertyChangedMessage) and m.sender_object is vm
    ]
    assert local == ["transfers"] * 4
    assert hub_names == local
    vm.dispose()


def test_transfers_vm_dispose_completes_its_observable() -> None:
    vm = TransfersVM(hub=new_hub(), dispatcher=NULL_DISPATCHER)
    vm.construct()
    completed: list[bool] = []
    vm.on_property_changed.subscribe(on_completed=lambda: completed.append(True))
    vm.dispose()
    assert completed == [True]
