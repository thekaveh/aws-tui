from __future__ import annotations

import asyncio
from typing import cast

import pytest
from textual.app import App, ComposeResult
from textual.containers import VerticalScroll
from textual.widget import Widget
from textual.widgets import Button, Static
from vmx import NULL_DISPATCHER, Message, MessageHub

from aws_tui.ui.widgets.transfers_overlay import TransferRowWidget, TransfersOverlay
from aws_tui.vm.file_manager.transfer_history_vm import TransferHistoryVM
from aws_tui.vm.file_manager.transfer_vm import TransferModel, TransferState, TransferVM
from aws_tui.vm.file_manager.transfers_vm import TransfersVM
from aws_tui.vm.messages import TransferProgressMessage
from tests.helpers import (
    DATA_CONTROL_SEQUENCES,
    DATA_CONTROL_SEQUENCES_SHOWN,
    assert_no_data_control_sequences,
    focus_and_settle,
    terminal_frame,
    wait_until,
)


class _TransferRowApp(App[None]):
    def __init__(self, vm: TransferVM, *, hub: MessageHub[Message]) -> None:
        super().__init__()
        self._vm = vm
        self._hub = hub

    def compose(self) -> ComposeResult:
        yield Button("Before", id="before")
        yield TransferRowWidget(self._vm)


def _transfer(state: TransferState) -> tuple[TransferVM, MessageHub[Message]]:
    hub: MessageHub[Message] = MessageHub()
    vm = TransferVM(
        TransferModel(
            id="transfer-1",
            direction="upload",
            source_label="report.csv",
            destination_label="s3://reports/report.csv",
            bytes_done=10,
            bytes_total=100,
            state=state,
        ),
        hub=hub,
        dispatcher=NULL_DISPATCHER,
    )
    vm.construct()
    return vm, hub


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["enter", "space"])
async def test_cancel_button_activates_the_vm_command_when_focused(key: str) -> None:
    """Enter/Space on a FOCUSED cancel button runs the VM command.

    This bare ``App`` verifies local button behavior. The real application's
    palette route, priority Enter routing, cancellation identity and focus
    restoration are covered by integration/test_transfer_keyboard.py.
    """
    vm, hub = _transfer(TransferState.RUNNING)
    try:
        async with _TransferRowApp(vm, hub=hub).run_test(size=(60, 12)) as pilot:
            before = pilot.app.query_one("#before", Button)
            cancel = pilot.app.query_one("#cancel-btn", Button)
            await focus_and_settle(before)
            await pilot.press("tab")

            assert pilot.app.focused is cancel
            assert cancel.tooltip == "Cancel transfer"

            await pilot.press(key)
            await wait_until(
                lambda: vm.state is TransferState.CANCELLED and cancel.disabled,
                what="transfer cancelled and cancel button disabled",
            )

            assert vm.state is TransferState.CANCELLED
            assert cancel.disabled
    finally:
        vm.dispose()


@pytest.mark.asyncio
async def test_transfer_names_with_control_sequences_show_them_as_escapes() -> None:
    """ESC and 8-bit CSI in a transfer's source or destination reached the terminal.

    The row repaints both lines when the state changes, so the escape has to hold
    there too.
    """
    hub: MessageHub[Message] = MessageHub()
    vm = TransferVM(
        TransferModel(
            id="transfer-1",
            direction="download",
            source_label=f"s3://bucket/{DATA_CONTROL_SEQUENCES}",
            destination_label=f"/tmp/{DATA_CONTROL_SEQUENCES}",
            bytes_done=1,
            bytes_total=10,
            state=TransferState.RUNNING,
        ),
        hub=hub,
        dispatcher=NULL_DISPATCHER,
    )
    vm.construct()
    try:
        app = _TransferRowApp(vm, hub=hub)
        async with app.run_test(size=(120, 12)) as pilot:
            row = pilot.app.query_one(TransferRowWidget)
            await wait_until(lambda: row.region.width > 0, what="the transfer row laid out")
            assert_no_data_control_sequences(terminal_frame(app))
            assert terminal_frame(app).count(DATA_CONTROL_SEQUENCES_SHOWN) == 2

            vm.cancel_command.execute()
            state_word = row.query_one(".transfer-state-word", Static)
            await wait_until(
                lambda: str(state_word.render()) == "⊘ cancelled", what="row repainted"
            )
            assert_no_data_control_sequences(terminal_frame(app))
            assert terminal_frame(app).count(DATA_CONTROL_SEQUENCES_SHOWN) == 2
            assert vm.model.source_label == f"s3://bucket/{DATA_CONTROL_SEQUENCES}"
    finally:
        vm.dispose()


@pytest.mark.asyncio
async def test_cancel_button_is_disabled_for_finished_transfer() -> None:
    vm, hub = _transfer(TransferState.COMPLETED)
    try:
        async with _TransferRowApp(vm, hub=hub).run_test(size=(60, 12)) as pilot:
            cancel = pilot.app.query_one("#cancel-btn", Button)

            assert cancel.disabled
    finally:
        vm.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("bytes_total", [None, 0])
async def test_skipped_transfer_without_a_size_is_not_shown_as_streaming(
    bytes_total: int | None,
) -> None:
    """A skipped folder or empty file read "0 B · streaming…" as if it still ran."""
    hub: MessageHub[Message] = MessageHub()
    vm = TransferVM(
        TransferModel(
            id="transfer-1",
            direction="upload",
            source_label="folder",
            destination_label="s3://reports/folder",
            bytes_done=0,
            bytes_total=bytes_total,
            state=TransferState.SKIPPED,
        ),
        hub=hub,
        dispatcher=NULL_DISPATCHER,
    )
    vm.construct()
    try:
        async with _TransferRowApp(vm, hub=hub).run_test(size=(60, 12)) as pilot:
            await pilot.pause()
            row = pilot.app.query_one(TransferRowWidget)
            assert str(row.query_one(".transfer-state-word", Static).render()) == "skipped"
            assert str(row.query_one(".transfer-bytes", Static).render()) == ""
    finally:
        vm.dispose()


async def test_expired_ids_are_pruned_with_bounded_transfer_history() -> None:
    hub = cast("MessageHub[Message]", MessageHub())
    vm = TransfersVM(hub=hub, dispatcher=NULL_DISPATCHER)
    vm.construct()
    overlay = TransfersOverlay(vm, hub=hub)

    for index in range(125):
        vm.register(
            TransferModel(
                id=f"transfer-{index}",
                direction="upload",
                source_label=f"/tmp/{index}",
                destination_label=f"s3://bucket/{index}",
                bytes_done=1,
                bytes_total=1,
                state=TransferState.COMPLETED,
            )
        )
        overlay._expired_ids.add(f"transfer-{index}")
    await overlay._rebuild()

    retained_ids = {transfer.id for transfer in vm.transfers}
    assert overlay._expired_ids == retained_ids
    assert len(overlay._expired_ids) == 100
    vm.dispose()


async def test_composed_overlay_zero_linger_and_history_controls(tmp_path, monkeypatch):
    import aws_tui.ui.widgets.transfers_overlay as module
    from tests.helpers import drain_workers
    from tests.transfer_history_helpers import history_app

    app, _, _, _, _ = history_app(tmp_path)
    monkeypatch.setattr(module, "_LINGER_SECONDS", 0)
    async with app.run_test(size=(80, 24)) as pilot:
        await drain_workers(app)
        vm = app.app_ctx.transfers_vm
        vm.register(
            TransferModel(
                id="finished",
                direction="upload",
                source_label="report.csv",
                destination_label="s3://reports/report.csv",
                bytes_done=7,
                bytes_total=7,
                state=TransferState.COMPLETED,
            )
        )
        overlay = app.query_one(TransfersOverlay)
        await wait_until(lambda: "finished" in overlay._expired_ids, what="zero linger settled")
        await wait_until(
            lambda: not overlay.query(TransferRowWidget), what="expired session rows removed"
        )
        assert not overlay.has_class("-hidden")
        await pilot.pause()
        await pilot.click("#transfer-recovery-open")
        assert app.screen.mode == "recovery"
        await pilot.press("escape", "ctrl+t")
        assert app.screen.mode == "history"


# ── Binding, coalescing and batched mounts (UI-1: 300 queued transfers) ────


class _OverlayApp(App[None]):
    def __init__(
        self,
        vm: TransfersVM,
        *,
        hub: MessageHub[Message],
        history_vm: TransferHistoryVM | None = None,
    ) -> None:
        super().__init__()
        self._vm = vm
        self._hub = hub
        self._history_vm = history_vm

    def compose(self) -> ComposeResult:
        yield TransfersOverlay(self._vm, hub=self._hub, history_vm=self._history_vm)


def _queued(index: int, state: TransferState = TransferState.PENDING) -> TransferProgressMessage:
    return TransferProgressMessage(
        transfer_id=f"queued-{index:03d}",
        bytes_transferred=0 if state is TransferState.PENDING else 50,
        bytes_total=100,
        state=state,
        source_label=f"/tmp/queued-{index:03d}.bin",
        destination_label=f"s3://bucket/queued-{index:03d}.bin",
    )


async def _after_queued_callbacks(widget: Widget) -> None:
    """Return once every after-refresh callback queued before this call has run.

    Textual runs after-refresh callbacks in queue order and awaits each one, so
    a callback queued now runs after a rebuild that a change queued earlier.
    """
    done: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    widget.call_after_refresh(lambda: done.set_result(None))
    await done


def _rows(overlay: TransfersOverlay) -> list[TransferRowWidget]:
    return list(overlay.query(TransferRowWidget))


@pytest.mark.asyncio
async def test_overlay_requeues_a_rebuild_lost_with_a_closed_dialog() -> None:
    """Textual drops a rebuild queued on a dialog's screen when the dialog closes first.

    The pending flag then blocked every later rebuild: running transfers never
    appeared and the overlay stayed hidden.
    """
    from textual.screen import ModalScreen

    hub: MessageHub[Message] = MessageHub()
    vm = TransfersVM(hub=hub, dispatcher=NULL_DISPATCHER)
    vm.construct()
    try:
        app = _OverlayApp(vm, hub=hub)
        async with app.run_test(size=(80, 40)) as pilot:
            overlay = app.query_one(TransfersOverlay)
            await wait_until(lambda: overlay.has_class("-hidden"), what="empty overlay hidden")
            await _after_queued_callbacks(overlay)
            await _after_queued_callbacks(overlay)
            assert not overlay._rebuild_scheduled
            overlay._rebuild_scheduled = True  # its queued rebuild was lost
            hub.send(_queued(0, TransferState.RUNNING))
            hub.send(_queued(1, TransferState.RUNNING))
            assert not _rows(overlay)

            pilot.app.push_screen(ModalScreen[None]())
            pilot.app.pop_screen()

            await wait_until(
                lambda: len(_rows(overlay)) == 2 and not overlay.has_class("-hidden"),
                what="rebuild queued again",
            )
            assert not overlay._rebuild_scheduled
    finally:
        vm.dispose()
        hub.dispose()


@pytest.mark.asyncio
async def test_transfer_rows_bind_to_their_own_transfer_and_never_to_the_hub() -> None:
    """The hub's observer count must not grow with the number of transfer rows.

    Each row once filtered the shared hub for its transfer's ``state``, so N rows
    put N observers on the stream that carries every message in the app. The
    positive control counts the binding itself: one observer per row on its own
    transfer, and one for the overlay on ``TransfersVM``.
    """
    hub_observers: dict[int, int] = {}
    hub_before_mount: dict[int, int] = {}
    row_bindings: dict[int, list[int]] = {}
    overlay_bindings: dict[int, int] = {}
    for count in (5, 50):
        hub: MessageHub[Message] = MessageHub()
        vm = TransfersVM(hub=hub, dispatcher=NULL_DISPATCHER)
        vm.construct()
        for index in range(count):
            hub.send(_queued(index))
        hub_before_mount[count] = len(hub._subject.observers)
        try:
            app = _OverlayApp(vm, hub=hub)
            async with app.run_test(size=(80, 40)):
                overlay = app.query_one(TransfersOverlay)
                await wait_until(
                    lambda overlay=overlay, count=count: len(_rows(overlay)) == count,
                    what=f"{count} transfer rows mounted",
                )
                hub_observers[count] = len(hub._subject.observers)
                row_bindings[count] = [
                    len(row.transfer_vm._property_changed_subject.observers)
                    for row in _rows(overlay)
                ]
                overlay_bindings[count] = len(vm._on_property_changed._subject.observers)
        finally:
            vm.dispose()
            hub.dispose()

    assert hub_observers == hub_before_mount, (
        f"a transfers widget is filtering the shared hub: {hub_observers} vs {hub_before_mount}"
    )
    assert row_bindings == {5: [1] * 5, 50: [1] * 50}, "each row binds to its own transfer"
    assert overlay_bindings == {5: 1, 50: 1}, "the overlay binds to TransfersVM once"


@pytest.mark.asyncio
async def test_overlay_binds_to_the_history_vm_and_never_to_the_hub(tmp_path) -> None:
    """With no session transfers, only the history binding can show the overlay."""
    from aws_tui.domain.local_fs import LocalFS
    from aws_tui.domain.transfer_history import TransferHistoryDescriptor
    from aws_tui.domain.transfer_journal import TransferJournal
    from aws_tui.vm.credential_recovery import connection_history_identity

    async def resolve(_identity: object) -> object:
        raise AssertionError("no endpoint is resolved")

    hub: MessageHub[Message] = MessageHub()
    vm = TransfersVM(hub=hub, dispatcher=NULL_DISPATCHER)
    vm.construct()
    journal = TransferJournal(base_dir=tmp_path / "journal")
    history = TransferHistoryVM(journal, resolve, hub, NULL_DISPATCHER)
    before_mount = len(hub._subject.observers)
    try:
        app = _OverlayApp(vm, hub=hub, history_vm=history)
        async with app.run_test(size=(80, 24)):
            overlay = app.query_one(TransfersOverlay)
            await wait_until(lambda: overlay.has_class("-hidden"), what="empty overlay hidden")
            assert len(hub._subject.observers) == before_mount
            assert len(history._on_property_changed._subject.observers) == 1
            # An empty overlay that held the focus hands it back with one more
            # rebuild; let that run so only the history binding can show it now.
            await _after_queued_callbacks(overlay)
            await _after_queued_callbacks(overlay)
            assert not overlay._rebuild_scheduled

            endpoints = [LocalFS(root=tmp_path), LocalFS(root=tmp_path / "journal")]
            source, destination = (connection_history_identity(None, fs) for fs in endpoints)
            journal.begin(
                source_uri="/report.csv",
                destination_uri="/report.csv",
                bytes_total=7,
                descriptor=TransferHistoryDescriptor(
                    "copy", source, destination, "/report.csv", "/report.csv", 7
                ),
            )
            await history.load()
            assert history.records, "precondition: the journal has a history record"
            await wait_until(
                lambda: not overlay.has_class("-hidden"), what="overlay shown by history"
            )
            assert not _rows(overlay), "no session transfer: the history binding showed it"
    finally:
        await history.shutdown()
        vm.dispose()
        hub.dispose()


@pytest.mark.asyncio
async def test_one_transfer_change_repaints_its_row_and_remounts_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hub: MessageHub[Message] = MessageHub()
    vm = TransfersVM(hub=hub, dispatcher=NULL_DISPATCHER)
    vm.construct()
    for index in range(30):
        hub.send(_queued(index))
    mounts: list[str] = []
    original_on_mount = TransferRowWidget.on_mount

    def counting_on_mount(row: TransferRowWidget) -> None:
        mounts.append(row.transfer_vm.id)
        original_on_mount(row)

    monkeypatch.setattr(TransferRowWidget, "on_mount", counting_on_mount)
    try:
        app = _OverlayApp(vm, hub=hub)
        async with app.run_test(size=(80, 40)):
            overlay = app.query_one(TransfersOverlay)
            await wait_until(lambda: len(_rows(overlay)) == 30, what="30 rows mounted")
            await _after_queued_callbacks(overlay)
            rows_before = _rows(overlay)
            mounts.clear()
            target = next(row for row in rows_before if row.transfer_vm.id == "queued-015")
            word = target.query_one(".transfer-state-word", Static)

            hub.send(_queued(15, TransferState.RUNNING))
            await wait_until(lambda: "50%" in str(word.render()), what="changed row repainted")
            await _after_queued_callbacks(overlay)

            assert mounts == [], f"a single change mounted rows: {mounts}"
            assert _rows(overlay) == rows_before
            assert target.has_class("-running")
    finally:
        vm.dispose()
        hub.dispose()


@pytest.mark.asyncio
async def test_a_burst_of_transfer_changes_rebuilds_the_overlay_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hub: MessageHub[Message] = MessageHub()
    vm = TransfersVM(hub=hub, dispatcher=NULL_DISPATCHER)
    vm.construct()
    hub.send(_queued(0))
    try:
        app = _OverlayApp(vm, hub=hub)
        async with app.run_test(size=(80, 40)):
            overlay = app.query_one(TransfersOverlay)
            await wait_until(lambda: len(_rows(overlay)) == 1, what="first row mounted")
            await _after_queued_callbacks(overlay)
            rebuilds: list[None] = []
            original = overlay._rebuild

            async def counting_rebuild() -> None:
                rebuilds.append(None)
                await original()

            monkeypatch.setattr(overlay, "_rebuild", counting_rebuild)
            for index in range(1, 21):
                hub.send(_queued(index))
            await _after_queued_callbacks(overlay)

            assert len(_rows(overlay)) == 21
            assert len(rebuilds) == 1, f"{len(rebuilds)} rebuilds for one burst of 20 changes"
    finally:
        vm.dispose()
        hub.dispose()


@pytest.mark.asyncio
async def test_new_transfer_rows_mount_in_one_call(monkeypatch: pytest.MonkeyPatch) -> None:
    """Mounting rows one call at a time is quadratic in Textual (see #227)."""
    hub: MessageHub[Message] = MessageHub()
    vm = TransfersVM(hub=hub, dispatcher=NULL_DISPATCHER)
    vm.construct()
    try:
        app = _OverlayApp(vm, hub=hub)
        async with app.run_test(size=(80, 40)):
            overlay = app.query_one(TransfersOverlay)
            container = overlay.query_one("#transfers-overlay-inner", VerticalScroll)
            await _after_queued_callbacks(overlay)
            mount_calls: list[int] = []
            original_mount = container.mount

            def counting_mount(*widgets: Widget, **kwargs: object) -> object:
                mount_calls.append(len(widgets))
                return original_mount(*widgets, **kwargs)  # type: ignore[arg-type]

            monkeypatch.setattr(container, "mount", counting_mount)
            for index in range(20):
                hub.send(_queued(index))
            await wait_until(lambda: len(_rows(overlay)) == 20, what="20 rows mounted")
            await _after_queued_callbacks(overlay)

            assert mount_calls == [20]
    finally:
        vm.dispose()
        hub.dispose()


@pytest.mark.asyncio
async def test_a_removed_transfer_row_releases_its_binding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import aws_tui.ui.widgets.transfers_overlay as module

    monkeypatch.setattr(module, "_LINGER_SECONDS", 0)
    hub: MessageHub[Message] = MessageHub()
    vm = TransfersVM(hub=hub, dispatcher=NULL_DISPATCHER)
    vm.construct()
    try:
        app = _OverlayApp(vm, hub=hub)
        async with app.run_test(size=(80, 24)):
            overlay = app.query_one(TransfersOverlay)
            hub.send(_queued(0, TransferState.RUNNING))
            await wait_until(lambda: len(_rows(overlay)) == 1, what="running row mounted")
            transfer = _rows(overlay)[0].transfer_vm
            await wait_until(
                lambda: len(transfer._property_changed_subject.observers) == 1,
                what="mounted row bound to its transfer",
            )

            hub.send(
                TransferProgressMessage(
                    transfer_id=transfer.id,
                    bytes_transferred=100,
                    bytes_total=100,
                    state=TransferState.COMPLETED,
                )
            )
            await wait_until(lambda: not _rows(overlay), what="finished row expired")
            await wait_until(
                lambda: not transfer._property_changed_subject.observers,
                what="removed row released its binding",
            )
    finally:
        vm.dispose()
        hub.dispose()
