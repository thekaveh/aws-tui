"""Durable lifecycle and endpoint-bound recovery contracts."""

from __future__ import annotations

import asyncio
import os
import threading
from dataclasses import replace
from pathlib import Path

import pytest
from vmx import NULL_DISPATCHER, MessageHub

from aws_tui.domain.cross_fs import ConflictResolution
from aws_tui.domain.filesystem import (
    ConflictError,
    NotFoundError,
    PermissionDeniedError,
    ProviderError,
)
from aws_tui.domain.local_fs import LocalFS
from aws_tui.domain.transfer_history import TransferHistoryDescriptor
from aws_tui.domain.transfer_journal import TransferJournal
from aws_tui.infra.connection_resolver import Connection
from aws_tui.vm.file_manager.dual_pane_vm import DualPaneVM
from aws_tui.vm.file_manager.pane_vm import PaneVM
from aws_tui.vm.file_manager.transfers_vm import TransfersVM
from aws_tui.vm.messages import (
    TransferCancelRequestedMessage,
    TransferProgressMessage,
    TransferState,
)
from tests.helpers import (
    EVENT_TIMEOUT_SECONDS,
    active_journals,
    local_transfer_filename,
    wait_until,
)

TRANSFER_NAME = local_transfer_filename()


def renamed_transfer_name(index):
    path = Path(TRANSFER_NAME)
    return f"{path.stem} ({index}){path.suffix}"


def identity(provider, connection=None):
    from aws_tui.vm.credential_recovery import connection_history_identity

    return connection_history_identity(connection, provider)


async def make_dual(tmp_path):
    source = tmp_path / "source"
    destination = tmp_path / "destination"
    source.mkdir()
    destination.mkdir()
    (source / TRANSFER_NAME).write_bytes(b"payload")
    hub = MessageHub()
    left_fs, right_fs = LocalFS(root=source), LocalFS(root=destination)
    left = PaneVM(
        provider=left_fs, hub=hub, dispatcher=NULL_DISPATCHER, transfer_connection=identity(left_fs)
    )
    right = PaneVM(
        provider=right_fs,
        hub=hub,
        dispatcher=NULL_DISPATCHER,
        transfer_connection=identity(right_fs),
    )
    journal = TransferJournal(base_dir=tmp_path / "journal")
    dual = DualPaneVM(
        left=left, right=right, hub=hub, dispatcher=NULL_DISPATCHER, transfer_journal=journal
    )
    dual.construct()
    await dual.setup()
    left.enter_multiselect_command.execute()
    left.select_all_command.execute()
    return dual, hub, journal, source, destination


@pytest.mark.parametrize(
    ("operation", "status"),
    [
        ("copy", "completed"),
        ("move", "completed"),
        ("skip", "skipped"),
        ("fail", "failed"),
        ("delete", "completed"),
    ],
)
async def test_real_operations_persist_truthful_history(tmp_path, operation, status):
    dual, _, journal, source, destination = await make_dual(tmp_path)
    try:
        if operation in {"skip", "fail"}:
            (destination / TRANSFER_NAME).write_bytes(b"existing")
        if operation == "delete":
            await dual.delete_in_focused()
        elif operation == "move":
            await dual.move_across()
        elif operation == "fail":
            with pytest.raises(ConflictError):
                await dual.copy_across()
        else:
            await dual.copy_across(
                on_conflict=ConflictResolution.SKIP
                if operation == "skip"
                else ConflictResolution.ERROR
            )
        records = journal.load_history()
        assert len(records) == 1
        record = records[0]
        assert record.status == status
        assert record.operation == (operation if operation in {"move", "delete"} else "copy")
        assert record.source_uri == f"/{TRANSFER_NAME}"
        assert record.bytes_total == 7
        assert record.bytes_done == (7 if status == "completed" and operation != "delete" else 0)
        assert record.failure_reason == ("conflict" if operation == "fail" else None)
        if operation in {"move", "delete"}:
            assert not (source / TRANSFER_NAME).exists()
    finally:
        await dual.shutdown()
        dual.dispose()


@pytest.mark.parametrize("operation", ["copy", "move"])
async def test_batch_items_after_a_failed_item_are_recorded_as_interrupted(tmp_path, operation):
    """The items after a failed item never ran, and the user did not cancel them.

    Before, their history records said "cancelled", as if the user had cancelled them.
    """
    dual, _, journal, source, destination = await make_dual(tmp_path)
    for name in ("b.txt", "c.txt"):
        (source / name).write_bytes(b"payload")
    await dual.left.refresh()
    dual.left.select_all_command.execute()
    names = [entry.entry.name for entry in dual.left.marked_entries]
    assert len(names) == 3
    (destination / names[0]).write_bytes(b"existing")
    try:
        with pytest.raises(ConflictError):
            await (dual.copy_across() if operation == "copy" else dual.move_across())
        records = {record.source_uri: record for record in journal.load_history()}
        assert records[f"/{names[0]}"].status == "failed"
        assert records[f"/{names[0]}"].failure_reason == "conflict"
        for name in names[1:]:
            record = records[f"/{name}"]
            assert (record.status, record.failure_reason, record.publication) == (
                "cancelled",
                "interrupted",
                "never_attempted",
            )
        assert {path.name for path in source.iterdir()} == set(names)
    finally:
        await dual.shutdown()
        dual.dispose()


async def test_batch_items_already_registered_when_a_begin_fails_are_recorded_as_interrupted(
    tmp_path, monkeypatch
):
    from aws_tui.vm.file_manager.transfer_runtime import HistoryWriteError

    dual, _, journal, source, _ = await make_dual(tmp_path)
    (source / "b.txt").write_bytes(b"payload")
    await dual.left.refresh()
    dual.left.select_all_command.execute()
    names = [entry.entry.name for entry in dual.left.marked_entries]
    assert len(names) == 2
    original = journal.begin

    def fail_second(**kwargs):
        if kwargs["source_uri"] == f"/{names[1]}":
            raise OSError("secret disk details")
        return original(**kwargs)

    monkeypatch.setattr(journal, "begin", fail_second)
    try:
        with pytest.raises(HistoryWriteError):
            await dual.copy_across()
        [record] = journal.load_history()
        assert record.source_uri == f"/{names[0]}"
        assert (record.status, record.failure_reason) == ("cancelled", "interrupted")
    finally:
        await dual.shutdown()
        dual.dispose()


@pytest.mark.parametrize("failure_count", [1, 2])
async def test_delete_attempts_all_targets_and_aggregates_truthful_history(
    tmp_path, monkeypatch, failure_count
):
    dual, _, journal, source, _ = await make_dual(tmp_path)
    for name in ("b.txt", "c.txt"):
        (source / name).write_bytes(b"payload")
    await dual.left.refresh()
    dual.left.select_all_command.execute()
    attempted = []
    real_delete = dual.left.provider.delete
    errors = {TRANSFER_NAME: PermissionDeniedError("permission refusal")}
    if failure_count == 2:
        errors["b.txt"] = OSError("provider refusal")

    async def delete(path, **kwargs):
        attempted.append(path.as_posix())
        if path.name in errors:
            raise errors[path.name]
        await real_delete(path, **kwargs)

    monkeypatch.setattr(dual.left.provider, "delete", delete)
    try:
        expected_error = PermissionDeniedError if failure_count == 1 else ProviderError
        with pytest.raises(expected_error) as caught:
            await dual.delete_in_focused()
        assert attempted == [f"/{TRANSFER_NAME}", "/b.txt", "/c.txt"]
        if failure_count == 1:
            assert str(caught.value) == f"failed to delete {TRANSFER_NAME!r}: permission refusal"
        else:
            assert (
                str(caught.value)
                == f"failed to delete 2 of 3 entries: {TRANSFER_NAME}, b.txt; first failure: permission refusal"
            )
        assert caught.value.__cause__ is errors[TRANSFER_NAME]
        assert {path.name for path in source.iterdir()} == set(errors)
        assert {entry.entry.name for entry in dual.left.entries} == set(errors)
        records = {record.source_uri: record for record in journal.load_history()}
        assert len(records) == 3
        for uri, record in records.items():
            failed = uri.removeprefix("/") in errors
            assert record.operation == "delete"
            assert record.destination_uri is None
            assert record.status == ("failed" if failed else "completed")
            assert record.publication == ("possibly_published" if failed else "confirmed_terminal")
            assert record.failure_reason == (
                "permission_denied"
                if uri == f"/{TRANSFER_NAME}"
                else "provider_error"
                if failed
                else None
            )
            assert record.bytes_done == 0
            assert record.bytes_total == 7
        assert not dual.transfer_runtime.owned_ids
    finally:
        await dual.shutdown()
        dual.dispose()


@pytest.mark.parametrize("cancellation", ["chip", "worker"])
async def test_delete_cancellation_stops_following_targets_and_drains_provider_and_disk(
    tmp_path, monkeypatch, cancellation
):
    dual, hub, journal, source, _ = await make_dual(tmp_path)
    for name in ("b.txt", "c.txt"):
        (source / name).write_bytes(b"payload")
    await dual.left.refresh()
    dual.left.select_all_command.execute()
    entered, draining, release_provider = asyncio.Event(), asyncio.Event(), asyncio.Event()
    disk_entered, release_disk = threading.Event(), threading.Event()
    attempted = []
    real_delete, real_terminal = dual.left.provider.delete, journal.mark_terminal

    async def delete(path, **kwargs):
        attempted.append(path.as_posix())
        if path.name == "b.txt":
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                draining.set()
                await release_provider.wait()
        await real_delete(path, **kwargs)

    def terminal(tid, **kwargs):
        if kwargs["status"] == "cancelled":
            disk_entered.set()
            assert release_disk.wait(10), "delete terminal disk barrier released"
        return real_terminal(tid, **kwargs)

    monkeypatch.setattr(dual.left.provider, "delete", delete)
    monkeypatch.setattr(journal, "mark_terminal", terminal)
    deletion = asyncio.create_task(dual.delete_in_focused())
    try:
        await wait_until(entered.is_set, what="second delete entered provider")
        assert not (source / TRANSFER_NAME).exists()
        if cancellation == "chip":
            tid = next(
                record.id for record in journal.load_history() if record.source_uri == "/b.txt"
            )
            hub.send(TransferCancelRequestedMessage(transfer_id=tid))
        else:
            deletion.cancel()
        await wait_until(draining.is_set, what="cancelled delete draining provider")
        assert not deletion.done()
        assert attempted == [f"/{TRANSFER_NAME}", "/b.txt"]
        release_provider.set()
        await wait_until(disk_entered.is_set, what="cancelled delete terminal disk write")
        if cancellation == "worker":
            deletion.cancel()
        assert not deletion.done()
        assert dual.transfer_runtime.disk.tasks
        assert (source / "b.txt").exists()
        assert (source / "c.txt").exists()
        release_disk.set()
        if cancellation == "worker":
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(deletion, 3)
        else:
            await asyncio.wait_for(deletion, 3)
        assert attempted == [f"/{TRANSFER_NAME}", "/b.txt"]
        assert {entry.entry.name for entry in dual.left.entries} == {"b.txt", "c.txt"}
        records = {record.source_uri: record for record in journal.load_history()}
        assert len(records) == 3
        assert records[f"/{TRANSFER_NAME}"].status == "completed"
        assert records[f"/{TRANSFER_NAME}"].publication == "confirmed_terminal"
        for uri, publication in (("/b.txt", "possibly_published"), ("/c.txt", "never_attempted")):
            assert records[uri].status == "cancelled"
            assert records[uri].publication == publication
            assert records[uri].failure_reason == "cancelled"
        assert not dual.transfer_runtime.disk.tasks
        assert not dual.transfer_runtime.owned_ids
        assert not dual.transfer_runtime.cancel_events
    finally:
        release_provider.set()
        release_disk.set()
        await dual.shutdown()
        dual.dispose()


async def test_delete_history_refusal_aborts_batch_before_provider_mutation(tmp_path, monkeypatch):
    from aws_tui.vm.file_manager.transfer_runtime import HistoryWriteError

    dual, _, journal, source, _ = await make_dual(tmp_path)
    (source / "b.txt").write_bytes(b"payload")
    await dual.left.refresh()
    dual.left.select_all_command.execute()
    attempts = []
    original = journal.mark_attempted

    def fail_first(tid):
        attempts.append(tid)
        if len(attempts) == 1:
            raise OSError("secret disk details")
        return original(tid)

    monkeypatch.setattr(journal, "mark_attempted", fail_first)
    try:
        with pytest.raises(HistoryWriteError, match="Transfer history could not be saved"):
            await dual.delete_in_focused()
        assert len(attempts) == 1
        assert {path.name for path in source.iterdir()} == {TRANSFER_NAME, "b.txt"}
        records = {record.source_uri: record for record in journal.load_history()}
        assert records[f"/{TRANSFER_NAME}"].status == "failed"
        assert records[f"/{TRANSFER_NAME}"].failure_reason == "persistence_error"
        assert records[f"/{TRANSFER_NAME}"].publication == "never_attempted"
        assert records["/b.txt"].status == "cancelled"
        assert records["/b.txt"].failure_reason == "interrupted"
        assert records["/b.txt"].publication == "never_attempted"
        assert dual.transfer_runtime.error_text == "Transfer history could not be saved."
    finally:
        await dual.shutdown()
        dual.dispose()


async def test_delete_repeated_cancellation_drains_pending_settlement_and_final_refresh(
    tmp_path, monkeypatch
):
    dual, hub, journal, source, _ = await make_dual(tmp_path)
    for name in ("b.txt", "c.txt"):
        (source / name).write_bytes(b"payload")
    await dual.left.refresh()
    dual.left.select_all_command.execute()
    provider_entered, refresh_entered, release_refresh = (
        asyncio.Event(),
        asyncio.Event(),
        asyncio.Event(),
    )
    disk_entered, release_disk = threading.Event(), threading.Event()
    real_delete = dual.left.provider.delete
    real_terminal, real_refresh = journal.mark_terminal, dual.left.refresh_after_mutation

    async def delete(path, **kwargs):
        if path.name == "b.txt":
            provider_entered.set()
            await asyncio.Event().wait()
        await real_delete(path, **kwargs)

    def terminal(tid, **kwargs):
        record = next(record for record in journal.load_history() if record.id == tid)
        if record.source_uri == "/c.txt":
            disk_entered.set()
            assert release_disk.wait(10), "pending delete settlement disk barrier released"
        return real_terminal(tid, **kwargs)

    async def refresh(*args, **kwargs):
        refresh_entered.set()
        await release_refresh.wait()
        await real_refresh(*args, **kwargs)

    monkeypatch.setattr(dual.left.provider, "delete", delete)
    monkeypatch.setattr(journal, "mark_terminal", terminal)
    # The final refresh reloads only the folder the delete ran in.
    monkeypatch.setattr(dual.left, "refresh_after_mutation", refresh)
    deletion = asyncio.create_task(dual.delete_in_focused())
    try:
        await wait_until(provider_entered.is_set, what="second delete waits for cancellation")
        tid = next(record.id for record in journal.load_history() if record.source_uri == "/b.txt")
        hub.send(TransferCancelRequestedMessage(transfer_id=tid))
        await wait_until(disk_entered.is_set, what="untouched delete terminal settlement entered")
        deletion.cancel()
        assert not deletion.done()
        release_disk.set()
        await wait_until(
            refresh_entered.is_set, what="final delete refresh entered after settlement"
        )
        deletion.cancel()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert not deletion.done(), "delete returned before owned final refresh drained"
        release_refresh.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(deletion, 3)
        assert {entry.entry.name for entry in dual.left.entries} == {"b.txt", "c.txt"}
        assert {path.name for path in source.iterdir()} == {"b.txt", "c.txt"}
        records = {record.source_uri: record.status for record in journal.load_history()}
        assert records == {
            f"/{TRANSFER_NAME}": "completed",
            "/b.txt": "cancelled",
            "/c.txt": "cancelled",
        }
        assert not dual.transfer_runtime.owned_ids
        assert not dual.transfer_runtime.disk.tasks
        assert not dual._refresh_tasks
    finally:
        release_disk.set()
        release_refresh.set()
        await dual.shutdown()
        dual.dispose()


async def test_binding_hash_captures_original_namespace_and_ignores_rotating_credentials(tmp_path):
    conn = Connection("original", "s3-compatible", "r", "config", endpoint_url="https://one")
    provider = LocalFS(root=tmp_path)
    bound = identity(provider, conn)
    assert bound == identity(provider, replace(conn, access_key_id="rotated"))
    assert bound != identity(LocalFS(root=tmp_path / "other"), conn)
    assert bound != identity(provider, replace(conn, endpoint_url="https://two"))
    pane = PaneVM(
        provider=provider,
        hub=MessageHub(),
        dispatcher=NULL_DISPATCHER,
        connection_key=(conn.kind, conn.name),
        transfer_connection=bound,
    )
    assert pane.transfer_connection == bound
    replacement = LocalFS(root=tmp_path / "other")
    await pane.swap_provider(replacement, connection_key=(conn.kind, conn.name))
    assert pane.transfer_connection is None
    pane.dispose()


async def history_case(tmp_path, *, operation="copy", attempted=False):
    from aws_tui.vm.file_manager.transfer_history_vm import (
        ResolvedTransferEndpoint,
        TransferHistoryVM,
    )

    dual, hub, journal, source, destination = await make_dual(tmp_path)
    src_identity, dst_identity = identity(dual.left.provider), identity(dual.right.provider)
    descriptor = TransferHistoryDescriptor(
        operation,
        src_identity,
        dst_identity if operation != "delete" else None,
        f"/{TRANSFER_NAME}",
        f"/{TRANSFER_NAME}" if operation != "delete" else None,
        7,
    )
    tid = journal.begin(
        source_uri=descriptor.source_uri,
        destination_uri=descriptor.destination_uri or "",
        bytes_total=7,
        descriptor=descriptor,
    )
    if attempted:
        journal.mark_attempted(tid)
    resolutions = []
    providers = {src_identity: dual.left.provider, dst_identity: dual.right.provider}

    async def resolve(endpoint):
        resolutions.append(endpoint)
        return ResolvedTransferEndpoint(providers[endpoint], endpoint)

    vm = TransferHistoryVM(
        journal=journal,
        resolve_endpoint=resolve,
        hub=hub,
        dispatcher=NULL_DISPATCHER,
        runtime=dual.transfer_runtime,
    )
    await vm.load()
    return vm, dual, tid, source, destination, providers, resolutions


async def choose_error(plan):
    assert plan.source_uri == f"/{TRANSFER_NAME}"
    return ConflictResolution.ERROR


@pytest.mark.parametrize("operation", ["copy", "move", "delete", "skip", "fail", "rename", "retry"])
async def test_windows_compatible_fixture_branch_runs_localfs_lifecycle(
    tmp_path, monkeypatch, operation
):
    # Exercise the Windows naming branch on the host without changing os or
    # pathlib's platform. This is local filesystem evidence, not a Windows run.
    assert local_transfer_filename(platform="linux") == "a?#%.txt"
    name = local_transfer_filename(platform="win32")
    assert name == "a#%.txt"
    monkeypatch.setattr(f"{__name__}.TRANSFER_NAME", name)
    vm = None
    if operation == "retry":
        vm, dual, original_id, source, destination, _, _ = await history_case(tmp_path)
        journal = dual._journal
    else:
        dual, _, journal, source, destination = await make_dual(tmp_path)
    try:
        if operation in {"skip", "fail", "rename"}:
            (destination / name).write_bytes(b"existing")
        if operation == "retry":
            transfer_id = await vm.retry(original_id, choose_error)
            assert transfer_id != original_id
        elif operation == "delete":
            await dual.delete_in_focused()
        elif operation == "move":
            await dual.move_across()
        elif operation == "fail":
            with pytest.raises(ConflictError):
                await dual.copy_across()
        else:
            await dual.copy_across(
                on_conflict={
                    "skip": ConflictResolution.SKIP,
                    "rename": ConflictResolution.RENAME,
                }.get(operation, ConflictResolution.ERROR)
            )
        records = journal.load_history()
        terminal = next(record for record in records if record.finished_at is not None)
        assert terminal.source_uri == f"/{name}"
        assert terminal.status == {"skip": "skipped", "fail": "failed"}.get(operation, "completed")
        assert terminal.operation == (operation if operation in {"move", "delete"} else "copy")
        assert terminal.failure_reason == ("conflict" if operation == "fail" else None)
        assert terminal.bytes_total == 7
        if operation in {"move", "delete"}:
            assert not (source / name).exists()
        else:
            assert (source / name).read_bytes() == b"payload"
        if operation == "delete":
            assert terminal.destination_uri is None
            assert list(destination.iterdir()) == []
        elif operation == "rename":
            assert terminal.destination_uri == f"/{renamed_transfer_name(1)}"
            assert (destination / renamed_transfer_name(1)).read_bytes() == b"payload"
            assert (destination / name).read_bytes() == b"existing"
        else:
            assert terminal.destination_uri == f"/{name}"
            assert (destination / name).read_bytes() == (
                b"existing" if operation in {"skip", "fail"} else b"payload"
            )
        assert not dual.transfer_runtime.owned_ids
    finally:
        if vm is not None:
            await vm.shutdown()
        await dual.shutdown()
        dual.dispose()


async def test_recheck_keeps_outcome_unknown_and_retry_creates_new_progress_id(tmp_path):
    vm, dual, tid, _, destination, _, resolutions = await history_case(tmp_path, attempted=True)
    transfers = TransfersVM(hub=dual.hub, dispatcher=NULL_DISPATCHER)
    transfers.construct()
    try:
        from aws_tui.vm.file_manager.transfer_history_vm import RecoveryRefused

        with pytest.raises(RecoveryRefused, match="Recheck"):
            await vm.retry(tid, choose_error)
        inspection = await vm.recheck(tid)
        assert inspection.source is not None
        assert inspection.destination is None
        assert inspection.retry_eligible
        assert vm.records[0].status == "outcome_unknown"
        assert vm.records[0].publication == "possibly_published"
        new_id = await vm.retry(tid, choose_error)
        assert new_id != tid
        assert (destination / TRANSFER_NAME).read_bytes() == b"payload"
        assert transfers.transfers[0].id == new_id
        assert transfers.transfers[0].state == TransferState.COMPLETED
        assert len(resolutions) == 6
    finally:
        await vm.shutdown()
        dual.dispose()
        transfers.dispose()


@pytest.mark.parametrize("operation", ["move", "delete"])
async def test_noncopy_retry_refused_without_mutation(tmp_path, operation):
    from aws_tui.vm.file_manager.transfer_history_vm import RecoveryRefused

    vm, dual, tid, source, destination, _, _ = await history_case(tmp_path, operation=operation)
    try:
        with pytest.raises(RecoveryRefused):
            await vm.retry(tid, choose_error)
        assert (source / TRANSFER_NAME).exists()
        assert not (destination / TRANSFER_NAME).exists()
    finally:
        await vm.shutdown()
        dual.dispose()


@pytest.mark.parametrize("change", ["identity", "source", "destination"])
async def test_retry_revalidates_after_fresh_decision(tmp_path, change):
    from aws_tui.vm.file_manager.transfer_history_vm import (
        RecoveryRefused,
        ResolvedTransferEndpoint,
    )

    vm, dual, tid, source, destination, _, _ = await history_case(tmp_path)

    async def decide(plan):
        if change == "identity":

            async def redirected(endpoint):
                return ResolvedTransferEndpoint(
                    dual.left.provider, identity(LocalFS(root=tmp_path / "changed"))
                )

            vm._resolve_endpoint = redirected
        elif change == "source":
            (source / TRANSFER_NAME).write_bytes(b"changed")
        else:
            (destination / TRANSFER_NAME).write_bytes(b"unrelated")
        return ConflictResolution.OVERWRITE

    try:
        with pytest.raises(RecoveryRefused):
            await vm.retry(tid, decide)
        assert (
            not destination.joinpath(TRANSFER_NAME).exists()
            or destination.joinpath(TRANSFER_NAME).read_bytes() == b"unrelated"
        )
        assert len(vm.records) == 1
    finally:
        await vm.shutdown()
        dual.dispose()


async def test_recheck_existing_destination_never_claims_success(tmp_path):
    vm, dual, tid, _, destination, _, _ = await history_case(tmp_path, attempted=True)
    (destination / TRANSFER_NAME).write_bytes(b"payload")
    try:
        observed = await vm.recheck(tid)
        assert observed.destination.size == 7
        assert not observed.retry_eligible
        assert vm.records[0].status == "outcome_unknown"
    finally:
        await vm.shutdown()
        dual.dispose()


@pytest.mark.parametrize("error", [NotFoundError("secret"), PermissionDeniedError("secret")])
async def test_source_errors_are_fixed_safe_refusals(tmp_path, error):
    from aws_tui.vm.file_manager.transfer_history_vm import RecoveryRefused

    vm, dual, tid, _, _, _, _ = await history_case(tmp_path)

    async def failed_stat(path):
        raise error

    dual.left.provider.stat = failed_stat
    try:
        with pytest.raises(RecoveryRefused) as caught:
            await vm.retry(tid, choose_error)
        assert "secret" not in str(caught.value)
        assert caught.value.reason in {"not_found", "permission_denied"}
    finally:
        await vm.shutdown()
        dual.dispose()


@pytest.mark.parametrize("stage", ["begin", "mark_attempted"])
async def test_begin_and_attempt_failures_refuse_provider_mutation(tmp_path, monkeypatch, stage):
    dual, _, journal, _, destination = await make_dual(tmp_path)

    def fail(*args, **kwargs):
        raise OSError("secret disk details")

    monkeypatch.setattr(journal, stage, fail)
    try:
        with pytest.raises(Exception, match="history"):
            await dual.copy_across()
        assert not (destination / TRANSFER_NAME).exists()
    finally:
        await dual.shutdown()
        dual.dispose()


async def test_terminal_write_failure_preserves_live_provider_success(tmp_path, monkeypatch):
    dual, hub, journal, _, destination = await make_dual(tmp_path)
    states = []
    hub.messages.subscribe(
        lambda m: states.append(m.state) if isinstance(m, TransferProgressMessage) else None
    )

    def fail(*args, **kwargs):
        raise OSError("secret disk details")

    monkeypatch.setattr(journal, "mark_terminal", fail)
    try:
        await dual.copy_across()
        assert (destination / TRANSFER_NAME).read_bytes() == b"payload"
        assert states[-1] == TransferState.COMPLETED
        assert dual.transfer_runtime.error_text == "Transfer history could not be saved."
        assert journal.load_history()[0].status == "outcome_unknown"
    finally:
        await dual.shutdown()
        dual.dispose()


async def test_owned_disk_begin_drains_cancellation_and_excludes_active_metadata(
    tmp_path, monkeypatch
):
    from aws_tui.vm.file_manager.transfer_history_vm import TransferHistoryVM

    dual, hub, journal, _, destination = await make_dual(tmp_path)
    entered, release = threading.Event(), threading.Event()
    original = journal.begin

    def blocked_begin(**kwargs):
        tid = original(**kwargs)
        entered.set()
        assert release.wait(5)
        return tid

    monkeypatch.setattr(journal, "begin", blocked_begin)
    vm = TransferHistoryVM(
        journal=journal,
        resolve_endpoint=lambda _: None,
        hub=hub,
        dispatcher=NULL_DISPATCHER,
        runtime=dual.transfer_runtime,
    )
    transfer = asyncio.create_task(dual.copy_across())
    assert await asyncio.to_thread(entered.wait, 2)
    transfer.cancel()
    shutdown = asyncio.create_task(dual.shutdown())
    await vm.load()
    assert vm.records == ()
    assert not transfer.done()
    assert not shutdown.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(transfer, 3)
    await asyncio.wait_for(shutdown, 3)
    assert not destination.joinpath(TRANSFER_NAME).exists()
    await vm.load()
    assert vm.records[0].status == "cancelled"
    await vm.shutdown()
    dual.dispose()


async def test_clear_preserves_active_journal_and_corrupt_metadata(tmp_path):
    vm, dual, tid, source, destination, _, _ = await history_case(tmp_path)
    corrupt = tmp_path / "journal" / "not-owned.jsonl"
    corrupt.write_text("garbage")
    dual.transfer_runtime.owned_ids.add(tid)
    try:
        await vm.clear()
        assert dual._journal.load_history()[0].id == tid
        assert corrupt.read_text() == "garbage"
        assert source.joinpath(TRANSFER_NAME).exists()
        assert not destination.joinpath(TRANSFER_NAME).exists()
        dual.transfer_runtime.owned_ids.remove(tid)
        await vm.clear()
        assert dual._journal.load_history() == ()
        assert corrupt.exists()
    finally:
        await vm.shutdown()
        dual.dispose()


async def test_only_a_full_clear_ends_the_history_save_warning(tmp_path):
    """The save warning stayed for the whole session, even after a Clear removed the history it was about."""
    vm, dual, tid, _source, _destination, _, _ = await history_case(tmp_path)
    runtime = dual.transfer_runtime
    warning = "Transfer history could not be saved."
    try:
        runtime._feedback()
        await vm.load()
        assert runtime.error_text == warning
        runtime.owned_ids.add(tid)
        await vm.clear()
        assert runtime.error_text == warning
        runtime.owned_ids.remove(tid)
        await vm.clear()
        assert dual._journal.load_history() == ()
        assert runtime.error_text is None
    finally:
        await vm.shutdown()
        dual.dispose()


async def test_clear_preserves_terminal_summary_while_publication_purge_drains(
    tmp_path, monkeypatch
):
    from aws_tui.vm.file_manager.transfer_history_vm import TransferHistoryVM

    dual, hub, journal, _, destination = await make_dual(tmp_path)
    entered, release = threading.Event(), threading.Event()
    original = journal.purge

    def blocked_purge(tid):
        entered.set()
        assert release.wait(5)
        original(tid)

    monkeypatch.setattr(journal, "purge", blocked_purge)
    vm = TransferHistoryVM(
        journal, lambda _: None, hub, NULL_DISPATCHER, runtime=dual.transfer_runtime
    )
    transfer = asyncio.create_task(dual.copy_across())
    assert await asyncio.to_thread(entered.wait, 2)
    clearing = asyncio.create_task(vm.clear())
    assert journal.history_store.load()[0].status == "completed"
    assert not clearing.done()
    release.set()
    await asyncio.wait_for(transfer, 3)
    await asyncio.wait_for(clearing, 3)
    assert destination.joinpath(TRANSFER_NAME).read_bytes() == b"payload"
    await vm.shutdown()
    dual.dispose()


async def test_domain_clear_excludes_owned_terminal_summary_and_journal(tmp_path):
    vm, dual, tid, _, _, _, _ = await history_case(tmp_path)
    other = dual._journal.begin(
        source_uri=f"/{TRANSFER_NAME}",
        destination_uri="/b",
        bytes_total=7,
        descriptor=TransferHistoryDescriptor(
            "copy",
            vm.records[0].source_connection,
            vm.records[0].destination_connection,
            f"/{TRANSFER_NAME}",
            "/b",
            7,
        ),
    )
    dual._journal.mark_terminal(tid, status="completed", bytes_done=7, bytes_total=7)
    dual._journal.clear_history(exclude_ids=frozenset({tid, other}))
    assert {record.id for record in dual._journal.load_history()} == {tid, other}
    dual._journal.clear_history(exclude_ids=frozenset({tid}))
    assert [record.id for record in dual._journal.load_history()] == [tid]
    await vm.shutdown()
    dual.dispose()


async def test_shutdown_cancels_retry_waiting_for_decision(tmp_path):
    vm, dual, tid, _, destination, _, _ = await history_case(tmp_path)
    deciding = asyncio.Event()

    async def decide(plan):
        deciding.set()
        await asyncio.Event().wait()

    task = asyncio.create_task(vm.retry(tid, decide))
    await asyncio.wait_for(deciding.wait(), timeout=EVENT_TIMEOUT_SECONDS)
    await asyncio.wait_for(vm.shutdown(), 2)
    assert task.done()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not destination.joinpath(TRANSFER_NAME).exists()
    dual.dispose()


async def test_loading_failure_is_safe_and_clear_failure_is_reported(tmp_path, monkeypatch):
    from aws_tui.vm.file_manager.transfer_history_vm import RecoveryRefused

    vm, dual, _tid, _, _, _, _ = await history_case(tmp_path)

    def fail():
        raise OSError("secret diagnostic")

    monkeypatch.setattr(dual._journal, "load_history", fail)
    await vm.load()
    assert vm.load_state == "error"
    assert vm.error_text == "Transfer history could not be loaded."

    def failed_clear(**kwargs):
        raise OSError("secret diagnostic")

    monkeypatch.setattr(dual._journal, "clear_history", failed_clear)
    with pytest.raises(RecoveryRefused, match="could not be cleared"):
        await vm.clear()
    assert vm.error_text == "Transfer history could not be cleared."
    await vm.shutdown()
    dual.dispose()


async def test_staged_recovery_moves_binding_atomically_with_provider(tmp_path):
    dual, hub, _, _, destination = await make_dual(tmp_path)
    original = dual.left.transfer_connection
    replacement = LocalFS(root=destination)
    bound = identity(replacement)
    stage = await dual.left.stage_provider_recovery(
        replacement,
        path=dual.left.path,
        identity_label="recovered",
        path_protocol="",
        connection_key=("aws", "original"),
        transfer_connection=bound,
    )
    assert dual.left.transfer_connection == original
    seen = []
    hub.messages.subscribe(
        lambda _: seen.append((dual.left.provider, dual.left.transfer_connection))
    )
    dual.left.commit_provider_recovery(stage)
    assert seen
    assert all(provider is replacement and binding == bound for provider, binding in seen)
    dual.dispose()


@pytest.mark.parametrize("total", [None, 0])
async def test_unknown_and_zero_observed_totals_survive_terminal_storage(tmp_path, total):
    from aws_tui.domain.filesystem import TransferProgress

    dual, _, journal, _, _ = await make_dual(tmp_path)
    tids = await dual._pre_register_pending(list(dual.left.marked_entries), dual.left, dual.right)
    entry, tid = tids[0]

    async def operation(source, destination, *, progress, on_conflict):
        progress(TransferProgress(0, total))
        return True

    assert await dual._run_one_transfer(
        operation=operation,
        src_path=None,
        dst_path=None,
        on_conflict=ConflictResolution.ERROR,
        transfer_id=tid,
        entry=entry,
    )
    await dual._mark_transfer_completed(tid, entry)
    dual.transfer_runtime.release(tid)
    assert journal.load_history()[0].bytes_total == total
    assert journal.load_history()[0].bytes_done == 0
    dual.dispose()


async def test_repeated_cancellation_settles_every_unconsumed_pending_row(tmp_path, monkeypatch):
    dual, _, journal, source, _ = await make_dual(tmp_path)
    (source / "b").write_bytes(b"b")
    (source / "c").write_bytes(b"c")
    await dual.left.refresh()
    dual.left.enter_multiselect_command.execute()
    dual.left.select_all_command.execute()
    provider_started = asyncio.Event()

    async def blocked_read(*args, **kwargs):
        provider_started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(dual.left.provider, "read_stream", blocked_read)
    entered, release = threading.Event(), threading.Event()
    original = journal.mark_terminal
    calls = 0

    def blocked_terminal(tid, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            entered.set()
            assert release.wait(5)
        original(tid, **kwargs)

    monkeypatch.setattr(journal, "mark_terminal", blocked_terminal)
    transfer = asyncio.create_task(dual.copy_across())
    await asyncio.wait_for(provider_started.wait(), timeout=EVENT_TIMEOUT_SECONDS)
    transfer.cancel()
    assert await asyncio.to_thread(entered.wait, 2)
    transfer.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(transfer, 3)
    records = journal.load_history()
    assert len(records) == 3
    assert all(record.status == "cancelled" for record in records)
    # The user cancelled the batch, so no record calls it interrupted.
    assert all(record.failure_reason == "cancelled" for record in records)
    assert not dual.transfer_runtime.owned_ids
    dual.dispose()


async def test_cancelled_display_row_stays_owned_until_provider_cleanup_drains(
    tmp_path, monkeypatch
):
    from aws_tui.vm.file_manager.transfer_history_vm import TransferHistoryVM

    dual, hub, journal, _, destination = await make_dual(tmp_path)
    transfers = TransfersVM(hub=hub, dispatcher=NULL_DISPATCHER)
    transfers.construct()
    vm = TransferHistoryVM(
        journal, lambda _: None, hub, NULL_DISPATCHER, runtime=dual.transfer_runtime
    )
    started, draining, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def read(*args, **kwargs):
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            draining.set()
            await release.wait()
            raise

    monkeypatch.setattr(dual.left.provider, "read_stream", read)
    transfer = asyncio.create_task(dual.copy_across())
    await asyncio.wait_for(started.wait(), timeout=EVENT_TIMEOUT_SECONDS)
    tid = transfers.transfers[0].id
    transfers.cancel(tid)
    await asyncio.wait_for(draining.wait(), timeout=EVENT_TIMEOUT_SECONDS)
    assert transfers.transfers[0].state == TransferState.CANCELLED
    assert tid in dual.transfer_runtime.owned_ids
    await vm.load()
    assert vm.records == ()
    await vm.clear()
    assert journal.load_history()[0].id == tid
    assert not destination.joinpath(TRANSFER_NAME).exists()
    release.set()
    await asyncio.wait_for(transfer, 3)
    await vm.load()
    assert vm.records[0].status == "cancelled"
    assert not dual.transfer_runtime.owned_ids
    await vm.shutdown()
    dual.dispose()
    transfers.dispose()


async def test_disk_calls_leave_loop_but_hub_updates_remain_on_loop(tmp_path, monkeypatch):
    dual, hub, journal, _, _ = await make_dual(tmp_path)
    loop_thread = threading.get_ident()
    writers, observers = [], []
    for name in ("begin", "mark_attempted", "mark_terminal"):
        original = getattr(journal, name)

        def wrapped(*args, _original=original, **kwargs):
            writers.append(threading.get_ident())
            return _original(*args, **kwargs)

        monkeypatch.setattr(journal, name, wrapped)
    hub.messages.subscribe(lambda _: observers.append(threading.get_ident()))
    await dual.copy_across()
    assert len(writers) == 3
    assert all(thread != loop_thread for thread in writers)
    assert observers
    assert set(observers) == {loop_thread}
    dual.dispose()


async def test_retry_provider_failure_has_safe_category_and_durable_new_outcome(
    tmp_path, monkeypatch
):
    from aws_tui.vm.file_manager.transfer_history_vm import RecoveryRefused

    vm, dual, tid, _, _, _, _ = await history_case(tmp_path)

    async def fail(*args, **kwargs):
        raise PermissionDeniedError("secret endpoint credential diagnostic")

    monkeypatch.setattr(dual.left.provider, "read_stream", fail)
    try:
        with pytest.raises(RecoveryRefused) as caught:
            await vm.retry(tid, choose_error)
        assert caught.value.reason == "permission_denied"
        assert "secret" not in str(caught.value)
        await vm.load()
        new_record = next(record for record in vm.records if record.id != tid)
        assert new_record.status == "failed"
        assert new_record.failure_reason == "permission_denied"
    finally:
        await vm.shutdown()
        dual.dispose()


@pytest.mark.parametrize("operation", ["copy", "move"])
async def test_rename_history_binds_each_effective_destination_before_publication(
    tmp_path, monkeypatch, operation
):
    dual, _, journal, source, destination = await make_dual(tmp_path)
    (destination / TRANSFER_NAME).write_bytes(b"unrelated original")
    original_publish = dual.right.provider.atomic_publish_no_replace
    observed = []

    async def collide_once(stage, target, **kwargs):
        record = journal.load_history()[0]
        observed.append((target.as_posix(), record.destination_uri))
        if len(observed) == 1:
            (destination / target.name).write_bytes(b"unrelated collision")
        return await original_publish(stage, target, **kwargs)

    monkeypatch.setattr(dual.right.provider, "atomic_publish_no_replace", collide_once)
    try:
        if operation == "move":
            await dual.move_across(on_conflict=ConflictResolution.RENAME)
        else:
            await dual.copy_across(on_conflict=ConflictResolution.RENAME)
        assert observed == [
            (f"/{renamed_transfer_name(1)}", f"/{renamed_transfer_name(1)}"),
            (f"/{renamed_transfer_name(2)}", f"/{renamed_transfer_name(2)}"),
        ]
        assert journal.load_history()[0].destination_uri == f"/{renamed_transfer_name(2)}"
        assert (destination / renamed_transfer_name(2)).read_bytes() == b"payload"
        assert source.joinpath(TRANSFER_NAME).exists() is (operation == "copy")
    finally:
        await dual.shutdown()
        dual.dispose()


async def test_renamed_interrupted_publication_rechecks_actual_target(tmp_path, monkeypatch):
    from aws_tui.vm.file_manager.transfer_history_vm import (
        ResolvedTransferEndpoint,
        TransferHistoryVM,
    )

    dual, hub, journal, _, destination = await make_dual(tmp_path)
    (destination / TRANSFER_NAME).write_bytes(b"unrelated")

    def fail_terminal(*args, **kwargs):
        raise OSError("terminal disk failure")

    monkeypatch.setattr(journal, "mark_terminal", fail_terminal)
    await dual.copy_across(on_conflict=ConflictResolution.RENAME)
    destination.joinpath(TRANSFER_NAME).unlink()
    providers = {
        dual.left.transfer_connection: dual.left.provider,
        dual.right.transfer_connection: dual.right.provider,
    }

    async def resolve(endpoint):
        return ResolvedTransferEndpoint(providers[endpoint], endpoint)

    vm = TransferHistoryVM(journal, resolve, hub, NULL_DISPATCHER, runtime=dual.transfer_runtime)
    try:
        await vm.load()
        record = vm.records[0]
        assert record.destination_uri == f"/{renamed_transfer_name(1)}"
        assert record.status == "outcome_unknown"
        observed = await vm.recheck(record.id)
        assert observed.destination is not None
        assert not observed.retry_eligible
    finally:
        await vm.shutdown()
        dual.dispose()


async def test_retry_rename_records_actual_target(tmp_path):
    vm, dual, tid, _, destination, _, _ = await history_case(tmp_path)
    destination.joinpath(TRANSFER_NAME).write_bytes(b"unrelated")

    async def choose_rename(plan):
        assert plan.destination is not None
        return ConflictResolution.RENAME

    try:
        new_id = await vm.retry(tid, choose_rename)
        record = next(record for record in vm.records if record.id == new_id)
        assert record.destination_uri == f"/{renamed_transfer_name(1)}"
        assert destination.joinpath(renamed_transfer_name(1)).read_bytes() == b"payload"
    finally:
        await vm.shutdown()
        dual.dispose()


async def select_tree(dual, source, *, empty=False):
    source.joinpath("tree").mkdir()
    if not empty:
        source.joinpath("tree", "a").write_bytes(b"abc")
        source.joinpath("tree", "b").write_bytes(b"12345")
    await dual.left.refresh()
    dual.left.enter_multiselect_command.execute()
    tree = next(entry for entry in dual.left.entries if entry.entry.name == "tree")
    dual.left.set_marked_entries([tree], marked=True)


@pytest.mark.parametrize("operation", ["copy", "move"])
@pytest.mark.parametrize("empty", [False, True])
async def test_recursive_history_aggregates_children_and_keeps_total_unknown(
    tmp_path, operation, empty
):
    dual, _, journal, source, destination = await make_dual(tmp_path)
    await select_tree(dual, source, empty=empty)
    try:
        if operation == "move":
            await dual.move_across()
        else:
            await dual.copy_across()
        record = journal.load_history()[0]
        assert record.status == "completed"
        assert record.bytes_done == (0 if empty else 8)
        assert record.bytes_total is None
        assert destination.joinpath("tree").is_dir()
    finally:
        await dual.shutdown()
        dual.dispose()


@pytest.mark.parametrize("operation", ["copy", "move", "retry"])
@pytest.mark.parametrize("outcome", ["failure", "cancelled"])
async def test_recursive_partial_history_has_aggregate_bytes_and_unknown_total(
    tmp_path, monkeypatch, outcome, operation
):
    dual, hub, journal, source, _ = await make_dual(tmp_path)
    await select_tree(dual, source)
    second_started = asyncio.Event()
    original_read = dual.left.provider.read_stream

    async def read(path, **kwargs):
        if path.name == "b":
            if outcome == "failure":
                raise PermissionDeniedError("safe category")
            second_started.set()
            await asyncio.Event().wait()
        return await original_read(path, **kwargs)

    monkeypatch.setattr(dual.left.provider, "read_stream", read)
    vm = None
    if operation == "retry":
        from aws_tui.vm.file_manager.transfer_history_vm import (
            RecoveryRefused,
            ResolvedTransferEndpoint,
            TransferHistoryVM,
        )

        async def resolve(endpoint):
            provider = (
                dual.left.provider
                if endpoint == dual.left.transfer_connection
                else dual.right.provider
            )
            return ResolvedTransferEndpoint(provider, endpoint)

        vm = TransferHistoryVM(
            journal, resolve, hub, NULL_DISPATCHER, runtime=dual.transfer_runtime
        )
        descriptor = TransferHistoryDescriptor(
            "copy",
            dual.left.transfer_connection,
            dual.right.transfer_connection,
            "/tree",
            "/tree",
            None,
        )
        tid = journal.begin(source_uri="/tree", destination_uri="/tree", descriptor=descriptor)
        await vm.load()

        async def decide(plan):
            return ConflictResolution.ERROR

        transfer = asyncio.create_task(vm.retry(tid, decide))
    else:
        transfer = asyncio.create_task(
            dual.move_across() if operation == "move" else dual.copy_across()
        )
    try:
        if outcome == "cancelled":
            await asyncio.wait_for(second_started.wait(), timeout=EVENT_TIMEOUT_SECONDS)
            transfer.cancel()
            with pytest.raises(asyncio.CancelledError):
                await transfer
        else:
            if operation == "retry":
                with pytest.raises(RecoveryRefused) as refused:
                    await transfer
                assert refused.value.reason == "permission_denied"
            else:
                with pytest.raises(PermissionDeniedError):
                    await transfer
        record = next(record for record in journal.load_history() if record.finished_at is not None)
        assert record.status == ("failed" if outcome == "failure" else "cancelled")
        assert record.bytes_done == 3
        assert record.bytes_total is None
    finally:
        if vm is not None:
            await vm.shutdown()
        await dual.shutdown()
        dual.dispose()


async def test_recursive_retry_uses_aggregate_accounting(tmp_path):
    vm, dual, _, source, destination, _, _ = await history_case(tmp_path)
    await select_tree(dual, source)
    descriptor = TransferHistoryDescriptor(
        "copy",
        dual.left.transfer_connection,
        dual.right.transfer_connection,
        "/tree",
        "/tree",
        None,
    )
    tid = dual._journal.begin(source_uri="/tree", destination_uri="/tree", descriptor=descriptor)
    await vm.load()

    async def decide(plan):
        assert plan.source.size is None
        return ConflictResolution.ERROR

    try:
        new_id = await vm.retry(tid, decide)
        record = next(record for record in vm.records if record.id == new_id)
        assert record.bytes_done == 8
        assert record.bytes_total is None
        assert destination.joinpath("tree", "a").read_bytes() == b"abc"
    finally:
        await vm.shutdown()
        dual.dispose()


async def test_destination_intent_write_failure_refuses_rename_mutation(tmp_path, monkeypatch):
    dual, _, journal, _, destination = await make_dual(tmp_path)
    destination.joinpath(TRANSFER_NAME).write_bytes(b"unrelated")

    def fail(*args, **kwargs):
        raise OSError("safe disk category")

    monkeypatch.setattr(journal, "mark_destination", fail)
    try:
        with pytest.raises(Exception, match="history could not be saved"):
            await dual.copy_across(on_conflict=ConflictResolution.RENAME)
        assert destination.joinpath(TRANSFER_NAME).read_bytes() == b"unrelated"
        assert set(path.name for path in destination.iterdir()) == {TRANSFER_NAME}
        assert journal.load_history()[0].failure_reason == "persistence_error"
    finally:
        await dual.shutdown()
        dual.dispose()


async def test_retry_renamed_publication_stays_ambiguous_at_actual_target(tmp_path, monkeypatch):
    vm, dual, tid, _, destination, _, _ = await history_case(tmp_path)
    destination.joinpath(TRANSFER_NAME).write_bytes(b"unrelated")

    def fail(*args, **kwargs):
        raise OSError("terminal disk category")

    monkeypatch.setattr(dual._journal, "mark_terminal", fail)

    async def rename(plan):
        return ConflictResolution.RENAME

    try:
        new_id = await vm.retry(tid, rename)
        destination.joinpath(TRANSFER_NAME).unlink()
        record = next(record for record in vm.records if record.id == new_id)
        assert record.destination_uri == f"/{renamed_transfer_name(1)}"
        assert record.status == "outcome_unknown"
        result = await vm.recheck(new_id)
        assert result.destination is not None
        assert not result.retry_eligible
    finally:
        await vm.shutdown()
        dual.dispose()


async def test_cancel_during_effective_destination_write_drains_before_mutation(
    tmp_path, monkeypatch
):
    dual, _, journal, _, destination = await make_dual(tmp_path)
    destination.joinpath(TRANSFER_NAME).write_bytes(b"unrelated")
    entered, release = threading.Event(), threading.Event()
    original = journal.mark_destination

    def blocked(tid, **kwargs):
        original(tid, **kwargs)
        entered.set()
        assert release.wait(5)

    monkeypatch.setattr(journal, "mark_destination", blocked)
    transfer = asyncio.create_task(dual.copy_across(on_conflict=ConflictResolution.RENAME))
    assert await asyncio.to_thread(entered.wait, 2)
    assert journal.load_history()[0].destination_uri == f"/{renamed_transfer_name(1)}"
    assert set(path.name for path in destination.iterdir()) == {TRANSFER_NAME}
    transfer.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(transfer, 3)
    record = journal.load_history()[0]
    assert record.status == "cancelled"
    assert record.destination_uri == f"/{renamed_transfer_name(1)}"
    assert set(path.name for path in destination.iterdir()) == {TRANSFER_NAME}
    await dual.shutdown()
    dual.dispose()


async def test_history_retry_rechecks_protection_after_confirmation(tmp_path):
    from aws_tui.domain.mutation_guard import ConnectionProtectedError, GuardedRemote
    from aws_tui.vm.file_manager.transfer_history_vm import RecoveryRefused

    vm, dual, tid, _, destination, providers, _ = await history_case(tmp_path)
    protected = False

    async def check():
        if protected:
            raise ConnectionProtectedError("Connection is protected; remote changes are blocked")

    dest_identity = identity(dual.right.provider)
    providers[dest_identity] = GuardedRemote(providers[dest_identity], check)

    async def decide(plan):
        nonlocal protected
        protected = True
        return ConflictResolution.ERROR

    try:
        with pytest.raises(RecoveryRefused) as refused:
            await vm.retry(tid, decide)
        assert refused.value.reason == "permission_denied"
        assert "Settings" in str(refused.value)
        assert list(destination.iterdir()) == []
    finally:
        await vm.shutdown()
        await dual.shutdown()
        dual.dispose()


async def test_overlapping_loads_keep_the_newer_result(tmp_path, monkeypatch):
    vm, dual, tid, _, _, _, _ = await history_case(tmp_path)
    original = dual._journal.load_history
    gate = threading.Event()
    calls: list[int] = []

    def slow_then_real():
        calls.append(1)
        if len(calls) == 1:
            gate.wait(5)
            return ()
        return original()

    monkeypatch.setattr(dual._journal, "load_history", slow_then_real)
    first = asyncio.create_task(vm.load())
    await wait_until(lambda: len(calls) == 1, what="first read started")
    second = asyncio.create_task(vm.load())
    await asyncio.sleep(0.05)
    gate.set()
    await asyncio.wait_for(asyncio.gather(first, second), 5)
    assert vm.load_state == "ready"
    assert [record.id for record in vm.records] == [tid]
    await vm.shutdown()
    dual.dispose()


@pytest.mark.parametrize("entry_count", [1, 2])
async def test_delete_failure_message_redacts_secrets_from_the_provider(
    tmp_path, monkeypatch, entry_count
):
    """Provider text can carry a credential. The raised message must not repeat it."""
    dual, _, _, source, _ = await make_dual(tmp_path)
    names = [TRANSFER_NAME, "b.txt"][:entry_count]
    for name in names:
        (source / name).write_bytes(b"payload")
    await dual.left.refresh()
    dual.left.select_all_command.execute()

    async def delete(path, **kwargs):
        raise PermissionDeniedError("refused, password=[ab]SECRETTAIL")

    monkeypatch.setattr(dual.left.provider, "delete", delete)
    with pytest.raises(PermissionDeniedError if entry_count == 1 else ProviderError) as caught:
        await dual.delete_in_focused()

    assert "SECRETTAIL" not in str(caught.value)
    assert "password=[REDACTED]" in str(caught.value)


async def test_a_failed_write_under_cancellation_reports_the_lost_record_before_cancelling() -> (
    None
):
    """A terminal write that failed while its owner was cancelled was not reported.

    The owner was cancelled, so the failure surfaced only as the cancellation, and the notice
    that a record could not be saved never reached the user.
    """
    from aws_tui.vm.file_manager.transfer_runtime import OwnedDiskOperations

    reported: list[bool] = []
    disk = OwnedDiskOperations(on_failure=lambda: reported.append(True))
    started, release = threading.Event(), threading.Event()

    def failing_write() -> None:
        started.set()
        release.wait(5)
        raise OSError("secret disk details")

    caller = asyncio.create_task(disk.call(failing_write))
    await asyncio.to_thread(started.wait, 5)
    caller.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await caller

    assert reported == [True]


async def test_labels_of_live_transfers_survive_the_label_cap(tmp_path) -> None:
    """Eviction took the oldest remembered label, even when that transfer was still running.

    Pending transfers are registered before they run, so a live label could be the oldest and was
    dropped, and its direction lost. Only released transfers are evicted now.
    """
    from aws_tui.vm.file_manager import transfer_runtime

    dual, _, _, _, _ = await make_dual(tmp_path)
    runtime = dual.transfer_runtime
    try:
        live = await runtime.begin(
            source_uri="/live-source", destination_uri="/live-destination", bytes_total=1
        )
        for index in range(transfer_runtime._MAX_REMEMBERED_LABELS + 8):
            tid = await runtime.begin(
                source_uri=f"/source-{index}",
                destination_uri=f"/destination-{index}",
                bytes_total=1,
            )
            runtime.release(tid)

        assert live in runtime._labels
        assert runtime._labels[live] == ("/live-source", "/live-destination")
        assert len(runtime._labels) == transfer_runtime._MAX_REMEMBERED_LABELS
    finally:
        await dual.shutdown()
        dual.dispose()


async def test_a_lost_record_under_cancellation_is_reported_by_the_runtime(tmp_path) -> None:
    """The disk wrapper's feedback is wired into the runtime, so the user sees the notice.

    Removing the wiring left the wrapper test passing, because it supplied its own callback.
    """
    dual, _, _, _, _ = await make_dual(tmp_path)
    runtime = dual.transfer_runtime
    started, release = threading.Event(), threading.Event()

    def failing_write() -> None:
        started.set()
        release.wait(5)
        raise OSError("secret disk details")

    try:
        caller = asyncio.create_task(runtime.disk.call(failing_write))
        await asyncio.to_thread(started.wait, 5)
        caller.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await caller

        assert runtime.error_text == "Transfer history could not be saved."
    finally:
        release.set()
        await dual.shutdown()
        dual.dispose()


@pytest.mark.parametrize("call", ["read", "restore", "clear"])
async def test_a_failed_history_call_under_cancellation_does_not_report_a_lost_record(
    tmp_path, monkeypatch, call
) -> None:
    """A cancelled read, restore or clear that then failed set the history save warning.

    None of these calls saves a transfer record, but "Transfer history could not be saved."
    stayed until a full Clear history.
    """
    import contextlib

    from aws_tui.vm.file_manager import transfer_history_vm

    vm, dual, *_rest = await history_case(tmp_path)
    runtime = dual.transfer_runtime
    started, release = threading.Event(), threading.Event()

    def failing(*args, **kwargs):
        started.set()
        release.wait(5)
        raise OSError("secret disk details")

    if call == "read":
        monkeypatch.setattr(dual._journal, "load_history", failing)
    elif call == "restore":
        monkeypatch.setattr(transfer_history_vm, "restore_interrupted_overwrites", failing)
    else:
        monkeypatch.setattr(dual._journal, "clear_history", failing)
    operation = asyncio.create_task(vm.clear() if call == "clear" else vm.load())
    try:
        await asyncio.to_thread(started.wait, 5)
        operation.cancel()
        release.set()
        with contextlib.suppress(asyncio.CancelledError):
            await operation
        await wait_until(lambda: not runtime.disk.tasks, what="failed disk call ended")

        assert runtime.error_text is None
    finally:
        release.set()
        await vm.shutdown()
        dual.dispose()


async def test_no_live_label_is_dropped_when_every_remembered_label_is_live(tmp_path) -> None:
    """Eviction stops when no remembered label belongs to a released transfer. Past the cap, the
    labels of running transfers all stay: dropping one would lose its direction.
    """
    from aws_tui.vm.file_manager import transfer_runtime

    dual, _, _, _, _ = await make_dual(tmp_path)
    runtime = dual.transfer_runtime
    try:
        live = []
        for index in range(transfer_runtime._MAX_REMEMBERED_LABELS + 3):
            live.append(
                await runtime.begin(
                    source_uri=f"/source-{index}",
                    destination_uri=f"/destination-{index}",
                    bytes_total=1,
                )
            )

        assert all(tid in runtime._labels for tid in live)
        assert len(runtime._labels) == len(live)
    finally:
        await dual.shutdown()
        dual.dispose()


@pytest.mark.parametrize("operation", ["copy", "move"])
async def test_a_pane_overwrite_records_its_backup_before_the_original_moves(
    tmp_path, monkeypatch, operation
):
    """The pane copy and move must journal the backup, or a killed overwrite is lost again."""
    dual, _hub, journal, _source, destination = await make_dual(tmp_path)
    (destination / TRANSFER_NAME).write_bytes(b"original")
    recorded = []
    real_mark_backup = journal.mark_backup

    def mark_backup(tid, **paths):
        assert (destination / TRANSFER_NAME).read_bytes() == b"original"
        recorded.append(paths)
        real_mark_backup(tid, **paths)

    monkeypatch.setattr(journal, "mark_backup", mark_backup)
    try:
        run = dual.copy_across if operation == "copy" else dual.move_across
        await run(on_conflict=ConflictResolution.OVERWRITE)

        [paths] = recorded
        assert Path(paths["destination"]) == (destination / TRANSFER_NAME).resolve()
        assert Path(paths["backup"]).parent == destination.resolve()
        assert (destination / TRANSFER_NAME).read_bytes() == b"payload"
        assert active_journals(journal) == []
    finally:
        await dual.shutdown()
        dual.dispose()


async def test_a_history_retry_overwrite_records_its_backup(tmp_path, monkeypatch):
    vm, dual, tid, _source, destination, _providers, _resolutions = await history_case(
        tmp_path, attempted=True
    )
    journal = dual.transfer_runtime.journal
    recorded = []
    real_mark_backup = journal.mark_backup
    real_mark_attempted = journal.mark_attempted

    def mark_backup(transfer_id, **paths):
        recorded.append(paths)
        real_mark_backup(transfer_id, **paths)

    def a_file_appears_after_the_last_check(transfer_id):
        (destination / TRANSFER_NAME).write_bytes(b"appeared")
        real_mark_attempted(transfer_id)

    monkeypatch.setattr(journal, "mark_backup", mark_backup)
    try:
        inspection = await vm.recheck(tid)
        assert inspection.retry_eligible
        monkeypatch.setattr(journal, "mark_attempted", a_file_appears_after_the_last_check)

        async def overwrite(_plan):
            return ConflictResolution.OVERWRITE

        await vm.retry(tid, overwrite)

        [paths] = recorded
        assert Path(paths["destination"]) == (destination / TRANSFER_NAME).resolve()
        assert (destination / TRANSFER_NAME).read_bytes() == b"payload"
    finally:
        await vm.shutdown()
        dual.dispose()


@pytest.mark.skipif(os.name != "posix", reason="owner liveness uses POSIX signals")
async def test_loading_history_puts_back_the_original_of_a_killed_overwrite(tmp_path, caplog):
    """Startup loads history in a background worker; that pass restores the original."""
    import subprocess
    import sys

    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    backup = ".aws-tui-backup-" + "0" * 32
    vm, dual, tid, _source, destination, _providers, _resolutions = await history_case(
        tmp_path, attempted=True
    )
    (destination / backup).write_bytes(b"original")
    dual.transfer_runtime.journal._append(
        tid,
        {
            "kind": "backup",
            "destination": str(destination / TRANSFER_NAME),
            "backup": str(destination / backup),
            "stage": None,
            "pid": dead.pid,
            "ts": "2026-12-21T00:00:00+00:00",
        },
    )
    try:
        with caplog.at_level("WARNING", logger="aws_tui.vm.file_manager.transfer_history_vm"):
            await vm.load()

        assert (destination / TRANSFER_NAME).read_bytes() == b"original"
        assert not (destination / backup).exists()
        assert [record.id for record in vm.records] == [tid]
        assert any(
            "Put back" in message and TRANSFER_NAME in message for message in caplog.messages
        )
    finally:
        await vm.shutdown()
        dual.dispose()


async def test_history_publishes_each_change_on_its_own_observable_and_on_the_hub(tmp_path):
    """The transfers overlay binds to the history VM, not to the shared hub."""
    from vmx import PropertyChangedMessage

    from tests.helpers import record_hub, record_properties

    vm, dual, _tid, _, _, _, _ = await history_case(tmp_path)
    hub = vm._hub
    try:
        with record_hub(hub) as hub_seen, record_properties(vm) as local:
            await vm.load()
        hub_names = [
            m.property_name
            for m in hub_seen
            if isinstance(m, PropertyChangedMessage) and m.sender_object is vm
        ]
        assert local == ["load_state", "records", "load_state"]
        assert hub_names == local
    finally:
        await vm.shutdown()
        dual.dispose()


async def test_a_failing_overwrite_check_does_not_stop_history_from_loading(tmp_path, monkeypatch):
    from aws_tui.vm.file_manager import transfer_history_vm

    def broken(_journal):
        raise RuntimeError("fixture")

    monkeypatch.setattr(transfer_history_vm, "restore_interrupted_overwrites", broken)
    vm, dual, tid, *_rest = await history_case(tmp_path, attempted=True)
    try:
        assert [record.id for record in vm.records] == [tid]
        assert vm.load_state == "ready"
    finally:
        await vm.shutdown()
        dual.dispose()


async def test_history_shutdown_and_dispose_complete_its_observable(tmp_path):
    vm, dual, _tid, _, _, _, _ = await history_case(tmp_path)
    completed: list[bool] = []
    vm.on_property_changed.subscribe(on_completed=lambda: completed.append(True))
    await vm.shutdown()
    vm.dispose()
    dual.dispose()
    assert completed == [True]
