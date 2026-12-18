"""Tests for PaneVM."""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import AsyncIterator, Callable

import pytest
from vmx import NULL_DISPATCHER, ConstructionStatus, Message, MessageHub, PropertyChangedMessage

from aws_tui.demo.in_memory_fs import InMemoryFS
from aws_tui.domain.filesystem import (
    AuthRequiredError,
    BrowseListing,
    FileEntry,
    NotFoundError,
    PathRef,
    PermissionDeniedError,
    ProgressCallback,
    ProviderError,
    ProviderUnreachableError,
    ThrottledError,
)
from aws_tui.vm._component import IsolatedComponentVM
from aws_tui.vm.file_manager.entry_vm import EntryVM
from aws_tui.vm.file_manager.pane_vm import PaneSortField, PaneState, PaneVM
from tests.helpers import new_hub


async def _seed_fs() -> InMemoryFS:
    fs = InMemoryFS()
    await fs.mkdir(PathRef(("b",)))
    await fs.write_stream(PathRef(("a.txt",)), _astream(b"alpha"))
    await fs.write_stream(PathRef(("c.json",)), _astream(b'{"k":1}'))
    await fs.write_stream(PathRef(("b", "nested.bin")), _astream(b"bytes"))
    return fs


async def _astream(payload: bytes) -> AsyncIterator[bytes]:
    yield payload


async def _make_pane(fs: InMemoryFS, *, hub: MessageHub[Message] | None = None) -> PaneVM:
    pane = PaneVM(
        provider=fs,
        hub=hub or new_hub(),
        dispatcher=NULL_DISPATCHER,
    )
    pane.construct()
    await pane.setup()
    return pane


class _EndpointSecretFailureFS:
    async def list(self, _path: PathRef) -> list[FileEntry]:
        raise ProviderUnreachableError(
            "failed to reach https://user:pass@example.com/bucket?X-Amz-Signature=sig token=abc123"
        )

    async def stat(self, _path: PathRef) -> FileEntry:
        raise NotImplementedError

    async def mkdir(self, _path: PathRef) -> None:
        raise NotImplementedError

    async def delete(self, _path: PathRef, *, expected_etag: str | None = None) -> None:
        raise NotImplementedError

    async def delete_empty_directory(
        self, _path: PathRef, *, expected_etag: str | None = None
    ) -> None:
        raise NotImplementedError

    async def rename(self, _src: PathRef, _dst: PathRef) -> None:
        raise NotImplementedError

    async def read_stream(
        self, _path: PathRef, *, chunk_size: int = 8 * 1024 * 1024
    ) -> AsyncIterator[bytes]:
        raise NotImplementedError

    async def write_stream(
        self,
        _path: PathRef,
        _source: AsyncIterator[bytes],
        *,
        total_size: int | None = None,
        progress: ProgressCallback | None = None,
        overwrite: bool = False,
        stage_claim: Callable[[str], None] | None = None,
    ) -> None:
        raise NotImplementedError


@pytest.mark.asyncio
async def test_pane_setup_lists_root() -> None:
    fs = await _seed_fs()
    pane = await _make_pane(fs)
    names = [e.entry.name for e in pane.entries]
    # InMemoryFS sorts directories first then files alphabetically.
    assert names == ["b", "a.txt", "c.json"]
    assert pane.state == PaneState.IDLE
    pane.dispose()
    assert pane.status == ConstructionStatus.DISPOSED


@pytest.mark.asyncio
async def test_a_row_in_use_shows_it_until_its_last_operation_ends() -> None:
    """The mark was lost when another operation refreshed the listing and replaced the rows."""
    fs = await _seed_fs()
    await fs.write_stream(PathRef(("b", "a.txt")), _astream(b"same name, other directory"))
    pane = await _make_pane(fs)

    def in_use() -> list[str]:
        return [entry.name for entry in pane.entries if entry.shows_mark]

    first = [entry for entry in pane.entries if entry.name == "a.txt"]
    pane.show_operation(first, running=True)
    await pane.refresh()
    assert in_use() == ["a.txt"]
    assert pane.marked_entries == (), "a row in use is not the user's selection"

    second = [entry for entry in pane.entries if entry.name == "a.txt"]
    pane.show_operation(second, running=True)
    await pane.navigate_to(PathRef(("b",)))
    assert "a.txt" in [entry.name for entry in pane.entries]
    assert in_use() == [], "only the listing the operation started in has the row"
    pane.show_operation(first, running=False)
    assert in_use() == []

    await pane.navigate_to(PathRef(()))
    assert in_use() == ["a.txt"], "the second operation still runs"
    pane.show_operation(second, running=False)
    assert in_use() == []

    pane.show_operation([entry for entry in pane.entries if entry.name == "a.txt"], running=True)
    await pane.swap_provider(await _seed_fs())
    assert in_use() == [], "another source has the same name"
    pane.dispose()


@pytest.mark.asyncio
async def test_the_current_entry_is_the_selected_entry(monkeypatch: pytest.MonkeyPatch) -> None:
    fs = await _seed_fs()
    pane = await _make_pane(fs)
    old_list = fs.list
    started = asyncio.Event()
    release = asyncio.Event()
    destination = PathRef(("b",))

    async def gated_list(path: PathRef) -> list[FileEntry]:
        if path == destination:
            started.set()
            await release.wait()
        return await old_list(path)

    monkeypatch.setattr(fs, "list", gated_list)

    def assert_current(expected_name: str | None) -> None:
        selected = pane.selected_entry
        assert (selected.name if selected is not None else None) == expected_name
        expected = [selected] if selected is not None else []
        assert [entry for entry in pane.entries if entry.inner.is_current] == expected
        assert [entry for entry in pane.entries if entry.cursor_glyph == "▌"] == expected

    try:
        assert_current("b")
        pane.move_cursor_command.execute(1)
        assert_current("a.txt")
        pane.move_cursor_to(2)
        assert_current("c.json")

        pane.set_filter_command.execute("no matches")
        assert not pane.filtered_entries
        assert_current(None)
        pane.set_filter_command.execute(".")
        assert_current("a.txt")
        pane.set_sort(PaneSortField.NAME, descending=True)
        assert_current("a.txt")
        await pane.refresh()
        assert_current("c.json")

        pane.set_filter_command.execute("")
        pane.move_cursor_to(2)
        assert_current("a.txt")
        navigate = asyncio.create_task(pane.navigate_to(destination))
        try:
            await asyncio.wait_for(started.wait(), timeout=1)
            assert pane.state is PaneState.LOADING
            assert not navigate.done()
            assert_current("c.json")
        finally:
            release.set()
            await navigate
        assert_current("..")
    finally:
        pane.dispose()


@pytest.mark.asyncio
async def test_cursor_move_publishes_no_entry_hub_message() -> None:
    hub = new_hub()
    pane = await _make_pane(await _seed_fs(), hub=hub)
    previous, target, *_ = pane.filtered_entries
    changes: list[tuple[object, str]] = []

    def record(message: Message) -> None:
        if isinstance(message, PropertyChangedMessage):
            changes.append((message.sender_object, message.property_name))

    sub = hub.messages.subscribe(record)
    try:
        pane.move_cursor_command.execute(1)

        assert pane.selected_entry is target
        assert all(not isinstance(sender, EntryVM) for sender, _ in changes), changes
        assert all(prop != "model" for _, prop in changes), changes
        assert (previous.inner, "is_current") in changes
        assert (target.inner, "is_current") in changes
        assert (pane, "cursor_index") in changes
    finally:
        sub.dispose()
        pane.dispose()
        hub.dispose()


@pytest.mark.asyncio
async def test_activate_file_row_publishes_no_property_change() -> None:
    hub = new_hub()
    pane = await _make_pane(await _seed_fs(), hub=hub)
    path = pane.path
    names = [entry.name for entry in pane.filtered_entries]
    index = names.index("a.txt")
    pane.move_cursor_to(index)
    selected = pane.selected_entry
    hub_changes: list[str] = []
    pane_changes: list[str] = []

    def record(message: Message) -> None:
        if isinstance(message, PropertyChangedMessage):
            hub_changes.append(message.property_name)

    hub_sub = hub.messages.subscribe(record)
    pane_sub = pane.on_property_changed.subscribe(pane_changes.append)
    try:
        await pane.activate(index)

        assert pane.path == path
        assert [entry.name for entry in pane.filtered_entries] == names
        assert pane.selected_entry is selected
        assert (hub_changes, pane_changes) == ([], [])
    finally:
        pane_sub.dispose()
        hub_sub.dispose()
        pane.dispose()


@pytest.mark.asyncio
async def test_pane_dispose_clears_filtered_projection_before_entries() -> None:
    fs = await _seed_fs()
    pane = await _make_pane(fs)
    assert pane.filtered_entries

    pane.dispose()

    assert pane.entries == ()
    assert pane.filtered_entries == ()


@pytest.mark.asyncio
async def test_stale_reload_cannot_publish_after_provider_swap() -> None:
    old = InMemoryFS()
    new = InMemoryFS()
    await old.write_stream(PathRef(("old.txt",)), _astream(b"old"))
    await new.write_stream(PathRef(("new.txt",)), _astream(b"new"))
    old_list = old.list
    started = asyncio.Event()
    release = asyncio.Event()

    async def blocked_list(path: PathRef) -> list[FileEntry]:
        started.set()
        await release.wait()
        return await old_list(path)

    old.list = blocked_list  # type: ignore[method-assign]
    pane = PaneVM(provider=old, hub=new_hub(), dispatcher=NULL_DISPATCHER)
    pane.construct()
    stale = asyncio.create_task(pane.refresh())
    await asyncio.wait_for(started.wait(), timeout=1)

    await pane.swap_provider(new, identity_label="new")
    release.set()
    await stale

    assert [entry.entry.name for entry in pane.entries] == ["new.txt"]
    pane.dispose()


class _RecordingListFS(InMemoryFS):
    def __init__(self, *, failure: BaseException | None = None) -> None:
        super().__init__()
        self.failure = failure
        self.list_calls: list[PathRef] = []

    async def list(self, path: PathRef) -> list[FileEntry]:
        self.list_calls.append(path)
        if self.failure is not None:
            raise self.failure
        return await super().list(path)


def _live_pane_projection(pane: PaneVM) -> tuple[object, ...]:
    return (
        pane.provider,
        pane.path,
        pane.identity_label,
        pane.path_protocol,
        pane.current_connection_key,
        pane.entries,
        pane.state,
        pane.filter_text,
        pane.cursor_index,
        pane.marked_entries,
        pane.is_multiselect_mode,
        pane._reload_generation,
    )


@pytest.mark.asyncio
async def test_provider_recovery_stages_without_changing_live_pane() -> None:
    live = await _seed_fs()
    pane = await _make_pane(live)
    pane.set_filter_command.execute(".txt")
    pane.toggle_select_command.execute()
    before = _live_pane_projection(pane)
    recovered = _RecordingListFS()
    await recovered.write_stream(PathRef(("recovered.txt",)), _astream(b"ready"))

    staged = await pane.stage_provider_recovery(
        recovered,
        path=pane.path,
        identity_label="aws · engineering · us-east-1",
        path_protocol="s3:",
        connection_key=("aws", "engineering"),
    )

    assert recovered.list_calls == [PathRef(())]
    assert staged.used_root_fallback is False
    assert _live_pane_projection(pane) == before

    pane.commit_provider_recovery(staged)

    assert recovered.list_calls == [PathRef(())]
    assert pane.provider is recovered
    assert pane.path == PathRef(())
    assert pane.identity_label == "aws · engineering · us-east-1"
    assert pane.path_protocol == "s3:"
    assert pane.current_connection_key == ("aws", "engineering")
    assert [entry.entry.name for entry in pane.entries] == ["recovered.txt"]
    assert pane.state is PaneState.IDLE
    pane.dispose()


@pytest.mark.asyncio
async def test_provider_recovery_missing_path_stages_remote_root() -> None:
    class _MissingPathFS(_RecordingListFS):
        async def list(self, path: PathRef) -> list[FileEntry]:
            self.list_calls.append(path)
            if not path.is_root:
                raise NotFoundError(path.as_posix())
            return await InMemoryFS.list(self, path)

    live = await _seed_fs()
    pane = await _make_pane(live)
    await pane.navigate_to(PathRef(("b",)))
    recovered = _MissingPathFS()
    await recovered.write_stream(PathRef(("root.txt",)), _astream(b"root"))

    staged = await pane.stage_provider_recovery(
        recovered,
        path=pane.path,
        identity_label="aws · engineering · us-east-1",
        path_protocol="s3:",
        connection_key=("aws", "engineering"),
    )

    assert recovered.list_calls == [PathRef(("b",)), PathRef(())]
    assert staged.used_root_fallback is True
    assert pane.path == PathRef(("b",))

    pane.commit_provider_recovery(staged)

    assert pane.path == PathRef(())
    assert [entry.entry.name for entry in pane.entries] == ["root.txt"]
    pane.dispose()


@pytest.mark.asyncio
async def test_provider_recovery_missing_root_stages_empty_listing() -> None:
    recovered = _RecordingListFS(failure=NotFoundError("/"))
    pane = await _make_pane(await _seed_fs())

    staged = await pane.stage_provider_recovery(
        recovered,
        path=PathRef(()),
        identity_label="aws · engineering · us-east-1",
        path_protocol="s3:",
        connection_key=("aws", "engineering"),
    )
    pane.commit_provider_recovery(staged)

    assert recovered.list_calls == [PathRef(())]
    assert pane.entries == ()
    assert pane.state is PaneState.EMPTY
    pane.dispose()


@pytest.mark.parametrize(
    "failure",
    [
        AuthRequiredError("expired"),
        PermissionDeniedError("denied"),
        ProviderUnreachableError("offline"),
        RuntimeError("unexpected"),
        asyncio.CancelledError(),
    ],
)
@pytest.mark.asyncio
async def test_provider_recovery_failure_preserves_complete_live_projection(
    failure: BaseException,
) -> None:
    pane = await _make_pane(await _seed_fs())
    pane.set_filter_command.execute(".txt")
    pane.toggle_select_command.execute()
    before = _live_pane_projection(pane)
    recovered = _RecordingListFS(failure=failure)

    with pytest.raises(type(failure)):
        await pane.stage_provider_recovery(
            recovered,
            path=pane.path,
            identity_label="aws · engineering · us-east-1",
            path_protocol="s3:",
            connection_key=("aws", "engineering"),
        )

    assert _live_pane_projection(pane) == before
    assert recovered.list_calls == [PathRef(())]
    pane.dispose()


@pytest.mark.parametrize("stale_by", ["provider", "path", "generation"])
@pytest.mark.asyncio
async def test_provider_recovery_rejects_stale_stage(stale_by: str) -> None:
    live = await _seed_fs()
    pane = await _make_pane(live)
    recovered = _RecordingListFS()
    await recovered.write_stream(PathRef(("recovered.txt",)), _astream(b"ready"))
    staged = await pane.stage_provider_recovery(
        recovered,
        path=pane.path,
        identity_label="aws · engineering · us-east-1",
        path_protocol="s3:",
        connection_key=("aws", "engineering"),
    )

    if stale_by == "provider":
        await pane.swap_provider(await _seed_fs())
    elif stale_by == "path":
        await pane.navigate_to(PathRef(("b",)))
    else:
        await pane.refresh()
    before_commit = _live_pane_projection(pane)

    assert pane.can_commit_provider_recovery(staged) is False
    with pytest.raises(RuntimeError, match="stale provider recovery"):
        pane.commit_provider_recovery(staged)
    assert _live_pane_projection(pane) == before_commit
    pane.dispose()


@pytest.mark.asyncio
async def test_pane_placeholder_redacts_endpoint_secrets() -> None:
    pane = PaneVM(
        provider=_EndpointSecretFailureFS(),
        hub=new_hub(),
        dispatcher=NULL_DISPATCHER,
    )
    pane.construct()
    await pane.setup()

    placeholder = pane.viewmodel.placeholder_text or ""
    assert pane.state == PaneState.UNREACHABLE
    assert "user" not in placeholder
    assert "pass" not in placeholder
    assert "X-Amz-Signature" not in placeholder
    assert "sig" not in placeholder
    assert "abc123" not in placeholder
    assert "token=[REDACTED]" in placeholder
    pane.dispose()


@pytest.mark.asyncio
async def test_pane_move_cursor_clamps() -> None:
    fs = await _seed_fs()
    pane = await _make_pane(fs)
    assert pane.cursor_index == 0
    pane.move_cursor_command.execute(2)
    assert pane.cursor_index == 2
    pane.move_cursor_command.execute(10)  # clamp
    assert pane.cursor_index == 2
    pane.move_cursor_command.execute(-100)  # clamp other way
    assert pane.cursor_index == 0
    pane.dispose()


@pytest.mark.asyncio
async def test_pane_toggle_select_marks_cursor() -> None:
    fs = await _seed_fs()
    pane = await _make_pane(fs)
    assert not pane.is_multiselect_mode
    pane.toggle_select_command.execute()
    assert pane.is_multiselect_mode
    marked = pane.marked_entries
    assert len(marked) == 1
    assert marked[0].entry.name == "b"
    pane.dispose()


@pytest.mark.asyncio
async def test_pane_toggle_select_skips_parent_link() -> None:
    fs = await _seed_fs()
    pane = await _make_pane(fs)
    await pane.navigate_to(PathRef(("b",)))

    assert pane.selected_entry is not None
    assert pane.selected_entry.is_parent_link
    pane.toggle_select_command.execute()

    assert not pane.is_multiselect_mode
    assert pane.marked_entries == ()
    assert pane.viewmodel.selection_count == 0
    pane.dispose()


@pytest.mark.asyncio
async def test_pane_select_all_skips_parent_link() -> None:
    fs = await _seed_fs()
    pane = await _make_pane(fs)
    await pane.navigate_to(PathRef(("b",)))

    pane.select_all_command.execute()

    assert pane.is_multiselect_mode
    assert [entry.entry.name for entry in pane.marked_entries] == ["nested.bin"]
    assert pane.viewmodel.selection_count == 1
    assert not pane.entries[0].is_marked
    pane.dispose()


@pytest.mark.asyncio
async def test_pane_enter_exit_multiselect() -> None:
    fs = await _seed_fs()
    pane = await _make_pane(fs)
    pane.enter_multiselect_command.execute()
    assert pane.is_multiselect_mode
    pane.select_all_command.execute()
    assert len(pane.marked_entries) == len(pane.entries)
    pane.exit_multiselect_command.execute()
    assert not pane.is_multiselect_mode
    assert pane.marked_entries == ()
    pane.dispose()


@pytest.mark.asyncio
async def test_pane_delete_marked() -> None:
    fs = await _seed_fs()
    pane = await _make_pane(fs)
    pane.enter_multiselect_command.execute()
    # mark a.txt
    pane.move_cursor_command.execute(1)
    pane.toggle_select_command.execute()
    await pane.delete_marked()
    names = [e.entry.name for e in pane.entries]
    assert "a.txt" not in names
    pane.dispose()


@pytest.mark.asyncio
async def test_pane_delete_marked_ignores_manually_marked_parent_link() -> None:
    class _RecordingFS(InMemoryFS):
        def __init__(self) -> None:
            super().__init__()
            self.deleted: list[PathRef] = []

        async def delete(self, path: PathRef, *, expected_etag: str | None = None) -> None:
            self.deleted.append(path)
            await super().delete(path, expected_etag=expected_etag)

    fs = _RecordingFS()
    await fs.mkdir(PathRef(("b",)))
    await fs.write_stream(PathRef(("b", "nested.bin")), _astream(b"nested"))
    pane = await _make_pane(fs)
    await pane.navigate_to(PathRef(("b",)))
    assert pane.entries[0].is_parent_link
    pane.entries[0].set_marked(True)

    await pane.delete_marked()

    assert fs.deleted == []
    assert pane.entries[0].is_parent_link
    pane.dispose()


@pytest.mark.asyncio
async def test_pane_delete_marked_partial_failure_aggregates_and_reloads() -> None:
    """Pin the post-Pass-1 ``delete_marked`` contract: a mid-batch
    failure (one of multiple marked entries can't be deleted) must
    NOT silently abort the rest of the batch AND must still reload
    the pane so the user sees the post-delete truth. Without the
    fix, the loop bailed on the first error, the surviving deletes
    never ran, and the UI showed all M entries as still-marked even
    though the first N-1 were already gone."""

    class _FailOnAlpha(InMemoryFS):
        async def delete(self, path: PathRef, *, expected_etag: str | None = None) -> None:
            # Refuse to delete ``a.txt`` specifically; the other
            # marked entries still complete.
            if path.name == "a.txt":
                raise PermissionDeniedError("forbidden a.txt")
            await super().delete(path, expected_etag=expected_etag)

    fs = _FailOnAlpha()
    await fs.mkdir(PathRef(("b",)))
    await fs.write_stream(PathRef(("a.txt",)), _astream(b"alpha"))
    await fs.write_stream(PathRef(("c.json",)), _astream(b'{"k":1}'))
    pane = await _make_pane(fs)
    pane.enter_multiselect_command.execute()
    pane.move_cursor_command.execute(1)
    pane.toggle_select_command.execute()
    pane.move_cursor_command.execute(1)
    pane.toggle_select_command.execute()
    assert {e.entry.name for e in pane.marked_entries} == {"a.txt", "c.json"}

    with pytest.raises(PermissionDeniedError):
        await pane.delete_marked()

    # ``c.json`` succeeded; ``a.txt`` survived. The reload in
    # ``finally`` means the pane sees the post-delete truth.
    names = [e.entry.name for e in pane.entries]
    assert "c.json" not in names
    assert "a.txt" in names
    pane.dispose()


@pytest.mark.asyncio
async def test_delete_marked_cancellation_drains_final_reload() -> None:
    class _BlockingReloadFS(InMemoryFS):
        def __init__(self) -> None:
            super().__init__()
            self.list_calls = 0
            self.reload_started = asyncio.Event()
            self.release_reload = asyncio.Event()

        async def list(self, path: PathRef) -> list[FileEntry]:
            self.list_calls += 1
            if self.list_calls == 2:
                self.reload_started.set()
                await self.release_reload.wait()
            return await super().list(path)

    fs = _BlockingReloadFS()
    await fs.write_stream(PathRef(("delete-me.txt",)), _astream(b"payload"))
    pane = await _make_pane(fs)
    pane.toggle_select_command.execute()
    deletion = asyncio.create_task(pane.delete_marked())
    await asyncio.wait_for(fs.reload_started.wait(), timeout=1)

    deletion.cancel()
    fs.release_reload.set()
    with pytest.raises(asyncio.CancelledError):
        await deletion

    assert pane.state is PaneState.EMPTY
    assert pane.entries == ()
    pane.dispose()


@pytest.mark.asyncio
async def test_pane_navigate_to_changes_breadcrumb() -> None:
    fs = await _seed_fs()
    pane = await _make_pane(fs)
    await pane.navigate_to(PathRef(("b",)))
    assert pane.path == PathRef(("b",))
    assert pane.viewmodel.breadcrumb == ("b",)
    names = [e.entry.name for e in pane.entries]
    assert "nested.bin" in names
    pane.dispose()


@pytest.mark.asyncio
async def test_pane_refresh_repopulates() -> None:
    fs = await _seed_fs()
    pane = await _make_pane(fs)
    await fs.write_stream(PathRef(("d.txt",)), _astream(b"delta"))
    await pane.refresh()
    assert any(e.entry.name == "d.txt" for e in pane.entries)
    pane.dispose()


@pytest.mark.asyncio
async def test_pane_filter_restricts_cursor_navigation() -> None:
    fs = await _seed_fs()
    pane = await _make_pane(fs)
    pane.set_filter_command.execute(".txt")
    filtered = pane.filtered_entries
    assert [e.entry.name for e in filtered] == ["a.txt"]
    pane.move_cursor_command.execute(1)
    assert pane.cursor_index == 0  # only one row visible — clamps
    pane.dispose()


@pytest.mark.asyncio
async def test_pane_uses_vmx_filtered_composite() -> None:
    from vmx import FilteredCompositeVM

    fs = await _seed_fs()
    pane = await _make_pane(fs)
    try:
        assert isinstance(pane._filtered_composite, FilteredCompositeVM)
    finally:
        pane.dispose()


class _UnreachableFS:
    async def list(self, _path: PathRef) -> list[FileEntry]:
        raise ProviderUnreachableError("dns failure")

    async def stat(self, _path: PathRef) -> FileEntry:  # pragma: no cover
        raise NotFoundError("never")

    async def mkdir(self, _path: PathRef) -> None: ...
    async def delete(self, _path: PathRef, *, expected_etag: str | None = None) -> None: ...
    async def delete_empty_directory(
        self, _path: PathRef, *, expected_etag: str | None = None
    ) -> None: ...
    async def rename(self, _s: PathRef, _d: PathRef) -> None: ...

    async def read_stream(
        self, _path: PathRef, *, chunk_size: int = 8 * 1024 * 1024
    ) -> AsyncIterator[bytes]:  # pragma: no cover
        raise NotFoundError("never")

    async def write_stream(  # pragma: no cover
        self,
        _path: PathRef,
        _source: AsyncIterator[bytes],
        *,
        total_size: int | None = None,
        progress: ProgressCallback | None = None,
        overwrite: bool = False,
        stage_claim: Callable[[str], None] | None = None,
    ) -> None: ...


class _ForbiddenFS(_UnreachableFS):
    async def list(self, _path: PathRef) -> list[FileEntry]:
        raise PermissionDeniedError("403")


class _AuthRequiredFS(_UnreachableFS):
    async def list(self, _path: PathRef) -> list[FileEntry]:
        raise AuthRequiredError("login please")


class _ErrorFS(_UnreachableFS):
    async def list(self, _path: PathRef) -> list[FileEntry]:
        raise ProviderError("boom")


class _ThrottledFS(_UnreachableFS):
    async def list(self, _path: PathRef) -> list[FileEntry]:
        raise ThrottledError("slow down")


class _EmptyBucketFS(_UnreachableFS):
    async def list(self, _path: PathRef) -> list[FileEntry]:
        raise NotFoundError("bucket-empty")


@pytest.mark.asyncio
async def test_pane_unreachable_state() -> None:
    pane = PaneVM(provider=_UnreachableFS(), hub=new_hub(), dispatcher=NULL_DISPATCHER)
    pane.construct()
    await pane.setup()
    assert pane.state == PaneState.UNREACHABLE
    pane.dispose()


@pytest.mark.asyncio
async def test_pane_throttling_uses_generic_error_state() -> None:
    pane = PaneVM(provider=_ThrottledFS(), hub=new_hub(), dispatcher=NULL_DISPATCHER)
    pane.construct()
    await pane.setup()
    assert pane.state == PaneState.ERROR
    pane.dispose()


@pytest.mark.asyncio
async def test_pane_forbidden_state() -> None:
    pane = PaneVM(provider=_ForbiddenFS(), hub=new_hub(), dispatcher=NULL_DISPATCHER)
    pane.construct()
    await pane.setup()
    assert pane.state == PaneState.FORBIDDEN
    pane.dispose()


@pytest.mark.asyncio
async def test_pane_auth_required_state_from_provider() -> None:
    pane = PaneVM(provider=_AuthRequiredFS(), hub=new_hub(), dispatcher=NULL_DISPATCHER)
    pane.construct()
    await pane.setup()
    assert pane.state == PaneState.AUTH_REQUIRED
    assert pane.viewmodel.error_text == "login please"
    pane.dispose()


@pytest.mark.asyncio
async def test_pane_error_state_carries_text() -> None:
    pane = PaneVM(provider=_ErrorFS(), hub=new_hub(), dispatcher=NULL_DISPATCHER)
    pane.construct()
    await pane.setup()
    assert pane.state == PaneState.ERROR
    assert pane.viewmodel.error_text == "boom"
    pane.dispose()


@pytest.mark.asyncio
async def test_pane_root_notfound_renders_empty() -> None:
    pane = PaneVM(provider=_EmptyBucketFS(), hub=new_hub(), dispatcher=NULL_DISPATCHER)
    pane.construct()
    await pane.setup()
    assert pane.state == PaneState.EMPTY
    pane.dispose()


@pytest.mark.asyncio
async def test_pane_make_directory_then_refresh() -> None:
    fs = await _seed_fs()
    pane = await _make_pane(fs)
    await pane.make_directory("new_dir")
    assert any(e.entry.name == "new_dir" for e in pane.entries)
    pane.dispose()


@pytest.mark.asyncio
async def test_pane_rename_cursor() -> None:
    fs = await _seed_fs()
    pane = await _make_pane(fs)
    # Move cursor to a.txt (idx 1 in dir-first sort) and rename it.
    pane.move_cursor_command.execute(1)
    await pane.rename_cursor("renamed.txt")
    names = [e.entry.name for e in pane.entries]
    assert "renamed.txt" in names
    assert "a.txt" not in names
    pane.dispose()


@pytest.mark.asyncio
async def test_pane_viewmodel_summary_marks() -> None:
    fs = await _seed_fs()
    pane = await _make_pane(fs)
    pane.enter_multiselect_command.execute()
    pane.move_cursor_command.execute(1)
    pane.toggle_select_command.execute()
    vm = pane.viewmodel
    assert vm.selection_count == 1
    assert "marked" in vm.summary


@pytest.mark.asyncio
async def test_pane_emits_property_changed_on_state() -> None:
    fs = await _seed_fs()
    hub = new_hub()
    received: list[str] = []
    hub.messages.subscribe(
        on_next=lambda m: received.append(getattr(m, "property_name", "")) if m else None
    )
    pane = PaneVM(provider=fs, hub=hub, dispatcher=NULL_DISPATCHER)
    pane.construct()
    await pane.setup()
    assert "state" in received
    assert "entries" in received
    pane.dispose()


@pytest.mark.asyncio
async def test_delete_marked_stays_in_the_directory_the_marks_came_from() -> None:
    """Navigating mid-delete must not redirect the batch.

    ``delete_marked`` runs in a worker while the UI stays live. Resolving the
    pane's path per iteration let a navigation between two awaits send the
    remaining deletes into the newly-entered directory, destroying same-named
    files the user never marked — silently, with no error raised.
    """
    fs = InMemoryFS()
    await fs.mkdir(PathRef(("dirA",)))
    await fs.mkdir(PathRef(("dirB",)))
    for name in ("f1", "f2", "f3"):
        await fs.write_stream(PathRef(("dirA", name)), _astream(b"x"))
    for name in ("f2", "f3"):
        await fs.write_stream(PathRef(("dirB", name)), _astream(b"y"))

    deleted: list[str] = []
    real_delete = fs.delete
    pane = await _make_pane(fs)

    async def spy(path: PathRef, **kwargs: object) -> None:
        deleted.append(str(path))
        if len(deleted) == 1:
            await pane.navigate_to(PathRef(("dirB",)))
        await real_delete(path, **kwargs)  # type: ignore[arg-type]

    fs.delete = spy  # type: ignore[method-assign]
    await pane.navigate_to(PathRef(("dirA",)))
    for index in range(len(pane.entries)):
        pane.mark_at(index, marked=True)

    await pane.delete_marked()

    assert deleted == ["/dirA/f1", "/dirA/f2", "/dirA/f3"]
    assert [entry.name for entry in await fs.list(PathRef(("dirA",)))] == []
    # The unmarked files in the directory the pane moved to are untouched.
    assert sorted(entry.name for entry in await fs.list(PathRef(("dirB",)))) == ["f2", "f3"]


@pytest.mark.asyncio
async def test_marked_entries_are_scoped_to_the_visible_filtered_rows() -> None:
    """Destructive operations must act only on rows the pane is displaying.

    ``marked_entries`` drives copy/move/delete targets, the command predicates
    and the footer count. Deriving it from every loaded entry meant a mark on a
    row the active filter hid still participated: filter to one name, press
    delete, and files the user could not see were destroyed.
    """
    fs = await _seed_fs()
    pane = await _make_pane(fs)
    for index in range(len(pane.entries)):
        pane.mark_at(index, marked=True)
    assert len(pane.marked_entries) == len(pane.entries)

    pane.set_filter_command.execute("a.txt")
    pane.set_sort(PaneSortField.NAME, descending=True)

    assert [entry.entry.name for entry in pane.filtered_entries] == ["a.txt"]
    assert [entry.entry.name for entry in pane.marked_entries] == ["a.txt"]
    # The footer count follows the same property, so it matches the screen.
    assert pane.viewmodel.selection_count == 1

    hidden = pane.find_entries("c.json")[0]
    assert hidden.is_marked
    assert pane.select_found_entry(hidden, revision=pane.listing_revision)
    assert pane.selected_entry is hidden
    assert pane.filter_text == ""
    assert pane.viewmodel.selection_count == len(pane.entries)

    # Marks on hidden rows are retained, not discarded — they simply do not
    # participate while hidden.
    assert len(pane.marked_entries) == len(pane.entries)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["other/moved.txt", "a\\b.txt", "..", "."])
async def test_rename_rejects_names_that_would_become_paths(name: str) -> None:
    """A rename must not silently relocate the entry.

    ``PathRef.join`` splits on ``/`` by design, so ``other/moved.txt`` moved the
    file into another directory and the pane reloaded showing it as vanished.
    """
    fs = await _seed_fs()
    pane = await _make_pane(fs)
    pane.move_cursor_to(0)

    with pytest.raises(ProviderError, match="single path segment"):
        await pane.rename_cursor(name)

    with pytest.raises(ProviderError, match="single path segment"):
        await pane.make_directory(name)


@pytest.mark.asyncio
async def test_marks_are_inert_while_the_pane_is_loading() -> None:
    """No destructive operation may act on a listing being replaced.

    ``_reload`` enters ``LOADING`` without clearing ``_entries`` — every error
    branch does clear — and the view renders only the placeholder, so zero rows
    are on screen. The stale marks still drove the copy/move/delete predicates,
    the delete targets and the footer count, so on a slow listing ``d`` acted on
    an invisible selection.
    """
    fs = await _seed_fs()
    pane = await _make_pane(fs)
    for index in range(len(pane.entries)):
        pane.mark_at(index, marked=True)
    assert pane.marked_entries

    pane._set_state(PaneState.LOADING)

    assert pane.marked_entries == ()
    assert pane.viewmodel.selection_count == 0

    pane._set_state(PaneState.IDLE)

    # The marks themselves are untouched — they simply do not participate
    # while the listing is in flight.
    assert len(pane.marked_entries) == len(pane.entries)


# ── Clipboard payloads ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_the_copy_tooltip_advice_is_owned_by_the_view_model() -> None:
    """Both tooltip sentences, including the keys they name, live here.

    They used to be f-string literals inside ``EntryRow._sync_tooltip`` and
    ``Pane.on_mouse_move``, which made the widget decide what a label reads
    -- and made the two of them free to drift apart from the placeholder
    text two properties away, which has always named its keys here
    (``"press a to retry"``, ``"press r to retry"``).

    The two hints must stay distinguishable, because they describe
    different affordances: a row is not a click target (clicking one moves
    the cursor), the border is.
    """
    pane = await _make_pane(await _seed_fs())
    try:
        assert "press p" in pane.entry_tooltip_hint
        assert "cursor entry" in pane.entry_tooltip_hint
        assert "click" not in pane.entry_tooltip_hint, (
            "a row is not a copy click target, so its tooltip must not offer one"
        )

        assert "press P" in pane.path_tooltip_hint
        assert "click here" in pane.path_tooltip_hint
    finally:
        pane.dispose()


@pytest.mark.asyncio
async def test_copy_payloads_are_owned_by_the_view_model() -> None:
    """The view copies prepared values, it does not reassemble paths.

    The border label is decorated with a clipboard glyph for display and the
    border truncates it on a narrow pane, so scraping the chrome back out would
    copy something the user did not ask for.
    """
    pane = await _make_pane(await _seed_fs())
    try:
        vm = pane.viewmodel
        assert vm.copy_path == "/"
        # Cursor starts on the first entry of the listing.
        assert vm.copy_selected_path is not None
        assert vm.copy_selected_path.startswith("/")
        assert not vm.copy_selected_path.endswith("/")
        # No doubled separator at the root.
        assert "//" not in vm.copy_selected_path
    finally:
        pane.dispose()


@pytest.mark.asyncio
async def test_copy_selected_path_joins_without_doubling_the_separator() -> None:
    pane = await _make_pane(await _seed_fs())
    try:
        await pane.navigate_to(PathRef(("b",)))
        assert pane.viewmodel.copy_path == "/b"
        # A subdirectory listing opens with the cursor on the ``..`` link, so
        # step onto a real entry before asking for its path.
        entries = pane.filtered_entries
        target = next(i for i, entry in enumerate(entries) if entry.name != "..")
        pane.move_cursor_command.execute(target - pane.cursor_index)

        selected = pane.viewmodel.copy_selected_path
        assert selected is not None
        assert "//" not in selected
        assert selected.startswith("/b/")
    finally:
        pane.dispose()


@pytest.mark.asyncio
async def test_copy_selected_path_is_none_on_the_parent_link() -> None:
    """``..`` is a navigation affordance, not a file the user could mean."""
    pane = await _make_pane(await _seed_fs())
    try:
        await pane.navigate_to(PathRef(("b",)))
        entries = pane.filtered_entries
        parent_index = next((i for i, entry in enumerate(entries) if entry.name == ".."), None)
        # Asserted, not skipped. The presence of ``..`` is the precondition this
        # test exists to exercise, so a PaneVM that stopped emitting the parent
        # link -- a real navigation regression -- would have turned this test
        # green by skipping instead of failing.
        assert parent_index is not None, "a subdirectory listing must expose a '..' parent link"
        pane.move_cursor_command.execute(parent_index - pane.cursor_index)
        assert pane.filtered_entries[pane.cursor_index].name == ".."

        assert pane.viewmodel.copy_selected_path is None
    finally:
        pane.dispose()


@pytest.mark.asyncio
async def test_copy_selected_path_is_none_when_the_listing_is_empty() -> None:
    pane = await _make_pane(InMemoryFS())
    try:
        assert pane.viewmodel.copy_selected_path is None
        # The location itself is still copyable.
        assert pane.viewmodel.copy_path == "/"
    finally:
        pane.dispose()


@pytest.mark.asyncio
async def test_summary_count_excludes_the_synthetic_parent_link() -> None:
    """``..`` is navigation chrome, not an object in the listing.

    ``_marked_entries`` already filters ``is_parent_link``, so counting it in
    the object total made the two halves of the same summary line disagree: a
    three-file subdirectory rendered "4 obj", and an empty subdirectory
    rendered "1 obj" rather than "empty".
    """
    pane = await _make_pane(await _seed_fs())
    try:
        await pane.navigate_to(PathRef(("b",)))
        entries = pane.filtered_entries
        real = [entry for entry in entries if entry.name != ".."]
        assert len(entries) == len(real) + 1, "expected a parent link in this listing"

        summary = pane.viewmodel.summary
        assert summary.startswith(f"{len(real)} obj"), summary
    finally:
        pane.dispose()


@pytest.mark.asyncio
async def test_set_marked_entries_marks_notifies_once_and_skips_the_parent_link() -> None:
    """``set_marked_entries`` is the only supported way to mark from outside.

    ``app.py``'s copy/delete workers flash the cursor-fallback target as
    marked for the duration of a transfer. They used to call
    ``EntryVM.set_marked`` directly. The rows would survive that — each one
    binds to its own ``EntryVM.on_property_changed`` and repaints itself —
    but the footer summary's marked count is derived at the pane level and
    is recomputed by nothing except this batch API's single ``"viewmodel"``
    notify, so the bypass left the count stating the pre-transfer listing
    while the row lit up. This pins the three properties the pane depends
    on: the synthetic ``..`` row stays unmarkable, a batch costs exactly one
    notify, and a no-op batch costs none (so the ``finally`` clear on a
    transfer that never marked anything cannot start a repaint).
    """
    fs = await _seed_fs()
    hub = new_hub()
    notified: list[str] = []
    hub.messages.subscribe(
        on_next=lambda m: notified.append(getattr(m, "property_name", "")) if m else None
    )
    pane = await _make_pane(fs, hub=hub)
    try:
        await pane.navigate_to(PathRef(("b",)))
        entries = pane.filtered_entries
        parent = entries[0]
        assert parent.is_parent_link, "expected a parent link first in this listing"
        targets = [entry for entry in entries if not entry.is_parent_link]
        assert targets, "expected at least one real entry to mark"

        notified.clear()
        pane.set_marked_entries(entries, marked=True)

        assert parent.is_marked is False, "the .. row must stay unmarkable"
        assert all(entry.is_marked for entry in targets)
        assert notified.count("viewmodel") == 1, notified

        notified.clear()
        pane.set_marked_entries(entries, marked=True)
        assert notified.count("viewmodel") == 0, "re-marking must be a silent no-op"

        notified.clear()
        pane.set_marked_entries(entries, marked=False)
        assert all(not entry.is_marked for entry in targets)
        assert notified.count("viewmodel") == 1, notified
    finally:
        pane.dispose()


@pytest.mark.asyncio
async def test_replace_entries_publishes_one_collection_event_per_listing() -> None:
    """A listing rebuild must cost ONE collection event, not 2N.

    ``_replace_entries`` removes every old child and appends every new one.
    Unbatched that is ``2N`` ``CollectionChangedEvent``s, and the
    ``FilteredCompositeVM`` fed by this composite subscribes with
    ``lambda _: self._recompute()`` — so every one of them re-derived the
    whole visible list, making a plain directory listing quadratic in the row
    count. ``CompositeVM.batch_update()`` coalesces the burst into a single
    ``action="reset"``, which costs exactly one recompute.

    The count must be invariant in the number of entries; that invariance,
    not the absolute number, is what proves the batch is open across both
    loops rather than around one of them.
    """

    async def _events_for(count: int) -> tuple[int, str | None, int]:
        fs = InMemoryFS()
        for index in range(count):
            await fs.write_stream(PathRef((f"f{index:03d}.txt",)), _astream(b"x"))
        pane = await _make_pane(fs)
        try:
            events: list[object] = []
            sub = pane._inner.on_collection_changed.subscribe(on_next=events.append)
            try:
                await pane.refresh()
            finally:
                sub.dispose()
            first_action = getattr(events[0], "action", None) if events else None
            return len(events), first_action, len(pane.filtered_entries)
        finally:
            pane.dispose()

    small = await _events_for(4)
    large = await _events_for(40)

    # Named preconditions: the listings really did differ in size, so the
    # equal event counts below are not two empty rebuilds agreeing.
    assert small[2] == 4
    assert large[2] == 40

    assert small[0] == 1, f"expected one coalesced event, got {small[0]}"
    assert small[0] == large[0], f"event count scaled with row count: {small[0]} vs {large[0]}"
    assert small[1] == "reset"
    assert large[1] == "reset"


def test_replace_entries_writes_the_cursor_only_after_a_filter_recompute() -> None:
    """Structural guard for Constraint 20: the ordering in ``_replace_entries``.

    This one is deliberately a source-shape assertion, in the spirit of
    ``tests/docs/test_snapshot_harness.py``. The invariant cannot be pinned
    by behaviour through the public surface: leaving the batch already emits
    one coalesced ``CollectionChangedEvent(action="reset")``, which runs
    ``FilteredCompositeVM._recompute()`` → ``_sync_filtered_from_composite()``
    and re-derives ``_filtered`` from the NEW ``_entries``; and
    ``set_predicate`` calls ``_recompute()`` directly rather than through
    ``on_collection_changed``, so even a ``_recompute_filtered()`` moved
    inside the batch would still refresh it. Both regressions therefore run
    green end-to-end (verified by mutation), while still destroying the
    margin that keeps the cursor write off a stale ``_filtered`` — the
    failure mode pinned by
    ``test_a_stale_filtered_list_makes_the_cursor_write_raise``.
    """
    lines = inspect.getsource(PaneVM._replace_entries).splitlines()

    def _sole_index(statement: str) -> int:
        matches = [i for i, line in enumerate(lines) if line.strip() == statement]
        assert len(matches) == 1, f"expected exactly one {statement!r}, found {len(matches)}"
        return matches[0]

    def _indent(index: int) -> int:
        return len(lines[index]) - len(lines[index].lstrip())

    batch_at = _sole_index("with self._inner.batch_update():")
    recompute_at = _sole_index("self._recompute_filtered()")
    cursor_at = _sole_index("self._cursor_index = 0")

    for label, index in (("_recompute_filtered()", recompute_at), ("_cursor_index = 0", cursor_at)):
        assert index > batch_at, f"{label} must follow the batch block, not precede it"
        assert _indent(index) == _indent(batch_at), (
            f"{label} is nested inside `with self._inner.batch_update():` — "
            "Constraint 20 keeps that sequence outside the batch"
        )
    assert recompute_at < cursor_at, (
        "_recompute_filtered() must run BEFORE the cursor write; the setter "
        "dereferences self._entries[self._filtered[...]]"
    )


@pytest.mark.asyncio
async def test_a_stale_filtered_list_makes_the_cursor_write_raise() -> None:
    """Pin the mechanism the ordering above defends against.

    The cursor setter maps a filtered position to an entry inner through
    ``self._filtered``, which holds indices into ``self._entries``. Drive the
    exact window a cursor write inside the batch would sit in — ``_entries``
    already swapped for a shorter listing, ``_filtered`` not yet re-derived —
    and the setter indexes past the end. This is what makes the ordering
    load-bearing rather than decorative.
    """
    fs = InMemoryFS()
    for index in range(10):
        await fs.write_stream(PathRef((f"row{index}.txt",)), _astream(b"x"))
    pane = await _make_pane(fs)
    original = pane._entries
    try:
        pane.set_filter_command.execute("row7")
        assert pane._filtered == (7,), "precondition: the filter narrowed to the 8th entry"

        pane._entries = original[:2]
        with pytest.raises(IndexError):
            pane._cursor_index = 0
    finally:
        pane._entries = original
        pane.dispose()


@pytest.mark.asyncio
async def test_a_filtered_listing_survives_a_shrinking_refresh() -> None:
    """A filter that outlives its listing: refresh must not raise, and must
    re-derive the filtered view from the NEW entries.

    The filter narrows a 10-entry listing to one row, then the re-list
    returns 2 rows that the filter no longer matches. The filtered view must
    come back empty rather than still pointing at a row index that no longer
    exists. (The ordering inside ``_replace_entries`` is pinned structurally
    by ``test_replace_entries_writes_the_cursor_only_after_a_filter_recompute``;
    this test covers the end-to-end outcome, not the statement order.)
    """
    fs = InMemoryFS()
    for index in range(10):
        await fs.write_stream(PathRef((f"row{index}.txt",)), _astream(b"x"))
    pane = await _make_pane(fs)
    try:
        pane.set_filter_command.execute("row7")
        assert [entry.name for entry in pane.filtered_entries] == ["row7.txt"]
        assert pane.cursor_index == 0

        # Shrink the backing store under the pane, then re-list.
        for index in range(10):
            if index not in (0, 1):
                await fs.delete(PathRef((f"row{index}.txt",)))
        await pane.refresh()

        # No IndexError, and the filtered view is re-derived from the NEW
        # list: "row7" matches nothing in it, so it is empty rather than
        # stale.
        assert [entry.name for entry in pane.entries] == ["row0.txt", "row1.txt"]
        assert pane.filtered_entries == ()
        assert pane._filtered == ()
        assert pane.selected_entry is None
    finally:
        pane.dispose()


@pytest.mark.asyncio
async def test_a_shrinking_refresh_rederives_the_filter_from_the_new_listing() -> None:
    """The companion case where the filter still matches after the shrink.

    Here the cursor write really does dereference ``_entries`` (the previous
    test's filter matches nothing, so the setter takes its ``if not
    self._filtered`` early return). The surviving row sits at index 8 of the
    old listing and index 2 of the new one, so a filtered list carried over
    from before the refresh would either raise or select the wrong row.
    """
    fs = InMemoryFS()
    for index in range(10):
        await fs.write_stream(PathRef((f"row{index}.txt",)), _astream(b"x"))
    pane = await _make_pane(fs)
    try:
        pane.set_filter_command.execute("row8")
        assert pane._filtered == (8,)

        for index in range(10):
            if index not in (0, 1, 8):
                await fs.delete(PathRef((f"row{index}.txt",)))
        await pane.refresh()

        assert [entry.name for entry in pane.entries] == ["row0.txt", "row1.txt", "row8.txt"]
        assert pane._filtered == (2,), "the filtered index was re-derived against the new listing"
        assert [entry.name for entry in pane.filtered_entries] == ["row8.txt"]
        assert pane.cursor_index == 0
        selected = pane.selected_entry
        assert selected is not None
        assert selected.name == "row8.txt"
    finally:
        pane.dispose()


@pytest.mark.asyncio
async def test_listed_rows_are_constructed_by_the_constructed_pane() -> None:
    pane = await _make_pane(await _seed_fs())
    try:
        rows = list(pane._inner)
        assert rows
        assert all(row.is_constructed for row in rows)
    finally:
        pane.dispose()


def _status_of(vm: IsolatedComponentVM) -> ConstructionStatus:
    # A call result is not narrowed by an earlier ``is`` assertion.
    return vm.status


@pytest.mark.asyncio
async def test_pane_vm_isolated_component_lifecycle() -> None:
    pane = await _make_pane(await _seed_fs())
    assert isinstance(pane, IsolatedComponentVM)
    assert pane.status is ConstructionStatus.CONSTRUCTED
    rows = list(pane._inner)
    assert rows
    assert all(row.is_constructed for row in rows)
    completed: list[bool] = []
    pane.on_property_changed.subscribe(on_completed=lambda: completed.append(True))
    pane.dispose()
    assert _status_of(pane) is ConstructionStatus.DISPOSED
    assert all(row.status is ConstructionStatus.DISPOSED for row in rows)
    assert not pane.set_filter_command.can_execute("x")
    assert completed == [True]


@pytest.mark.asyncio
async def test_pane_vm_isolated_component_raising_subscriber_stops_nothing() -> None:
    pane = await _make_pane(await _seed_fs())
    seen: list[str] = []

    def boom(_name: str) -> None:
        raise RuntimeError("subscriber failed")

    pane.on_property_changed.subscribe(boom)
    pane.on_property_changed.subscribe(seen.append)
    pane.set_filter_command.execute("a")
    assert "filter_text" in seen
    pane.dispose()


class _BrowseFS(InMemoryFS):
    """A folder listing that omits empty-component prefixes, as S3 does for odd keys."""

    def __init__(self, omitted: dict[tuple[str, ...], tuple[str, ...]]) -> None:
        super().__init__()
        self.omitted = omitted

    async def list_for_browse(self, path: PathRef) -> BrowseListing:
        entries = await self.list(path)
        hidden = self.omitted.get(path.segments, ())
        return BrowseListing(
            entries=tuple(entries),
            omitted_prefixes=hidden[:10],
            omitted_count=len(hidden),
        )


async def test_listing_notice_names_the_omitted_prefix_and_keeps_the_other_rows() -> None:
    fs = _BrowseFS({(): ("/",)})
    await fs.mkdir(PathRef(("beta",)))
    pane = await _make_pane(fs)

    view = pane.viewmodel
    assert view.state is PaneState.IDLE
    assert [entry.entry.name for entry in pane.entries if not entry.is_parent_link] == ["beta"]
    assert view.listing_notice == (
        "Hidden: 1 prefix with an empty path component: '/'. Inspect it with the AWS CLI."
    )
    pane.dispose()


async def test_listing_notice_clears_on_a_listing_that_omits_nothing_and_on_navigation() -> None:
    fs = _BrowseFS({(): ("/",), ("beta",): ("beta//",)})
    await fs.mkdir(PathRef(("beta",)))
    pane = await _make_pane(fs)
    assert pane.viewmodel.listing_notice is not None

    fs.omitted.pop(())
    await pane.refresh()
    assert pane.viewmodel.listing_notice is None

    fs.omitted[()] = ("/",)
    await pane.refresh()
    assert pane.viewmodel.listing_notice is not None
    await pane.navigate_to(PathRef(("beta",)))
    assert pane.viewmodel.listing_notice is not None  # beta's own notice, not the root's
    assert "beta//" in pane.viewmodel.listing_notice
    await pane.navigate_to(PathRef(()))
    assert "'/'" in (pane.viewmodel.listing_notice or "")
    pane.dispose()


async def test_listing_notice_with_empty_folder_keeps_the_placeholder() -> None:
    """A bucket root whose only child is an omitted prefix is empty, and says why."""
    fs = _BrowseFS({(): ("/",)})
    pane = await _make_pane(fs)

    view = pane.viewmodel
    assert view.state is PaneState.EMPTY
    assert view.placeholder_text is not None
    assert view.listing_notice == (
        "Hidden: 1 prefix with an empty path component: '/'. Inspect it with the AWS CLI."
    )
    pane.dispose()


@pytest.mark.asyncio
async def test_pane_delete_failure_message_redacts_provider_text() -> None:
    """The single-pane multi-entry delete message carried the raw provider text.

    A provider error can carry a credential. The message now redacts it, as the dual-pane path does.
    """

    class _RefusingFS(InMemoryFS):
        async def delete(self, path: PathRef, *, expected_etag: str | None = None) -> None:
            raise PermissionDeniedError("refused, password=[ab]SECRETTAIL")

    fs = _RefusingFS()
    await fs.write_stream(PathRef(("a.txt",)), _astream(b"a"))
    await fs.write_stream(PathRef(("b.txt",)), _astream(b"b"))
    pane = await _make_pane(fs)
    for entry in pane.entries:
        entry.set_marked(True)

    with pytest.raises(ProviderError, match="failed to delete") as caught:
        await pane.delete_marked()

    assert "SECRETTAIL" not in str(caught.value)
    pane.dispose()


@pytest.mark.asyncio
async def test_superseded_reload_cancels_the_earlier_listing_call() -> None:
    fs = await _seed_fs()
    pane = await _make_pane(fs)
    real_list = fs.list
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def slow_list(path: PathRef) -> list[FileEntry]:
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return await real_list(path)

    fs.list = slow_list  # type: ignore[method-assign]
    first = asyncio.create_task(pane.refresh())
    await asyncio.wait_for(started.wait(), timeout=1)
    fs.list = real_list  # type: ignore[method-assign]
    await pane.refresh()
    await asyncio.wait_for(cancelled.wait(), timeout=1)
    await first
    assert pane.state is PaneState.IDLE
    assert pane.entries
    pane.dispose()


@pytest.mark.asyncio
async def test_listing_failure_maps_to_pane_state_and_clears_rows() -> None:
    fs = await _seed_fs()
    pane = await _make_pane(fs)
    assert pane.entries

    async def denied(path: PathRef) -> list[FileEntry]:
        raise PermissionDeniedError("denied")

    fs.list = denied  # type: ignore[method-assign]
    await pane.refresh()
    assert pane.state is PaneState.FORBIDDEN
    assert pane.entries == ()
    pane.dispose()


@pytest.mark.asyncio
async def test_provider_cancellation_settles_the_pane_out_of_loading() -> None:
    fs = await _seed_fs()
    pane = await _make_pane(fs)
    real_list = fs.list

    async def cancelled(path: PathRef) -> list[FileEntry]:
        raise asyncio.CancelledError

    fs.list = cancelled  # type: ignore[method-assign]
    with pytest.raises(asyncio.CancelledError):
        await pane.refresh()
    assert pane.state is PaneState.IDLE
    assert pane.entries

    fs.list = real_list  # type: ignore[method-assign]
    await pane.refresh()
    assert pane.state is PaneState.IDLE
    assert pane.entries
    pane.dispose()


@pytest.mark.asyncio
async def test_cancelled_reload_waits_for_a_provider_that_ignores_cancellation() -> None:
    fs = await _seed_fs()
    pane = await _make_pane(fs)
    real_list = fs.list
    started = asyncio.Event()
    cancelled = asyncio.Event()
    release = asyncio.Event()

    async def stubborn_list(path: PathRef) -> list[FileEntry]:
        started.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            cancelled.set()
            await release.wait()
        return await real_list(path)

    fs.list = stubborn_list  # type: ignore[method-assign]
    task = asyncio.create_task(pane.refresh())
    await asyncio.wait_for(started.wait(), timeout=1)
    task.cancel()
    await asyncio.wait_for(cancelled.wait(), timeout=1)
    for _ in range(5):
        await asyncio.sleep(0)
    assert not task.done()

    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert pane.state is not PaneState.LOADING
    pane.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("unwind_steps", [0, 1, 3])
async def test_superseded_reload_ends_normally_however_the_provider_unwinds(
    unwind_steps: int,
) -> None:
    """Only a cancellation of the reload's own task may make it raise.

    The resource cancels the listing call of a superseded reload. A provider
    that awaits while it unwinds, as an SDK client does when it closes, made
    that end look like a cancellation of the reload itself, so a finished
    copy, move or delete reported "cancelled" and lost its real error.
    """
    fs = await _seed_fs()
    pane = await _make_pane(fs)
    real_list = fs.list
    started = asyncio.Event()

    async def slow_list(path: PathRef) -> list[FileEntry]:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            for _ in range(unwind_steps):
                await asyncio.sleep(0)
        return await real_list(path)

    fs.list = slow_list  # type: ignore[method-assign]
    first = asyncio.create_task(pane.refresh())
    await asyncio.wait_for(started.wait(), timeout=1)
    fs.list = real_list  # type: ignore[method-assign]
    await pane.refresh()
    await first
    assert first.cancelling() == 0
    assert pane.state is PaneState.IDLE
    assert pane.entries
    pane.dispose()
