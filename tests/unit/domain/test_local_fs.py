"""Unit tests for LocalFS provider."""

from __future__ import annotations

import ctypes
import errno
import os
import stat
import sys
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import contextmanager, suppress
from pathlib import Path, PureWindowsPath
from types import SimpleNamespace
from typing import Any

import pytest

from aws_tui.domain.cross_fs import CrossFsCopy, CrossFsMove
from aws_tui.domain.filesystem import (
    ConflictError,
    EntryKind,
    FileEntry,
    NotFoundError,
    PathRef,
    PermissionDeniedError,
    ProviderError,
    StageManifestEntry,
    TransferProgress,
)
from aws_tui.domain.local_fs import (
    LocalFS,
    _validate_windows_relative,
    _windows_drive_entries,
    _windows_path_is_contained,
    _windows_path_ref,
)
from tests.helpers import EVENT_TIMEOUT_SECONDS

pytestmark = pytest.mark.unit


async def _drain(it: AsyncIterator[bytes]) -> bytes:
    out = bytearray()
    async for chunk in it:
        out.extend(chunk)
    return bytes(out)


async def _agen(blobs: list[bytes]) -> AsyncIterator[bytes]:
    for b in blobs:
        yield b


def _make_fs(tmp_path: Path) -> LocalFS:
    return LocalFS(root=tmp_path)


def _host_path_ref(path: Path) -> PathRef:
    windows_path = PureWindowsPath(path)
    return PathRef((windows_path.drive, *windows_path.relative_to(windows_path.anchor).parts))


def _symlink_or_skip(link: Path, target: Path, *, target_is_directory: bool = False) -> None:
    try:
        link.symlink_to(target, target_is_directory=target_is_directory)
    except OSError as exc:
        if sys.platform == "win32" and exc.winerror == 1314:
            pytest.skip("Windows symlink creation privilege is unavailable")
        raise


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        (PathRef(("C:",)), PureWindowsPath("C:/")),
        (PathRef(("D:", "data", "file.txt")), PureWindowsPath("D:/data/file.txt")),
    ],
)
def test_windows_drive_paths_map_to_native_absolute_paths(
    path: PathRef,
    expected: PureWindowsPath,
) -> None:
    assert _windows_path_ref(path) == expected


def test_windows_unrooted_path_requires_drive_segment() -> None:
    with pytest.raises(ProviderError, match="must start with a drive"):
        _windows_path_ref(PathRef(("Users", "me")))


@pytest.mark.parametrize(
    "segment",
    [
        "..",
        "file:stream",
        "CON.txt",
        "COM¹.txt",
        "com².log",
        "Com³.tar.gz",
        "LPT¹.txt",
        "lpt².log",
        "Lpt³.tar.gz",
        "trailing.",
    ],
)
def test_windows_relative_paths_reject_aliasing_segments(segment: str) -> None:
    with pytest.raises(ProviderError, match="unsafe Windows segment"):
        _validate_windows_relative(PathRef((segment,)))


def test_windows_handle_paths_must_stay_on_component_boundary() -> None:
    assert _windows_path_is_contained(r"\\?\C:\root\child", r"\\?\C:\root")
    assert not _windows_path_is_contained(r"\\?\C:\rooted", r"\\?\C:\root")
    assert not _windows_path_is_contained(r"\\?\D:\root\child", r"\\?\C:\root")


def test_windows_extended_drive_path_normalization_removes_namespace_prefix() -> None:
    from aws_tui.domain import local_fs

    assert local_fs._normalize_windows_final_path(r"\\?\C:\root\file.txt") == (r"c:\root\file.txt")


def test_windows_final_path_falls_back_to_opened_name_on_access_denied() -> None:
    from aws_tui.domain import local_fs

    calls: list[int] = []

    def query(flags: int) -> str:
        calls.append(flags)
        if flags == 0:
            raise PermissionError(errno.EACCES, "SMB normalized-name query denied")
        return r"\\server\share\root\file.txt"

    result = local_fs._windows_final_path_with_fallback(query)

    assert result == r"\\server\share\root\file.txt"
    assert calls == [0, local_fs._WINDOWS_FILE_NAME_OPENED]


def test_windows_final_path_does_not_fallback_for_other_errors() -> None:
    from aws_tui.domain import local_fs

    calls: list[int] = []

    def query(flags: int) -> str:
        calls.append(flags)
        raise FileNotFoundError(errno.ENOENT, "gone")

    with pytest.raises(FileNotFoundError):
        local_fs._windows_final_path_with_fallback(query)

    assert calls == [0]


def test_windows_revision_uses_change_time_not_creation_time() -> None:
    from aws_tui.domain import local_fs

    file_information = SimpleNamespace(
        dwVolumeSerialNumber=7,
        nFileIndexHigh=0,
        nFileIndexLow=9,
        nFileSizeHigh=0,
        nFileSizeLow=11,
    )
    basic_information = SimpleNamespace(
        CreationTime=999,
        LastWriteTime=13,
        ChangeTime=17,
    )

    revision = local_fs._windows_revision(file_information, basic_information)

    assert revision == "windows:7:9:11:13:17"
    assert "999" not in revision


def test_windows_rename_handle_uses_complete_relative_buffer() -> None:
    from aws_tui.domain import local_fs

    captured: dict[str, object] = {}

    def set_file_information(
        handle: int,
        _io_status: object,
        buffer: object,
        buffer_size: int,
        information_class: int,
    ) -> int:
        raw = ctypes.string_at(buffer, buffer_size)
        information = ctypes.cast(
            buffer,
            ctypes.POINTER(local_fs._WindowsRenameInformation),
        ).contents
        name_offset = local_fs._WindowsRenameInformation.FileName.offset
        captured.update(
            handle=handle,
            information_class=information_class,
            buffer_size=buffer_size,
            root=information.RootDirectory,
            name=raw[name_offset : name_offset + information.FileNameLength].decode("utf-16-le"),
        )
        return 1

    api = object.__new__(local_fs._WindowsAPI)
    api._ntdll = SimpleNamespace(
        NtSetInformationFile=set_file_information,
        RtlNtStatusToDosError=lambda status: status,
    )
    api.rename_handle(22, 11, "published.txt", r"C:\source\stage.txt")

    assert captured == {
        "handle": 22,
        "information_class": local_fs._WINDOWS_FILE_RENAME_INFORMATION,
        "buffer_size": ctypes.sizeof(local_fs._WindowsRenameInformation)
        + len("published.txt".encode("utf-16-le")),
        "root": 11,
        "name": "published.txt",
    }


def test_windows_directory_handles_share_write_but_not_delete() -> None:
    from aws_tui.domain import local_fs

    shares: list[int] = []

    def create_file(
        _path: str,
        _access: int,
        share_mode: int,
        *_args: object,
    ) -> int:
        shares.append(share_mode)
        return 22

    api = object.__new__(local_fs._WindowsAPI)
    api._dll = SimpleNamespace(CreateFileW=create_file)

    api.open(
        r"C:\locked",
        access=(local_fs._WINDOWS_FILE_LIST_DIRECTORY | local_fs._WINDOWS_FILE_READ_ATTRIBUTES),
        disposition=local_fs._WINDOWS_OPEN_EXISTING,
    )
    api.open(
        r"C:\locked\file.txt",
        access=local_fs._WINDOWS_FILE_READ_ATTRIBUTES,
        disposition=local_fs._WINDOWS_OPEN_EXISTING,
    )

    assert shares == [
        local_fs._WINDOWS_FILE_SHARE_READ | local_fs._WINDOWS_FILE_SHARE_WRITE,
        local_fs._WINDOWS_FILE_SHARE_READ,
    ]


def test_windows_stage_writer_can_query_its_original_handle_revision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from aws_tui.domain import local_fs

    access_requests: list[int] = []
    queried_handles: list[int] = []

    class FakeAPI:
        def open(self, _path: str, *, access: int, disposition: int) -> int:
            assert disposition == local_fs._WINDOWS_CREATE_NEW
            access_requests.append(access)
            return 22

        def attributes(self, _handle: int, _path: str) -> int:
            return 0

        def final_path(self, _handle: int, path: str) -> str:
            return path

        def revision(self, handle: int, _path: str) -> str:
            queried_handles.append(handle)
            return "written-handle-revision"

    @contextmanager
    def locked_parent(_root: Path | None, _path: PathRef) -> Iterator[tuple[str, int, str, str]]:
        yield r"C:\root", 11, "stage.txt", r"c:\root"

    def to_fd(handle: int, flags: int) -> int:
        assert handle == 22
        assert flags & os.O_WRONLY
        return 77

    def to_handle(fd: int) -> int:
        assert fd == 77
        return 22

    monkeypatch.setattr(local_fs, "_windows_api", FakeAPI)
    monkeypatch.setattr(local_fs, "_windows_locked_parent", locked_parent)
    monkeypatch.setitem(
        sys.modules, "msvcrt", SimpleNamespace(open_osfhandle=to_fd, get_osfhandle=to_handle)
    )
    monkeypatch.setattr(local_fs, "_WINDOWS", True)

    fd = local_fs._windows_open(None, PathRef(("C:", "stage.txt")), os.O_WRONLY | os.O_EXCL)
    assert local_fs._open_file_revision(fd, r"C:\root\stage.txt") == "written-handle-revision"
    assert queried_handles == [22]
    assert access_requests[0] & local_fs._WINDOWS_GENERIC_WRITE
    assert access_requests[0] & local_fs._WINDOWS_FILE_READ_ATTRIBUTES
    assert not access_requests[0] & local_fs._WINDOWS_GENERIC_READ


@pytest.mark.parametrize("name", ["file.txt", "n" * 255, "é" * 255])
def test_windows_delete_claims_and_removes_the_same_open_handle(
    monkeypatch: pytest.MonkeyPatch,
    name: str,
) -> None:
    from aws_tui.domain import local_fs

    events: list[tuple[object, ...]] = []

    class FakeAPI:
        def open(self, path: str, *, access: int, disposition: int) -> int:
            events.append(("open", path, access, disposition))
            return 22

        def revision(self, handle: int, path: str) -> str:
            events.append(("revision", handle, path))
            return "change-time-revision"

        def attributes(self, _handle: int, _path: str) -> int:
            return 0

        def final_path(self, _handle: int, path: str) -> str:
            return path

        def rename_handle(self, handle: int, parent_handle: int, name: str, path: str) -> None:
            events.append(("rename", handle, parent_handle, name, path))

        def close(self, handle: int) -> None:
            events.append(("close", handle))

    @contextmanager
    def locked_parent(_root: Path | None, _path: PathRef) -> Iterator[tuple[str, int, str, str]]:
        yield r"C:\root", 11, name, r"c:\root"

    def remove_tree(handle: int, path: str, anchor: str) -> None:
        events.append(("remove", handle, path, anchor))

    monkeypatch.setattr(local_fs, "_windows_api", lambda: FakeAPI())
    monkeypatch.setattr(local_fs, "_windows_locked_parent", locked_parent)
    monkeypatch.setattr(local_fs, "_windows_remove_tree_handle", remove_tree, raising=False)

    local_fs._windows_delete(
        None,
        PathRef(("C:", name)),
        "change-time-revision",
    )

    open_event = events[0]
    assert open_event[0] == "open"
    access = open_event[2]
    assert isinstance(access, int)
    assert access & local_fs._WINDOWS_DELETE_ACCESS
    assert not access & local_fs._WINDOWS_GENERIC_WRITE
    assert events[1] == ("revision", 22, rf"C:\root\{name}")
    assert events[2][0:3] == ("rename", 22, 11)
    assert str(events[2][3]).startswith(".aws-tui-delete-")
    assert len(str(events[2][3]).encode("utf-16-le")) // 2 <= 48
    assert str(events[2][3]).isascii()
    assert events[3][0] == "remove"
    assert events[3][1] == 22
    assert events[-1] == ("close", 22)


def test_windows_publish_validates_and_renames_the_same_open_handle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from aws_tui.domain import local_fs

    events: list[tuple[object, ...]] = []
    revisions = iter(("expected-revision", "published-revision"))

    class FakeAPI:
        def open(self, path: str, *, access: int, disposition: int) -> int:
            events.append(("open", path, access, disposition))
            return 22

        def revision(self, handle: int, path: str) -> str:
            events.append(("revision", handle, path))
            return next(revisions)

        def attributes(self, _handle: int, _path: str) -> int:
            return 0

        def final_path(self, _handle: int, path: str) -> str:
            return path

        def rename_handle(self, handle: int, parent_handle: int, name: str, path: str) -> None:
            events.append(("rename", handle, parent_handle, name, path))

        def close(self, handle: int) -> None:
            events.append(("close", handle))

    @contextmanager
    def locked_parent(_root: Path | None, path: PathRef) -> Iterator[tuple[str, int, str, str]]:
        if path.name == "stage.txt":
            yield r"C:\source", 11, path.name, r"c:\source"
        else:
            yield r"C:\destination", 12, path.name, r"c:\destination"

    monkeypatch.setattr(local_fs, "_windows_api", lambda: FakeAPI())
    monkeypatch.setattr(local_fs, "_windows_locked_parent", locked_parent)

    revision = local_fs._windows_atomic_publish_no_replace(
        None,
        PathRef(("C:", "source", "stage.txt")),
        PathRef(("C:", "destination", "published.txt")),
        "expected-revision",
    )

    assert revision == "published-revision"
    open_event = events[0]
    assert open_event[0] == "open"
    access = open_event[2]
    assert isinstance(access, int)
    assert access & local_fs._WINDOWS_DELETE_ACCESS
    assert access & local_fs._WINDOWS_FILE_READ_ATTRIBUTES
    assert events[1] == ("revision", 22, r"C:\source\stage.txt")
    assert events[2] == ("rename", 22, 12, "published.txt", r"C:\source\stage.txt")
    assert events[3] == ("revision", 22, r"C:\destination\published.txt")
    assert events[-1] == ("close", 22)


@pytest.mark.parametrize("tamper", ["changed", "unknown"])
async def test_windows_directory_publish_rejects_manifest_tamper_before_primitive_entry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tamper: str,
) -> None:
    from aws_tui.domain import local_fs

    fs = LocalFS(root=tmp_path)
    staged = PathRef(("stage",))
    destination = PathRef(("published",))
    expected = (
        StageManifestEntry(PathRef(()), EntryKind.DIRECTORY, "root-revision"),
        StageManifestEntry(PathRef(("child.txt",)), EntryKind.FILE, "owned-child-revision"),
    )
    state = {
        "child_revision": "owned-child-revision",
        "unknown_child": False,
        "stage_exists": True,
        "destination_exists": False,
    }
    events: list[tuple[object, ...]] = []

    class FakeChild:
        def __init__(self, name: str) -> None:
            self.name = name

        def __str__(self) -> str:
            return rf"C:\source\stage\{self.name}"

    class FakePath:
        def __init__(self, path: str) -> None:
            self.path = path

        def iterdir(self) -> Iterator[FakeChild]:
            assert self.path == r"C:\source\stage"
            children = [FakeChild("child.txt")]
            if state["unknown_child"]:
                children.append(FakeChild("unknown.txt"))
            return iter(children)

    class FakeAPI:
        def open(self, path: str, *, access: int, disposition: int) -> int:
            events.append(("open", path, access, disposition))
            if path.endswith("child.txt"):
                return 23
            if path.endswith("unknown.txt"):
                return 24
            return 22

        def revision(self, handle: int, path: str) -> str:
            events.append(("revision", handle, path))
            if handle == 23:
                return str(state["child_revision"])
            if handle == 24:
                return "unknown-child-revision"
            return "published-root-revision" if "published" in path else "root-revision"

        def attributes(self, handle: int, _path: str) -> int:
            return local_fs._WINDOWS_FILE_ATTRIBUTE_DIRECTORY if handle == 22 else 0

        def final_path(self, _handle: int, path: str) -> str:
            return path

        def rename_handle(self, handle: int, parent_handle: int, name: str, path: str) -> None:
            events.append(("rename", handle, parent_handle, name, path))
            state["stage_exists"] = False
            state["destination_exists"] = True

        def close(self, handle: int) -> None:
            events.append(("close", handle))

    @contextmanager
    def locked_parent(_root: Path | None, path: PathRef) -> Iterator[tuple[str, int, str, str]]:
        if path == staged:
            yield r"C:\source", 11, "stage", r"c:\source"
        else:
            yield r"C:\destination", 12, "published", r"c:\destination"

    async def stale_async_scan(
        _root: PathRef, _path: PathRef | None = None
    ) -> tuple[StageManifestEntry, ...]:
        return expected

    real_run_sync = local_fs.anyio.to_thread.run_sync

    async def replace_before_primitive(function: object, *args: object) -> object:
        if tamper == "changed":
            state["child_revision"] = "replacement-child-revision"
        else:
            state["unknown_child"] = True
        return await real_run_sync(function, *args)  # type: ignore[arg-type]

    monkeypatch.setattr(local_fs, "_WINDOWS", True)
    monkeypatch.setattr(local_fs, "Path", FakePath)
    monkeypatch.setattr(local_fs, "_windows_api", lambda: FakeAPI())
    monkeypatch.setattr(local_fs, "_windows_locked_parent", locked_parent)
    monkeypatch.setattr(fs, "_capture_stage_manifest", stale_async_scan, raising=False)
    monkeypatch.setattr(local_fs.anyio.to_thread, "run_sync", replace_before_primitive)

    with pytest.raises(ConflictError, match="stage manifest changed"):
        await fs.atomic_publish_directory_no_replace(
            staged,
            destination,
            expected_manifest=expected,
        )

    assert state["stage_exists"] is True
    assert state["destination_exists"] is False
    assert any(event[0] == "open" and str(event[1]).endswith("child.txt") for event in events)
    assert not any(event[0] == "rename" for event in events)


@pytest.mark.parametrize("tamper", ["child_revision", "child_kind", "root_revision"])
def test_windows_directory_publish_revalidates_retained_tree_before_rename(
    monkeypatch: pytest.MonkeyPatch,
    tamper: str,
) -> None:
    from aws_tui.domain import local_fs

    staged = PathRef(("stage",))
    destination = PathRef(("published",))
    expected = (
        StageManifestEntry(PathRef(()), EntryKind.DIRECTORY, "root-revision"),
        StageManifestEntry(PathRef(("child.txt",)), EntryKind.FILE, "child-revision"),
    )
    events: list[tuple[object, ...]] = []
    revision_calls: dict[int, int] = {22: 0, 23: 0}
    attribute_calls: dict[int, int] = {22: 0, 23: 0}

    class FakeChild:
        name = "child.txt"

        def __str__(self) -> str:
            return r"C:\source\stage\child.txt"

    class FakePath:
        def __init__(self, path: str) -> None:
            self.path = path

        def iterdir(self) -> Iterator[FakeChild]:
            assert self.path == r"C:\source\stage"
            return iter([FakeChild()])

    class FakeAPI:
        def open(self, path: str, *, access: int, disposition: int) -> int:
            del access, disposition
            handle = 23 if path.endswith("child.txt") else 22
            events.append(("open", handle, path))
            return handle

        def revision(self, handle: int, _path: str) -> str:
            revision_calls[handle] += 1
            if handle == 23:
                if tamper == "child_revision" and revision_calls[handle] > 1:
                    return "replacement-revision"
                return "child-revision"
            if tamper == "root_revision" and revision_calls[handle] > 1:
                return "changed-root-revision"
            return "root-revision"

        def attributes(self, handle: int, _path: str) -> int:
            attribute_calls[handle] += 1
            if handle == 22:
                return local_fs._WINDOWS_FILE_ATTRIBUTE_DIRECTORY
            if tamper == "child_kind" and attribute_calls[handle] > 1:
                return local_fs._WINDOWS_FILE_ATTRIBUTE_DIRECTORY
            return 0

        def final_path(self, _handle: int, path: str) -> str:
            return path

        def rename_handle(self, *args: object) -> None:
            events.append(("rename", *args))

        def close(self, handle: int) -> None:
            events.append(("close", handle))

    @contextmanager
    def locked_parent(_root: Path | None, path: PathRef) -> Iterator[tuple[str, int, str, str]]:
        if path == staged:
            yield r"C:\source", 11, "stage", r"c:\source"
        else:
            yield r"C:\destination", 12, "published", r"c:\destination"

    monkeypatch.setattr(local_fs, "Path", FakePath)
    monkeypatch.setattr(local_fs, "_windows_api", lambda: FakeAPI())
    monkeypatch.setattr(local_fs, "_windows_locked_parent", locked_parent)

    with pytest.raises(ConflictError, match="stage manifest changed"):
        local_fs._windows_atomic_publish_directory_no_replace(
            None,
            staged,
            destination,
            expected,
        )

    assert not any(event[0] == "rename" for event in events)
    assert ("close", 23) in events
    assert ("close", 22) in events


def test_windows_claim_reads_created_identity_before_parent_walk_releases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from aws_tui.domain import local_fs

    events: list[tuple[object, ...]] = []

    class FakeAPI:
        def mkdir(self, path: str) -> None:
            events.append(("mkdir", path))

        def open(self, path: str, *, access: int, disposition: int) -> int:
            events.append(("open", path, access, disposition))
            return 22

        def revision(self, handle: int, path: str) -> str:
            events.append(("revision", handle, path))
            return "windows:7:9:0:13:17"

        def attributes(self, _handle: int, _path: str) -> int:
            return local_fs._WINDOWS_FILE_ATTRIBUTE_DIRECTORY

        def final_path(self, _handle: int, path: str) -> str:
            return path

        def close(self, handle: int) -> None:
            events.append(("close", handle))

    @contextmanager
    def locked_parent(_root: Path | None, path: PathRef) -> Iterator[tuple[str, int, str, str]]:
        events.append(("parent-enter",))
        yield r"C:\root", 11, path.name, r"c:\root"
        events.append(("parent-exit",))

    monkeypatch.setattr(local_fs, "_windows_api", lambda: FakeAPI())
    monkeypatch.setattr(local_fs, "_windows_locked_parent", locked_parent)

    identity = local_fs._windows_claim_directory(None, PathRef(("C:", "claimed")))

    assert identity == "windows:7:9:0:13:17"
    assert events.index(("revision", 22, r"C:\root\claimed")) < events.index(("parent-exit",))
    assert events.index(("close", 22)) < events.index(("parent-exit",))


@pytest.mark.asyncio
async def test_windows_virtual_root_lists_all_drives(monkeypatch: pytest.MonkeyPatch) -> None:
    from aws_tui.domain import local_fs

    monkeypatch.setattr(local_fs, "_WINDOWS", True)
    monkeypatch.setattr(
        local_fs.os,  # type: ignore[attr-defined]
        "listdrives",
        lambda: ["C:\\", "D:\\"],
        raising=False,
    )

    entries = await LocalFS().list(PathRef())

    assert [(entry.name, entry.kind) for entry in entries] == [
        ("C:", EntryKind.DIRECTORY),
        ("D:", EntryKind.DIRECTORY),
    ]


async def test_windows_rooted_list_uses_handle_strategy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from aws_tui.domain import local_fs

    expected = tmp_path.stat()
    called: list[tuple[Path | None, PathRef]] = []

    def windows_list(root: Path | None, path: PathRef) -> list[tuple[str, os.stat_result, str]]:
        called.append((root, path))
        return [("safe.txt", expected, "change-time-revision")]

    def posix_list(_root: Path, _path: PathRef) -> list[tuple[str, os.stat_result]]:
        raise AssertionError("Windows rooted list reached the POSIX dir_fd strategy")

    monkeypatch.setattr(local_fs, "_WINDOWS", True)
    monkeypatch.setattr(local_fs, "_windows_list", windows_list, raising=False)
    monkeypatch.setattr(local_fs, "_rooted_list", posix_list)

    entries = await LocalFS(root=tmp_path).list(PathRef())

    assert called == [(tmp_path.resolve(), PathRef())]
    assert [entry.name for entry in entries] == ["safe.txt"]


@pytest.mark.skipif(os.name != "nt", reason="Windows-specific LocalFS contract")
@pytest.mark.parametrize("rooted", [True, False], ids=["rooted", "unrooted"])
async def test_windows_provider_supports_full_file_contract(tmp_path: Path, rooted: bool) -> None:
    fs = LocalFS(root=tmp_path) if rooted else LocalFS()
    base = PathRef() if rooted else _host_path_ref(tmp_path)

    def child(*segments: str) -> PathRef:
        return PathRef((*base.segments, *segments))

    await fs.mkdir(child("nested", "child"))
    await fs.write_stream(child("nested", "source.txt"), _agen([b"windows-safe"]))

    entries = await fs.list(child("nested"))
    entry = await fs.stat(child("nested", "source.txt"))
    payload = await _drain(await fs.read_stream(child("nested", "source.txt")))

    assert [(item.name, item.kind) for item in entries] == [
        ("child", EntryKind.DIRECTORY),
        ("source.txt", EntryKind.FILE),
    ]
    assert entry.size == len(b"windows-safe")
    assert payload == b"windows-safe"

    await fs.rename(child("nested", "source.txt"), child("nested", "renamed.txt"))
    await fs.delete_empty_directory(child("nested", "child"))
    await fs.delete(child("nested"))

    assert not (tmp_path / "nested").exists()


@pytest.mark.skipif(os.name != "nt", reason="Windows-specific reparse containment")
async def test_windows_rooted_provider_rejects_intermediate_reparse_points(
    tmp_path: Path,
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    secret = outside / "secret.txt"
    secret.write_bytes(b"outside")
    _symlink_or_skip(root / "jump", outside, target_is_directory=True)
    inside = root / "inside.txt"
    inside.write_bytes(b"inside")
    fs = LocalFS(root=root)

    async def read_secret() -> None:
        await _drain(await fs.read_stream(PathRef(("jump", "secret.txt"))))

    operations = [
        fs.list(PathRef(("jump",))),
        fs.stat(PathRef(("jump", "secret.txt"))),
        read_secret(),
        fs.write_stream(PathRef(("jump", "new.txt")), _agen([b"escaped"])),
        fs.mkdir(PathRef(("jump", "nested"))),
        fs.rename(PathRef(("inside.txt",)), PathRef(("jump", "moved.txt"))),
        fs.delete(PathRef(("jump", "secret.txt"))),
    ]
    for operation in operations:
        with pytest.raises(ConflictError, match="reparse point"):
            await operation

    assert secret.read_bytes() == b"outside"
    assert not (outside / "new.txt").exists()
    assert inside.read_bytes() == b"inside"


def test_windows_drive_discovery_falls_back_before_python_312(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from aws_tui.domain import local_fs

    monkeypatch.delattr(local_fs.os, "listdrives", raising=False)  # type: ignore[attr-defined]
    monkeypatch.setattr(
        local_fs.Path,  # type: ignore[attr-defined]
        "exists",
        lambda path: str(path) in {"C:\\", "D:\\"},
    )

    assert [entry.name for entry in _windows_drive_entries()] == ["C:", "D:"]


# ---------------------------------------------------------------------------
# list / stat
# ---------------------------------------------------------------------------


async def test_list_empty_dir(tmp_path: Path) -> None:
    fs = _make_fs(tmp_path)
    assert await fs.list(PathRef(())) == []


async def test_list_with_file_and_dir(tmp_path: Path) -> None:
    (tmp_path / "f.txt").write_bytes(b"abc")
    (tmp_path / "d").mkdir()
    fs = _make_fs(tmp_path)
    entries = await fs.list(PathRef(()))
    names = sorted(e.name for e in entries)
    assert names == ["d", "f.txt"]
    kinds = {e.name: e.kind for e in entries}
    assert kinds["d"] == EntryKind.DIRECTORY
    assert kinds["f.txt"] == EntryKind.FILE
    sizes = {e.name: e.size for e in entries}
    assert sizes["f.txt"] == 3
    assert sizes["d"] is None


async def test_list_missing_dir_raises_not_found(tmp_path: Path) -> None:
    fs = _make_fs(tmp_path)
    with pytest.raises(NotFoundError):
        await fs.list(PathRef.from_posix("/missing"))


async def test_stat_file(tmp_path: Path) -> None:
    (tmp_path / "x").write_bytes(b"x")
    fs = _make_fs(tmp_path)
    entry = await fs.stat(PathRef.from_posix("/x"))
    assert entry.kind == EntryKind.FILE
    assert entry.size == 1
    assert entry.modified is not None


async def test_stat_missing_raises(tmp_path: Path) -> None:
    fs = _make_fs(tmp_path)
    with pytest.raises(NotFoundError):
        await fs.stat(PathRef.from_posix("/nope"))


async def test_stat_reports_leaf_symlink_without_following_it(tmp_path: Path) -> None:
    target = tmp_path / "target.txt"
    target.write_bytes(b"target")
    _symlink_or_skip(tmp_path / "link.txt", target)

    entry = await _make_fs(tmp_path).stat(PathRef.from_posix("/link.txt"))

    assert entry.kind == EntryKind.SYMLINK


# ---------------------------------------------------------------------------
# mkdir / delete / rename
# ---------------------------------------------------------------------------


async def test_mkdir_creates_nested(tmp_path: Path) -> None:
    fs = _make_fs(tmp_path)
    await fs.mkdir(PathRef.from_posix("/a/b/c"))
    assert (tmp_path / "a" / "b" / "c").is_dir()


async def test_mkdir_idempotent_for_dirs(tmp_path: Path) -> None:
    fs = _make_fs(tmp_path)
    p = PathRef.from_posix("/x")
    await fs.mkdir(p)
    await fs.mkdir(p)  # exist_ok=True ⇒ no raise


async def test_mkdir_conflicts_with_file(tmp_path: Path) -> None:
    (tmp_path / "f").write_bytes(b"x")
    fs = _make_fs(tmp_path)
    with pytest.raises(ConflictError):
        await fs.mkdir(PathRef.from_posix("/f"))


@pytest.mark.parametrize("rooted", [True, False], ids=["rooted", "unrooted"])
async def test_claim_directory_returns_created_identity(tmp_path: Path, rooted: bool) -> None:

    fs = LocalFS(root=tmp_path) if rooted else LocalFS()
    path = (
        PathRef.from_posix("/claimed")
        if rooted
        else PathRef.from_posix((tmp_path / "claimed").as_posix())
    )

    identity = await fs.claim_directory(path)
    created = await fs.stat(path)

    assert created.etag is not None
    assert identity == created.etag


async def test_delete_file(tmp_path: Path) -> None:
    p = tmp_path / "f"
    p.write_bytes(b"x")
    fs = _make_fs(tmp_path)
    await fs.delete(PathRef.from_posix("/f"))
    assert not p.exists()


async def test_conditional_delete_removes_unchanged_file(tmp_path: Path) -> None:
    target = tmp_path / "file.txt"
    target.write_bytes(b"original")
    fs = _make_fs(tmp_path)
    observed = await fs.stat(PathRef.from_posix("/file.txt"))

    await fs.delete(PathRef.from_posix("/file.txt"), expected_etag=observed.etag)

    assert not target.exists()


async def test_conditional_delete_preserves_changed_file(tmp_path: Path) -> None:
    target = tmp_path / "file.txt"
    target.write_bytes(b"original")
    fs = _make_fs(tmp_path)
    observed = await fs.stat(PathRef.from_posix("/file.txt"))
    target.write_bytes(b"changed-content")

    with pytest.raises(ConflictError, match="source changed"):
        await fs.delete(PathRef.from_posix("/file.txt"), expected_etag=observed.etag)

    assert target.read_bytes() == b"changed-content"


@pytest.mark.skipif(os.name != "nt", reason="Windows ChangeTime contract")
async def test_windows_conditional_delete_detects_metadata_only_change(tmp_path: Path) -> None:
    target = tmp_path / "file.txt"
    target.write_bytes(b"unchanged-content")
    fs = _make_fs(tmp_path)
    observed = await fs.stat(PathRef.from_posix("/file.txt"))

    original = target.stat()
    os.utime(
        target,
        ns=(original.st_atime_ns, original.st_mtime_ns + 2_000_000_000),
    )
    with pytest.raises(ConflictError, match="source changed"):
        await fs.delete(PathRef.from_posix("/file.txt"), expected_etag=observed.etag)

    assert target.read_bytes() == b"unchanged-content"


async def test_delete_empty_directory_refuses_children(tmp_path: Path) -> None:
    directory = tmp_path / "folder"
    directory.mkdir()
    (directory / "late.txt").write_bytes(b"keep")

    with pytest.raises(ConflictError, match="not empty"):
        await _make_fs(tmp_path).delete_empty_directory(PathRef.from_posix("/folder"))

    assert (directory / "late.txt").read_bytes() == b"keep"


async def test_delete_empty_directory_removes_empty_directory(tmp_path: Path) -> None:
    directory = tmp_path / "folder"
    directory.mkdir()

    await _make_fs(tmp_path).delete_empty_directory(PathRef.from_posix("/folder"))

    assert not directory.exists()


async def test_delete_directory_recursive(tmp_path: Path) -> None:
    (tmp_path / "d" / "e").mkdir(parents=True)
    (tmp_path / "d" / "x.txt").write_bytes(b"x")
    (tmp_path / "d" / "e" / "y.txt").write_bytes(b"y")
    fs = _make_fs(tmp_path)
    await fs.delete(PathRef.from_posix("/d"))
    assert not (tmp_path / "d").exists()


async def test_delete_rejects_provider_root(tmp_path: Path) -> None:
    marker = tmp_path / "keep.txt"
    marker.write_text("keep", encoding="utf-8")

    with pytest.raises(ProviderError, match="provider root"):
        await _make_fs(tmp_path).delete(PathRef(()))

    assert marker.read_text(encoding="utf-8") == "keep"


@pytest.mark.parametrize("segments", [(".",), ("tmp", "..")])
async def test_unrestricted_delete_rejects_root_aliases(segments: tuple[str, ...]) -> None:
    with pytest.raises(ProviderError, match="dot segment"):
        await LocalFS().delete(PathRef(segments))


async def test_delete_missing_raises(tmp_path: Path) -> None:
    fs = _make_fs(tmp_path)
    with pytest.raises(NotFoundError):
        await fs.delete(PathRef.from_posix("/nope"))


async def test_rename_file(tmp_path: Path) -> None:
    (tmp_path / "a").write_bytes(b"x")
    fs = _make_fs(tmp_path)
    await fs.rename(PathRef.from_posix("/a"), PathRef.from_posix("/b"))
    assert (tmp_path / "b").read_bytes() == b"x"
    assert not (tmp_path / "a").exists()


async def test_rename_into_subdir(tmp_path: Path) -> None:
    (tmp_path / "a").write_bytes(b"x")
    (tmp_path / "sub").mkdir()
    fs = _make_fs(tmp_path)
    await fs.rename(PathRef.from_posix("/a"), PathRef.from_posix("/sub/b"))
    assert (tmp_path / "sub" / "b").read_bytes() == b"x"


async def test_rename_conflict(tmp_path: Path) -> None:
    (tmp_path / "a").write_bytes(b"x")
    (tmp_path / "b").write_bytes(b"y")
    fs = _make_fs(tmp_path)
    with pytest.raises(ConflictError):
        await fs.rename(PathRef.from_posix("/a"), PathRef.from_posix("/b"))


@pytest.mark.skipif(os.name == "nt", reason="POSIX dir_fd race injection")
async def test_rename_atomically_rejects_destination_created_at_mutation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from aws_tui.domain import local_fs

    (tmp_path / "a").write_bytes(b"source")
    real_rename = local_fs._rename_no_replace_at

    def race(src_fd: int, src: str, dst_fd: int, dst: str) -> None:
        fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666, dir_fd=dst_fd)
        os.write(fd, b"concurrent")
        os.close(fd)
        real_rename(src_fd, src, dst_fd, dst)

    monkeypatch.setattr(local_fs, "_rename_no_replace_at", race)

    with pytest.raises(ConflictError):
        await _make_fs(tmp_path).rename(PathRef.from_posix("/a"), PathRef.from_posix("/b"))

    assert (tmp_path / "a").read_bytes() == b"source"
    assert (tmp_path / "b").read_bytes() == b"concurrent"


@pytest.mark.parametrize(
    ("src", "dst"),
    [(PathRef(()), PathRef.from_posix("/moved")), (PathRef.from_posix("/a"), PathRef(()))],
)
async def test_rename_rejects_provider_root(tmp_path: Path, src: PathRef, dst: PathRef) -> None:
    (tmp_path / "a").write_text("keep", encoding="utf-8")

    with pytest.raises(ProviderError, match="provider root"):
        await _make_fs(tmp_path).rename(src, dst)

    assert (tmp_path / "a").read_text(encoding="utf-8") == "keep"


async def test_unrestricted_rename_rejects_dot_segment_alias() -> None:
    with pytest.raises(ProviderError, match="dot segment"):
        await LocalFS().rename(PathRef((".",)), PathRef.from_posix("/moved"))


@pytest.mark.skipif(os.name == "nt", reason="POSIX publication primitive")
@pytest.mark.parametrize("rooted", [True, False], ids=["rooted", "unrooted"])
async def test_publish_returns_destination_revision(tmp_path: Path, rooted: bool) -> None:
    stage = tmp_path / "stage.txt"
    destination = tmp_path / "published.txt"
    stage.write_bytes(b"owned")
    fs = LocalFS(root=tmp_path) if rooted else LocalFS()
    staged = PathRef.from_posix("/stage.txt") if rooted else PathRef.from_posix(stage.as_posix())
    published = (
        PathRef.from_posix("/published.txt")
        if rooted
        else PathRef.from_posix(destination.as_posix())
    )
    expected = await fs.capture_stage_revision(staged)

    revision = await fs.atomic_publish_no_replace(
        staged,
        published,
        expected_source_revision=expected,
    )

    assert revision == (await fs.stat(published)).etag
    assert destination.read_bytes() == b"owned"
    assert not stage.exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX publication primitive")
async def test_rooted_publish_rejects_stage_replaced_before_primitive_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from aws_tui.domain import local_fs

    stage = tmp_path / "stage.txt"
    destination = tmp_path / "published.txt"
    stage.write_bytes(b"owned")
    fs = LocalFS(root=tmp_path)
    staged = PathRef.from_posix("/stage.txt")
    expected = await fs.capture_stage_revision(staged)
    real_publish = local_fs._rooted_atomic_publish_no_replace

    def replace_then_publish(
        root: Path,
        source: PathRef,
        target: PathRef,
        expected_revision: str,
    ) -> str:
        stage.unlink()
        stage.write_bytes(b"replacement")
        return real_publish(root, source, target, expected_revision)

    monkeypatch.setattr(local_fs, "_rooted_atomic_publish_no_replace", replace_then_publish)

    with pytest.raises(ConflictError, match="stage changed"):
        await fs.atomic_publish_no_replace(
            staged,
            PathRef.from_posix("/published.txt"),
            expected_source_revision=expected,
        )

    assert stage.read_bytes() == b"replacement"
    assert not destination.exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX publication primitive")
async def test_unrooted_publish_rejects_stage_replaced_before_primitive_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from aws_tui.domain import local_fs

    stage = tmp_path / "stage.txt"
    destination = tmp_path / "published.txt"
    stage.write_bytes(b"owned")
    fs = LocalFS()
    staged = PathRef.from_posix(stage.as_posix())
    published = PathRef.from_posix(destination.as_posix())
    expected = await fs.capture_stage_revision(staged)
    real_publish = local_fs._unrooted_atomic_publish_no_replace

    def replace_then_publish(source: str, target: str, expected_revision: str) -> str:
        stage.unlink()
        stage.write_bytes(b"replacement")
        return real_publish(source, target, expected_revision)

    monkeypatch.setattr(local_fs, "_unrooted_atomic_publish_no_replace", replace_then_publish)

    with pytest.raises(ConflictError, match="stage changed"):
        await fs.atomic_publish_no_replace(
            staged,
            published,
            expected_source_revision=expected,
        )

    assert stage.read_bytes() == b"replacement"
    assert not destination.exists()


# ---------------------------------------------------------------------------
# Streaming I/O
# ---------------------------------------------------------------------------


async def test_write_then_read_small(tmp_path: Path) -> None:
    fs = _make_fs(tmp_path)
    await fs.write_stream(PathRef.from_posix("/h.txt"), _agen([b"hi"]))
    out = await _drain(await fs.read_stream(PathRef.from_posix("/h.txt")))
    assert out == b"hi"


async def test_write_then_read_roundtrip_16mb(tmp_path: Path) -> None:
    """16 MiB round-trip — exercises multi-chunk read path."""
    fs = _make_fs(tmp_path)
    payload = os.urandom(16 * 1024 * 1024)

    async def src() -> AsyncIterator[bytes]:
        for i in range(0, len(payload), 1 << 20):
            yield payload[i : i + (1 << 20)]

    await fs.write_stream(PathRef.from_posix("/big.bin"), src(), total_size=len(payload))
    out = await _drain(
        await fs.read_stream(PathRef.from_posix("/big.bin"), chunk_size=4 * 1024 * 1024)
    )
    assert out == payload


async def test_progress_callback_called(tmp_path: Path) -> None:
    fs = _make_fs(tmp_path)
    seen: list[int] = []

    def cb(p: TransferProgress) -> None:
        seen.append(p.bytes_transferred)

    await fs.write_stream(
        PathRef.from_posix("/p"),
        _agen([b"abc", b"def", b"gh"]),
        total_size=8,
        progress=cb,
    )
    assert seen == [3, 6, 8]


async def test_read_missing_raises(tmp_path: Path) -> None:
    fs = _make_fs(tmp_path)
    with pytest.raises(NotFoundError):
        await _drain(await fs.read_stream(PathRef.from_posix("/nope")))


@pytest.mark.skipif(os.name == "nt", reason="POSIX FIFO open semantics")
@pytest.mark.parametrize("rooted", [True, False])
async def test_read_stream_rejects_fifo_without_waiting_for_a_writer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    rooted: bool,
) -> None:
    from aws_tui.domain import local_fs

    fifo = tmp_path / "source.pipe"
    os.mkfifo(fifo)
    fs = LocalFS(root=tmp_path if rooted else None)
    path = PathRef.from_posix("/source.pipe" if rooted else fifo.as_posix())
    opened: list[int] = []
    real_open = local_fs._open_nofollow

    def guarded_open(host: str, flags: int, *, dir_fd: int | None = None, mode: int = 0o666) -> int:
        if Path(host).name == fifo.name:
            # Fail before a blocking FIFO open can strand the test worker.
            assert flags & os.O_NONBLOCK
            fd = real_open(host, flags, dir_fd=dir_fd, mode=mode)
            opened.append(fd)
            return fd
        return real_open(host, flags, dir_fd=dir_fd, mode=mode)

    monkeypatch.setattr(local_fs, "_open_nofollow", guarded_open)

    with pytest.raises(local_fs.UnsupportedSourceError, match="not a regular file"):
        await _drain(await fs.read_stream(path))

    assert len(opened) == 1
    with pytest.raises(OSError, match="Bad file descriptor") as closed:
        os.fstat(opened[0])
    assert closed.value.errno == errno.EBADF


async def test_read_stream_does_not_open_until_iteration(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from aws_tui.domain import local_fs

    (tmp_path / "payload.txt").write_bytes(b"payload")
    calls = 0
    real_open = local_fs._rooted_open

    def _recording_open(*args: object, **kwargs: object) -> int:
        nonlocal calls
        calls += 1
        return real_open(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(local_fs, "_rooted_open", _recording_open)
    stream = await LocalFS(root=tmp_path).read_stream(PathRef.from_posix("/payload.txt"))

    assert calls == 0
    await stream.aclose()
    assert calls == 0


async def test_read_stream_closes_descriptor_when_fstat_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from aws_tui.domain import local_fs

    (tmp_path / "payload.txt").write_bytes(b"payload")
    closed: list[int] = []
    real_fstat = os.fstat
    real_close = os.close

    def _failing_fstat(fd: int) -> os.stat_result:
        if fd == 777:
            raise OSError("boom")
        return real_fstat(fd)

    def _recording_close(fd: int) -> None:
        if fd == 777:
            closed.append(fd)
        else:
            real_close(fd)

    open_name = "_windows_open" if os.name == "nt" else "_rooted_open"
    monkeypatch.setattr(local_fs, open_name, lambda *_args, **_kwargs: 777)
    monkeypatch.setattr(local_fs.os, "fstat", _failing_fstat)
    monkeypatch.setattr(local_fs.os, "close", _recording_close)

    stream = await LocalFS(root=tmp_path).read_stream(PathRef.from_posix("/payload.txt"))
    with pytest.raises(ProviderError):
        await _drain(stream)

    assert closed == [777]


async def test_read_stream_closes_descriptor_cancelled_during_the_thread_hop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cancel delivered while the opener thread runs must not leak the fd.

    ``anyio.to_thread.run_sync`` defaults to ``abandon_on_cancel=False``, but
    that shield is an anyio cancel scope and does not stop the raw
    ``asyncio.Task.cancel()`` a Textual worker issues. The awaiting coroutine
    unwinds *before* the worker thread returns, so the descriptor does not exist
    yet when the caller's ``finally`` runs -- it is produced afterwards, with
    nothing left holding it. ``_FdClaim`` closes it from the thread side in that
    ordering. Both exclusive streaming groups cancel in-flight reads routinely.
    """
    import asyncio
    import threading
    import time

    from aws_tui.domain import local_fs

    (tmp_path / "payload.txt").write_bytes(b"payload")
    closed: list[int] = []
    entered = threading.Event()

    def _slow_open(*_args: object, **_kwargs: object) -> int:
        entered.set()
        time.sleep(0.25)
        return 777

    open_name = "_windows_open" if os.name == "nt" else "_rooted_open"
    monkeypatch.setattr(local_fs, open_name, _slow_open)
    monkeypatch.setattr(local_fs.os, "close", closed.append)

    stream = await LocalFS(root=tmp_path).read_stream(PathRef.from_posix("/payload.txt"))
    task = asyncio.ensure_future(_drain(stream))
    await asyncio.to_thread(entered.wait, 5)
    task.cancel()
    with suppress(BaseException):
        await task

    # The opener is still running; the claim closes the descriptor when it lands.
    for _ in range(100):
        if closed:
            break
        await asyncio.sleep(0.02)

    assert closed == [777], "descriptor opened on the worker thread was not closed"


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["read", "write"])
@pytest.mark.parametrize("close_fails", [False, True])
async def test_cancelled_stream_closes_descriptor_before_queued_file_io_starts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str, close_fails: bool
) -> None:
    import asyncio
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from aws_tui.domain import local_fs

    (tmp_path / "payload.txt").write_bytes(b"payload")
    captured = []
    opener_name = "_windows_open" if os.name == "nt" else "_rooted_open"
    original_open = getattr(local_fs, opener_name)

    def capture_open(*args, **kwargs):
        descriptor = original_open(*args, **kwargs)
        captured.append(descriptor)
        return descriptor

    monkeypatch.setattr(local_fs, opener_name, capture_open)
    if close_fails:
        original_fdopen = local_fs.os.fdopen

        def fail_after_close(*args, **kwargs):
            file = original_fdopen(*args, **kwargs)
            original_close = file.close

            def close():
                if not file.closed:
                    original_close()
                    raise OSError(errno.EIO, "synthetic close failure")

            file.close = close
            return file

        monkeypatch.setattr(local_fs.os, "fdopen", fail_after_close)
    loop = asyncio.get_running_loop()
    original_executor_call = loop.run_in_executor
    queued = asyncio.Event()
    close_queued = asyncio.Event()
    release = threading.Event()
    with ThreadPoolExecutor(max_workers=1) as executor:
        blocker = executor.submit(release.wait, 5)

        def queue_file_io(_executor, function, *args):
            future = original_executor_call(executor, function, *args)
            if queued.is_set():
                close_queued.set()
            queued.set()
            return future

        monkeypatch.setattr(loop, "run_in_executor", queue_file_io)
        stream = await LocalFS(root=tmp_path).read_stream(PathRef(("payload.txt",)))
        if operation == "read":
            task = asyncio.create_task(anext(stream))
        else:

            async def source():
                yield b"replacement"

            task = asyncio.create_task(
                LocalFS(root=tmp_path).write_stream(PathRef(("payload.txt",)), source())
            )
        try:
            await asyncio.wait_for(queued.wait(), timeout=EVENT_TIMEOUT_SECONDS)
            task.cancel()
            await asyncio.wait_for(close_queued.wait(), timeout=EVENT_TIMEOUT_SECONDS)
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done(), "cancellation must drain the owned close"
            release.set()
            expected_error = ProviderError if close_fails else asyncio.CancelledError
            with pytest.raises(expected_error):
                await task
            assert len(captured) == 1
            with pytest.raises(OSError, match=rf"\[Errno {errno.EBADF}\]") as exc:
                os.fstat(captured[0])
            assert exc.value.errno == errno.EBADF
        finally:
            release.set()
            blocker.result(timeout=5)
            if not task.done():
                task.cancel()
            with suppress(asyncio.CancelledError, ProviderError):
                await task
            await stream.aclose()
            for descriptor in captured:
                with suppress(OSError):
                    os.close(descriptor)


# ---------------------------------------------------------------------------
# Symlinks
# ---------------------------------------------------------------------------


async def test_symlink_reported_with_symlink_kind(tmp_path: Path) -> None:
    target = tmp_path / "target.txt"
    target.write_bytes(b"x")
    link = tmp_path / "link.txt"
    _symlink_or_skip(link, target)
    fs = _make_fs(tmp_path)
    entries = await fs.list(PathRef(()))
    by_name = {e.name: e for e in entries}
    assert by_name["link.txt"].kind == EntryKind.SYMLINK


async def test_delete_symlink_removes_link_without_touching_target(tmp_path: Path) -> None:
    target = tmp_path / "target.txt"
    target.write_bytes(b"keep")
    link = tmp_path / "link.txt"
    _symlink_or_skip(link, target)

    await _make_fs(tmp_path).delete(PathRef.from_posix("/link.txt"))

    assert target.read_bytes() == b"keep"
    assert not link.exists()
    assert not link.is_symlink()


async def test_delete_symlink_to_outside_sandbox_removes_link(tmp_path: Path) -> None:
    outside = tmp_path.parent / f"{tmp_path.name}-outside.txt"
    outside.write_bytes(b"keep")
    link = tmp_path / "outside-link.txt"
    _symlink_or_skip(link, outside)
    try:
        await _make_fs(tmp_path).delete(PathRef.from_posix("/outside-link.txt"))

        assert outside.read_bytes() == b"keep"
        assert not link.is_symlink()
    finally:
        outside.unlink(missing_ok=True)


async def test_rename_symlink_moves_link_without_touching_target(tmp_path: Path) -> None:
    target = tmp_path / "target.txt"
    target.write_bytes(b"keep")
    link = tmp_path / "link.txt"
    _symlink_or_skip(link, target)

    await _make_fs(tmp_path).rename(
        PathRef.from_posix("/link.txt"), PathRef.from_posix("/renamed.txt")
    )

    renamed = tmp_path / "renamed.txt"
    assert not link.is_symlink()
    assert renamed.is_symlink()
    assert renamed.read_bytes() == b"keep"


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks need admin on Windows")
async def test_read_refuses_leaf_replaced_with_external_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from aws_tui.domain import local_fs

    root = tmp_path / "root"
    root.mkdir()
    leaf = root / "file"
    leaf.write_bytes(b"inside")
    outside = tmp_path / "outside"
    outside.write_bytes(b"outside")
    real_open = local_fs._open_nofollow

    def race(path: str, flags: int, **kwargs: int | None) -> int:
        leaf.unlink()
        leaf.symlink_to(outside)
        return real_open(path, flags, **kwargs)

    monkeypatch.setattr(local_fs, "_open_nofollow", race)

    with pytest.raises(ConflictError, match="refusing symlink"):
        await _drain(await LocalFS(root=root).read_stream(PathRef.from_posix("/file")))

    assert outside.read_bytes() == b"outside"


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks need admin on Windows")
async def test_write_refuses_leaf_replaced_with_external_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from aws_tui.domain import local_fs

    root = tmp_path / "root"
    root.mkdir()
    leaf = root / "file"
    leaf.write_bytes(b"inside")
    outside = tmp_path / "outside"
    outside.write_bytes(b"outside")
    real_open = local_fs._open_nofollow

    def race(path: str, flags: int, **kwargs: int | None) -> int:
        leaf.unlink()
        leaf.symlink_to(outside)
        return real_open(path, flags, **kwargs)

    monkeypatch.setattr(local_fs, "_open_nofollow", race)

    with pytest.raises(ConflictError, match="refusing symlink"):
        await LocalFS(root=root).write_stream(PathRef.from_posix("/file"), _agen([b"replacement"]))

    assert outside.read_bytes() == b"outside"


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks need admin on Windows")
async def test_read_cannot_escape_when_intermediate_directory_is_replaced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from aws_tui.domain import local_fs

    root = tmp_path / "root"
    parent = root / "parent"
    parent.mkdir(parents=True)
    (parent / "file").write_bytes(b"inside")
    displaced = root / "displaced"
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "file").write_bytes(b"outside")
    real_open = local_fs._open_nofollow
    raced = False

    def race(path: str, flags: int, **kwargs: int | None) -> int:
        nonlocal raced
        if not raced:
            raced = True
            parent.rename(displaced)
            parent.symlink_to(outside, target_is_directory=True)
        return real_open(path, flags, **kwargs)

    monkeypatch.setattr(local_fs, "_open_nofollow", race)

    try:
        stream = await LocalFS(root=root).read_stream(PathRef.from_posix("/parent/file"))
        result = await _drain(stream)
    except (ConflictError, ProviderError):
        result = b"inside"

    assert result == b"inside"


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks need admin on Windows")
async def test_write_cannot_escape_when_intermediate_directory_is_replaced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from aws_tui.domain import local_fs

    root = tmp_path / "root"
    parent = root / "parent"
    parent.mkdir(parents=True)
    (parent / "file").write_bytes(b"inside")
    displaced = root / "displaced"
    outside = tmp_path / "outside"
    outside.mkdir()
    outside_file = outside / "file"
    outside_file.write_bytes(b"outside")
    real_open = local_fs._open_nofollow
    raced = False

    def race(path: str, flags: int, **kwargs: int | None) -> int:
        nonlocal raced
        if not raced:
            raced = True
            parent.rename(displaced)
            parent.symlink_to(outside, target_is_directory=True)
        return real_open(path, flags, **kwargs)

    monkeypatch.setattr(local_fs, "_open_nofollow", race)

    with suppress(ConflictError, ProviderError):
        await LocalFS(root=root).write_stream(
            PathRef.from_posix("/parent/file"), _agen([b"replacement"])
        )

    assert outside_file.read_bytes() == b"outside"


@pytest.mark.skipif(os.name == "nt", reason="POSIX dir_fd capability contract")
async def test_rooted_read_fails_when_secure_relative_traversal_is_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from aws_tui.domain import local_fs

    (tmp_path / "file").write_bytes(b"inside")
    monkeypatch.setattr(local_fs, "_supports_secure_dir_fd", lambda: False, raising=False)

    with pytest.raises(ProviderError, match="secure relative filesystem operations"):
        await _drain(await LocalFS(root=tmp_path).read_stream(PathRef.from_posix("/file")))


@pytest.mark.skipif(os.name == "nt", reason="POSIX no-follow capability contract")
async def test_unrooted_read_fails_when_no_follow_open_is_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "file"
    target.write_bytes(b"inside")
    monkeypatch.delattr(os, "O_NOFOLLOW", raising=False)

    with pytest.raises(ProviderError, match="no-follow file opens"):
        await _drain(await LocalFS().read_stream(PathRef.from_posix(target.as_posix())))


async def test_listing_rejects_results_beyond_safety_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from aws_tui.domain import local_fs

    (tmp_path / "a.txt").write_text("a")
    (tmp_path / "b.txt").write_text("b")
    monkeypatch.setattr(local_fs, "_MAX_LISTING_ENTRIES", 1)

    with pytest.raises(ProviderError, match="listing safety limit"):
        await LocalFS(root=tmp_path).list(PathRef(()))


# ---------------------------------------------------------------------------
# Permissions
# ---------------------------------------------------------------------------


@pytest.mark.skipif(
    sys.platform == "win32" or os.geteuid() == 0,
    reason="root bypasses permission bits; Windows perms differ",
)
async def test_permission_denied_on_unreadable_dir(tmp_path: Path) -> None:
    secret = tmp_path / "secret"
    secret.mkdir()
    (secret / "inside.txt").write_bytes(b"x")
    secret.chmod(0)
    try:
        fs = _make_fs(tmp_path)
        with pytest.raises(PermissionDeniedError):
            await fs.list(PathRef.from_posix("/secret"))
    finally:
        # Restore so pytest can clean up tmp_path.
        secret.chmod(stat.S_IRWXU)


async def test_unrooted_listing_maps_child_stat_permission_error_to_denied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A child whose lstat is denied must surface as PermissionDeniedError.

    The rooted listing already maps this; the unrooted loop caught only
    FileNotFoundError, so the raw PermissionError escaped the provider contract.
    """
    from anyio import Path as AnyioPath

    from aws_tui.domain import local_fs

    (tmp_path / "locked.txt").write_bytes(b"x")
    (tmp_path / "open.txt").write_bytes(b"y")
    real_stat_entry = local_fs._stat_entry

    async def stat_entry(host: AnyioPath) -> FileEntry:
        if host.name == "locked.txt":
            raise PermissionError(errno.EACCES, "Permission denied", str(host))
        return await real_stat_entry(host)

    monkeypatch.setattr(local_fs, "_stat_entry", stat_entry)

    with pytest.raises(PermissionDeniedError):
        await LocalFS().list(PathRef.from_posix(str(tmp_path)))


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX mode bits")
@pytest.mark.asyncio
async def test_failed_etag_delete_restores_the_quarantined_original(tmp_path: Path) -> None:
    """A failed delete must not leave the entry renamed to its hidden claim.

    The ``expected_etag`` path renames the target to
    ``.aws-tui-delete-<uuid>`` to claim it. If the removal then fails
    partway, returning without restoring left the caller's directory gone from
    the listing and present only as a dotfile, while the operation reported an
    error. Reachable in production through ``CrossFsMove``, whose source delete
    passes ``expected_etag``.
    """
    payload = tmp_path / "payload"
    (payload / "sub").mkdir(parents=True)
    (payload / "sub" / "f.txt").write_text("x", encoding="utf-8")
    (payload / "sub").chmod(0o500)  # unwritable: rmtree fails inside the tree
    fs = LocalFS()
    ref = PathRef((str(payload),))
    entry = await fs.stat(ref)

    try:
        with pytest.raises(PermissionDeniedError):
            await fs.delete(ref, expected_etag=entry.etag)

        assert payload.is_dir(), "the original must be restored"
        assert [p.name for p in tmp_path.iterdir()] == ["payload"]
    finally:
        (payload / "sub").chmod(0o700)


# ── Unrooted LocalFS: the only production configuration ──────────────────────
#
# `composition.py` builds `S3Service` without a `local_root`, and nothing in
# `src/` ever sets one, so `LocalFS()` with no root is what every local-pane
# operation runs against. A census of the whole suite found unrooted `mkdir`,
# `write_stream` and `delete_empty_directory` were never called at all, and no
# unrooted `delete` ever SUCCEEDED anywhere — the calls that existed were two
# rejections and one induced-failure restore. The tests below exercise the
# unrooted success paths and the guards that protect them.


@pytest.mark.skipif(os.name == "nt", reason="POSIX unrooted contract")
async def test_unrooted_delete_removes_a_file_and_a_directory(tmp_path: Path) -> None:
    """No unrooted delete succeeded anywhere in the suite before this.

    `local_fs.py:416` routes directories to `shutil.rmtree` and everything else
    to `unlink`. All four operand mutations of that branch survived: inverting
    it broke directory deletion entirely (or file deletion entirely) while the
    only existing test still passed, because it asserts `PermissionDeniedError`
    and gets one either way.
    """
    fs = LocalFS()
    victim_file = tmp_path / "gone.txt"
    victim_file.write_bytes(b"bye")
    victim_dir = tmp_path / "tree"
    (victim_dir / "nested").mkdir(parents=True)
    (victim_dir / "nested" / "leaf.txt").write_bytes(b"leaf")

    await fs.delete(PathRef.from_posix(str(victim_file)))
    assert not victim_file.exists(), "unrooted file delete did not remove the file"

    await fs.delete(PathRef.from_posix(str(victim_dir)))
    assert not victim_dir.exists(), "unrooted directory delete did not remove the tree"


@pytest.mark.skipif(os.name == "nt", reason="POSIX unrooted contract")
async def test_unrooted_conditional_delete_refuses_a_changed_source(tmp_path: Path) -> None:
    """`CrossFsMove` deletes the source only after a revision match.

    That check is the sole protection against deleting a source the user
    modified after the copy read it. Neutralising any of its three lines let the
    delete proceed, destroying the newer content while the destination kept the
    older bytes.
    """
    fs = LocalFS()
    target = tmp_path / "f.txt"
    target.write_bytes(b"ORIGINAL")
    ref = PathRef.from_posix(str(target))
    stale = (await fs.stat(ref)).etag

    target.write_bytes(b"NEWER USER DATA")

    with pytest.raises(ConflictError):
        await fs.delete(ref, expected_etag=stale)

    assert target.read_bytes() == b"NEWER USER DATA", "newer content was destroyed"

    # Positive control: the same call succeeds against a current revision.
    current = (await fs.stat(ref)).etag
    await fs.delete(ref, expected_etag=current)
    assert not target.exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX unrooted contract")
async def test_unrooted_delete_empty_directory_refuses_a_non_empty_one(tmp_path: Path) -> None:
    """A non-empty directory must survive, visibly.

    Two mutations made this report success while renaming the directory to a
    hidden `.aws-tui-rmdir-<uuid>` quarantine — so the user's directory
    and everything in it appeared to vanish while the operation claimed to have
    worked.
    """
    fs = LocalFS()
    occupied = tmp_path / "busy"
    occupied.mkdir()
    (occupied / "child.txt").write_bytes(b"still here")

    with pytest.raises(ConflictError):
        await fs.delete_empty_directory(PathRef.from_posix(str(occupied)))

    assert occupied.is_dir(), "the directory was not restored after the refusal"
    assert (occupied / "child.txt").read_bytes() == b"still here"
    hidden = [p.name for p in tmp_path.iterdir() if p.name.startswith(".")]
    assert hidden == [], f"the directory was left quarantined under {hidden}"

    # Positive control: an actually-empty directory is removed.
    empty = tmp_path / "empty"
    empty.mkdir()
    await fs.delete_empty_directory(PathRef.from_posix(str(empty)))
    assert not empty.exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX unrooted contract")
async def test_unrooted_rename_refuses_to_replace_an_existing_destination(
    tmp_path: Path,
) -> None:
    """`_rename_no_replace` must not clobber a destination the user never named.

    Forcing its Windows branch made it fall through to `Path.rename`, which
    silently replaces. Nothing caught it: unrooted rename had exactly one call
    in the suite, a dot-segment rejection that never reaches this code.
    """
    fs = LocalFS()
    source = tmp_path / "src.txt"
    source.write_bytes(b"source")
    occupied = tmp_path / "dst.txt"
    occupied.write_bytes(b"PRE-EXISTING")

    with pytest.raises(ConflictError):
        await fs.rename(PathRef.from_posix(str(source)), PathRef.from_posix(str(occupied)))

    assert occupied.read_bytes() == b"PRE-EXISTING", "rename replaced the destination"
    assert source.read_bytes() == b"source", "rename consumed the source anyway"

    # Positive control: renaming onto a free name works.
    free = tmp_path / "free.txt"
    await fs.rename(PathRef.from_posix(str(source)), PathRef.from_posix(str(free)))
    assert free.read_bytes() == b"source"
    assert not source.exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX unrooted contract")
async def test_unrooted_mkdir_and_write_stream_actually_create(tmp_path: Path) -> None:
    """Neither had a single unrooted call anywhere in the suite.

    Both bodies could be replaced with `pass` while reporting success.
    """
    fs = LocalFS()
    made = tmp_path / "made"
    await fs.mkdir(PathRef.from_posix(str(made)))
    assert made.is_dir(), "unrooted mkdir reported success without creating anything"

    written = made / "out.txt"
    await fs.write_stream(PathRef.from_posix(str(written)), _agen([b"payload"]))
    assert written.read_bytes() == b"payload", "unrooted write_stream wrote nothing"


@pytest.mark.skipif(os.name == "nt", reason="POSIX unrooted contract")
async def test_unrooted_directory_publish_validates_its_manifest(tmp_path: Path) -> None:
    """A staged tree that changed after staging must be refused, not published.

    `_validate_stage_manifest` closes the TOCTOU window between cross_fs's own
    verification and the rename. Every one of its mutations survived — the
    unrooted directory-publish path had ZERO test calls — so a tree tampered
    with after staging published as if intact, and the transactional guarantee
    failed open.
    """
    fs = LocalFS()
    staged = tmp_path / "stage"
    staged.mkdir()
    (staged / "expected.txt").write_bytes(b"expected")
    destination = tmp_path / "published"
    staged_ref = PathRef.from_posix(str(staged))
    manifest = tuple(
        __import__(
            "aws_tui.domain.local_fs", fromlist=["_unrooted_stage_manifest"]
        )._unrooted_stage_manifest(staged)
    )

    # Tamper AFTER the manifest was captured.
    (staged / "smuggled.txt").write_bytes(b"tampered in")

    with pytest.raises(ProviderError, match="stage manifest changed"):
        await fs.atomic_publish_directory_no_replace(
            staged_ref,
            PathRef.from_posix(str(destination)),
            expected_manifest=manifest,
        )

    assert not destination.exists(), "a tampered stage was published anyway"


@pytest.mark.skipif(os.name == "nt", reason="POSIX unrooted contract")
async def test_unrooted_directory_publish_returns_the_published_revision(
    tmp_path: Path,
) -> None:
    """Positive control, and F12's pin: the publish lands and reports a revision.

    Dropping the final `return _local_etag(...)` made publish return None; in
    the OVERWRITE path the missing revision left the destination MISSING.
    """
    fs = LocalFS()
    staged = tmp_path / "stage"
    staged.mkdir()
    (staged / "file.txt").write_bytes(b"content")
    destination = tmp_path / "published"
    manifest = tuple(
        __import__(
            "aws_tui.domain.local_fs", fromlist=["_unrooted_stage_manifest"]
        )._unrooted_stage_manifest(staged)
    )

    revision = await fs.atomic_publish_directory_no_replace(
        PathRef.from_posix(str(staged)),
        PathRef.from_posix(str(destination)),
        expected_manifest=manifest,
    )

    assert revision, "publish reported no revision"
    assert (destination / "file.txt").read_bytes() == b"content"
    assert not staged.exists(), "the stage was left behind after publishing"


@pytest.mark.skipif(os.name == "nt", reason="POSIX unrooted contract")
async def test_unrooted_claimed_stage_directory_is_owner_only(tmp_path: Path) -> None:
    """The stage container's 0o700 is the isolation the publish path relies on.

    Staged payloads pass through this directory before publication; at 0o701
    (or looser) another local user can traverse into a stage mid-transfer. The
    mode constant was mutable with the suite green — unrooted `claim_directory`
    had one caller in tests and none asserted the mode.
    """
    import stat as stat_module

    fs = LocalFS()
    claimed = tmp_path / "stage-container"

    await fs.claim_directory(PathRef.from_posix(str(claimed)))

    assert claimed.is_dir()
    mode = stat_module.S_IMODE(claimed.stat().st_mode)
    assert mode == 0o700, f"stage container is {mode:o}, not owner-only"


@pytest.mark.skipif(os.name == "nt", reason="POSIX folder modes")
@pytest.mark.parametrize("rooted", [True, False], ids=["rooted", "unrooted"])
async def test_a_public_claim_follows_the_umask_and_a_private_claim_stays_owner_only(
    tmp_path: Path, rooted: bool
) -> None:
    """A claimed folder that is published must get the mode of a new folder."""
    fs = LocalFS(root=tmp_path) if rooted else LocalFS()

    def ref(name: str) -> PathRef:
        return PathRef((name,)) if rooted else PathRef.from_posix(str(tmp_path / name))

    previous = os.umask(0o027)
    try:
        await fs.claim_directory(ref("private"))
        await fs.claim_directory(ref("public"), private=False)
    finally:
        os.umask(previous)

    assert stat.S_IMODE((tmp_path / "private").stat().st_mode) == 0o700
    assert stat.S_IMODE((tmp_path / "public").stat().st_mode) == 0o750


@pytest.mark.skipif(os.name == "nt", reason="native POSIX directory permission failure")
async def test_rooted_delete_restores_claim_on_permission_failure(tmp_path: Path) -> None:
    directory = tmp_path / "payload"
    locked = directory / "locked"
    locked.mkdir(parents=True)
    (locked / "file.txt").write_bytes(b"retained")
    provider = LocalFS(root=tmp_path)
    revision = (await provider.stat(PathRef(("payload",)))).etag
    locked.chmod(0o500)
    try:
        with pytest.raises(PermissionDeniedError):
            await provider.delete(PathRef(("payload",)), expected_etag=revision)
        assert (locked / "file.txt").read_bytes() == b"retained"
        assert not list(tmp_path.glob(".aws-tui-delete-*"))
    finally:
        for path in tmp_path.rglob("locked"):
            path.chmod(0o700)


@pytest.mark.skipif(
    sys.platform == "win32" or os.geteuid() == 0,
    reason="POSIX mode bits; root bypasses them",
)
@pytest.mark.parametrize("rooted", [True, False], ids=["rooted", "unrooted"])
async def test_delete_refuses_a_tree_with_a_read_only_subdirectory_before_removing_anything(
    tmp_path: Path, rooted: bool
) -> None:
    tree = tmp_path / "tree"
    read_only = tree / "read_only"
    read_only.mkdir(parents=True)
    (tree / "keep.txt").write_bytes(b"keep")
    (read_only / "inner.txt").write_bytes(b"inner")
    read_only.chmod(0o500)
    provider = LocalFS(root=tmp_path) if rooted else LocalFS()
    target = PathRef(("tree",)) if rooted else PathRef.from_posix(str(tree))
    try:
        with pytest.raises(PermissionDeniedError):
            await provider.delete(target)
        assert (tree / "keep.txt").read_bytes() == b"keep"
        assert (read_only / "inner.txt").read_bytes() == b"inner"
        assert not list(tmp_path.glob(".aws-tui-delete-*"))
    finally:
        read_only.chmod(stat.S_IRWXU)


@pytest.mark.skipif(os.name == "nt", reason="POSIX quarantine rename")
async def test_direct_conditional_delete_drains_its_claim_before_cancellation_returns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio
    import threading

    from aws_tui.domain import local_fs

    source = tmp_path / "source.txt"
    source.write_bytes(b"original data")
    fs = LocalFS()
    ref = PathRef.from_posix(str(source))
    revision = (await fs.stat(ref)).etag
    claimed, release = threading.Event(), threading.Event()
    original = local_fs._rename_no_replace

    def blocked_claim(src: str, dst: str, *, fresh_destination: bool = False) -> None:
        original(src, dst, fresh_destination=fresh_destination)
        if src == str(source):
            claimed.set()
            assert release.wait(5)

    monkeypatch.setattr(local_fs, "_rename_no_replace", blocked_claim)
    deleting = asyncio.create_task(fs.delete(ref, expected_etag=revision))
    try:
        assert await asyncio.wait_for(asyncio.to_thread(claimed.wait, 2), 3)
        deleting.cancel()
        await asyncio.sleep(0.02)
        deleting.cancel()
        await asyncio.sleep(0.02)
        assert not deleting.done()
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await deleting
    assert not list(tmp_path.iterdir())


@pytest.mark.skipif(os.name == "nt", reason="POSIX quarantine metadata failure")
@pytest.mark.parametrize("replacement", [False, True])
@pytest.mark.parametrize(
    ("rooted", "empty_directory", "conditional"),
    [
        (False, False, True),
        (True, False, False),
        (True, False, True),
        (True, True, False),
        (True, True, True),
        (False, True, True),
    ],
)
async def test_delete_restores_claim_when_post_rename_metadata_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    rooted: bool,
    empty_directory: bool,
    conditional: bool,
    replacement: bool,
) -> None:
    from aws_tui.domain import local_fs

    source = tmp_path / "source"
    if empty_directory:
        source.mkdir()
    else:
        source.write_bytes(b"original bytes")
    fs = LocalFS(root=tmp_path) if rooted else LocalFS()
    ref = PathRef(("source",)) if rooted else PathRef.from_posix(str(source))
    revision = (await fs.stat(ref)).etag if conditional else None
    original_stat, original_lstat = os.stat, os.lstat
    # Replacing os.stat must not change platform capability detection.
    secure_dir_fd = local_fs._supports_secure_dir_fd()
    monkeypatch.setattr(local_fs, "_supports_secure_dir_fd", lambda: secure_dir_fd)
    replacement_created = False

    def fail_claim_metadata(path) -> None:
        nonlocal replacement_created
        if isinstance(path, (str, Path)) and Path(path).name.startswith(".aws-tui-"):
            if replacement and not replacement_created:
                if empty_directory:
                    source.mkdir()
                    (source / "external.txt").write_bytes(b"external bytes")
                else:
                    source.write_bytes(b"external bytes")
                replacement_created = True
            raise OSError(errno.EIO, "post-rename metadata failure")

    def failing_stat(path, *args, **kwargs):
        fail_claim_metadata(path)
        return original_stat(path, *args, **kwargs)

    def failing_lstat(path, *args, **kwargs):
        fail_claim_metadata(path)
        return original_lstat(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", failing_stat)
    monkeypatch.setattr(os, "lstat", failing_lstat)
    delete = fs.delete_empty_directory if empty_directory else fs.delete
    with pytest.raises(ProviderError) as failure:
        await delete(ref, expected_etag=revision)
    monkeypatch.undo()
    assert source.exists()
    if replacement:
        assert "restored from" in str(failure.value)
        quarantines = [path for path in tmp_path.iterdir() if path != source]
        assert len(quarantines) == 1
        assert quarantines[0].name in str(failure.value)
        assert isinstance(failure.value.__cause__, FileExistsError)
        original_failure = failure.value.__cause__.__context__
        assert isinstance(original_failure, OSError)
        assert original_failure.errno == errno.EIO
        if empty_directory:
            assert not list(quarantines[0].iterdir())
            assert (source / "external.txt").read_bytes() == b"external bytes"
        else:
            assert quarantines[0].read_bytes() == b"original bytes"
            assert source.read_bytes() == b"external bytes"
    else:
        if not empty_directory:
            assert source.read_bytes() == b"original bytes"
        assert list(tmp_path.iterdir()) == [source]


def test_backslash_is_an_ordinary_name_character_on_posix() -> None:
    """A backslash in a POSIX file name was refused as an unsafe segment.

    Uploads, listings and renames of such names failed. Only Windows treats a backslash as a
    separator, so only there is it unsafe.
    """
    from aws_tui.domain import local_fs
    from aws_tui.domain.filesystem import PathRef, ProviderError

    if local_fs._WINDOWS:
        return
    local_fs._validate_relative(PathRef.from_posix("/a\\b.txt"))
    with pytest.raises(ProviderError):
        local_fs._validate_relative(PathRef.from_posix("/a/../b"))


async def test_a_cancelled_write_waits_for_its_file_flush_before_closing_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The flush runs on a worker thread; a cancel must not close the file under it.

    A closed descriptor number can be reused by the next open, so an abandoned flush
    could fail with EBADF or flush an unrelated file.
    """
    import asyncio
    import threading

    from aws_tui.domain import local_fs

    entered = threading.Event()
    release = threading.Event()
    observed: list[int] = []

    def blocking_sync(fd: int) -> None:
        entered.set()
        release.wait(10)
        observed.append(os.fstat(fd).st_size)

    monkeypatch.setattr(local_fs, "_fsync_file", blocking_sync)
    write = asyncio.create_task(
        LocalFS(root=tmp_path).write_stream(PathRef.from_posix("/file"), _agen([b"data"]))
    )
    assert await asyncio.to_thread(entered.wait, 10)
    write.cancel()

    done, _ = await asyncio.wait({write}, timeout=0.5)
    release.set()

    assert not done, "the cancelled write closed its file while the flush was running"
    with pytest.raises(asyncio.CancelledError):
        await write
    assert observed == [4]


class _NoReplaceRenameUnsupported:
    """A C library whose no-replace rename fails as on NFS, 9p, ecryptfs or an old FUSE."""

    def __init__(self, code: int) -> None:
        self.code = code
        self.calls = 0

    def renameat2(self, *args: object) -> int:
        self.calls += 1
        ctypes.set_errno(self.code)
        return -1


@pytest.fixture(
    params=[errno.EINVAL, errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS],
    ids=["EINVAL", "ENOTSUP", "EOPNOTSUPP", "ENOSYS"],
)
def no_replace_rename_unsupported(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> _NoReplaceRenameUnsupported:
    from aws_tui.domain import local_fs

    libc = _NoReplaceRenameUnsupported(request.param)
    monkeypatch.setattr(local_fs.ctypes, "CDLL", lambda *args, **kwargs: libc)
    return libc


def _rename_fs(tmp_path: Path, rooted: bool) -> tuple[LocalFS, Callable[[str], PathRef]]:
    if rooted:
        return LocalFS(root=tmp_path), lambda name: PathRef.from_posix("/" + name)
    return LocalFS(), lambda name: PathRef.from_posix(str(tmp_path / name))


@pytest.mark.skipif(os.name == "nt", reason="POSIX rename primitives")
@pytest.mark.parametrize("rooted", [True, False], ids=["rooted", "unrooted"])
async def test_a_file_is_renamed_where_the_file_system_has_no_no_replace_rename(
    tmp_path: Path, no_replace_rename_unsupported: _NoReplaceRenameUnsupported, rooted: bool
) -> None:
    fs, ref = _rename_fs(tmp_path, rooted)
    (tmp_path / "a.txt").write_bytes(b"payload")

    await fs.rename(ref("a.txt"), ref("b.txt"))

    assert no_replace_rename_unsupported.calls == 1
    assert (tmp_path / "b.txt").read_bytes() == b"payload"
    assert not (tmp_path / "a.txt").exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX rename primitives")
@pytest.mark.parametrize("rooted", [True, False], ids=["rooted", "unrooted"])
async def test_a_file_never_replaces_a_destination_without_a_no_replace_rename(
    tmp_path: Path, no_replace_rename_unsupported: _NoReplaceRenameUnsupported, rooted: bool
) -> None:
    fs, ref = _rename_fs(tmp_path, rooted)
    (tmp_path / "a.txt").write_bytes(b"payload")
    (tmp_path / "b.txt").write_bytes(b"PRE-EXISTING")

    with pytest.raises(ConflictError):
        await fs.rename(ref("a.txt"), ref("b.txt"))

    assert (tmp_path / "b.txt").read_bytes() == b"PRE-EXISTING"
    assert (tmp_path / "a.txt").read_bytes() == b"payload"


@pytest.mark.skipif(os.name == "nt", reason="POSIX rename primitives")
@pytest.mark.parametrize("rooted", [True, False], ids=["rooted", "unrooted"])
async def test_a_folder_rename_without_a_no_replace_rename_names_the_limitation(
    tmp_path: Path, no_replace_rename_unsupported: _NoReplaceRenameUnsupported, rooted: bool
) -> None:
    fs, ref = _rename_fs(tmp_path, rooted)
    (tmp_path / "folder").mkdir()
    (tmp_path / "folder" / "inside.txt").write_bytes(b"kept")

    with pytest.raises(ProviderError, match="cannot rename a folder") as caught:
        await fs.rename(ref("folder"), ref("renamed"))

    assert not isinstance(caught.value, ConflictError)
    assert (tmp_path / "folder" / "inside.txt").read_bytes() == b"kept"
    assert not (tmp_path / "renamed").exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX rename primitives")
async def test_a_staged_file_publishes_where_the_file_system_has_no_no_replace_rename(
    tmp_path: Path, no_replace_rename_unsupported: _NoReplaceRenameUnsupported
) -> None:
    """The publish step of every copy and download into such a folder."""
    fs = _make_fs(tmp_path)
    (tmp_path / "stage").write_bytes(b"payload")
    revision = await fs.capture_stage_revision(PathRef.from_posix("/stage"))

    await fs.atomic_publish_no_replace(
        PathRef.from_posix("/stage"),
        PathRef.from_posix("/published"),
        expected_source_revision=revision,
    )

    assert (tmp_path / "published").read_bytes() == b"payload"
    assert not (tmp_path / "stage").exists()
    (tmp_path / "stage").write_bytes(b"second")
    revision = await fs.capture_stage_revision(PathRef.from_posix("/stage"))
    with pytest.raises(ConflictError):
        await fs.atomic_publish_no_replace(
            PathRef.from_posix("/stage"),
            PathRef.from_posix("/published"),
            expected_source_revision=revision,
        )
    assert (tmp_path / "published").read_bytes() == b"payload"


@pytest.mark.skipif(os.name == "nt", reason="POSIX rename primitives")
@pytest.mark.parametrize("operation", ["copy", "move"])
@pytest.mark.parametrize("rooted", [True, False], ids=["rooted", "unrooted"])
async def test_a_file_transfer_into_a_folder_without_a_no_replace_rename_leaves_no_stage(
    tmp_path: Path,
    no_replace_rename_unsupported: _NoReplaceRenameUnsupported,
    rooted: bool,
    operation: str,
) -> None:
    """A copy published the file, then failed to remove its empty stage folder.

    The stage folder is removed through a rename to a fresh random name, which such a file
    system refused for every folder: the copy reported failure and left
    ``.<name>.aws-tui-stage-<hex>`` behind.
    """
    source_root = tmp_path / "source"
    destination_root = tmp_path / "destination"
    source_root.mkdir()
    destination_root.mkdir()
    (source_root / "a.txt").write_bytes(b"payload")
    source = LocalFS(root=source_root)
    destination, ref = _rename_fs(destination_root, rooted)

    if operation == "copy":
        done = await CrossFsCopy(source=source, destination=destination).copy(
            PathRef.from_posix("/a.txt"), ref("a.txt")
        )
    else:
        done = await CrossFsMove(source=source, destination=destination).move(
            PathRef.from_posix("/a.txt"), ref("a.txt")
        )

    assert done is True
    assert no_replace_rename_unsupported.calls > 0
    assert (destination_root / "a.txt").read_bytes() == b"payload"
    assert [entry.name for entry in destination_root.iterdir()] == ["a.txt"]
    assert (source_root / "a.txt").exists() is (operation == "copy")


@pytest.mark.skipif(os.name == "nt", reason="POSIX rename primitives")
@pytest.mark.parametrize("rooted", [True, False], ids=["rooted", "unrooted"])
async def test_a_file_copy_leaves_no_stage_where_the_c_library_has_no_no_replace_rename(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rooted: bool
) -> None:
    """The same stage removal on a C library without renameat2, such as glibc before 2.28."""
    from aws_tui.domain import local_fs

    monkeypatch.setattr(local_fs.ctypes, "CDLL", lambda *args, **kwargs: SimpleNamespace())
    source_root = tmp_path / "source"
    destination_root = tmp_path / "destination"
    source_root.mkdir()
    destination_root.mkdir()
    (source_root / "a.txt").write_bytes(b"payload")
    destination, ref = _rename_fs(destination_root, rooted)

    done = await CrossFsCopy(source=LocalFS(root=source_root), destination=destination).copy(
        PathRef.from_posix("/a.txt"), ref("a.txt")
    )

    assert done is True
    assert (destination_root / "a.txt").read_bytes() == b"payload"
    assert [entry.name for entry in destination_root.iterdir()] == ["a.txt"]


@pytest.mark.skipif(os.name == "nt", reason="POSIX rename primitives")
@pytest.mark.parametrize("rooted", [True, False], ids=["rooted", "unrooted"])
async def test_a_folder_deletes_where_the_file_system_has_no_no_replace_rename(
    tmp_path: Path, no_replace_rename_unsupported: _NoReplaceRenameUnsupported, rooted: bool
) -> None:
    fs, ref = _rename_fs(tmp_path, rooted)
    (tmp_path / "folder" / "sub").mkdir(parents=True)
    (tmp_path / "folder" / "sub" / "inside.txt").write_bytes(b"gone")
    (tmp_path / "empty").mkdir()
    revision = (await fs.stat(ref("folder"))).etag

    await fs.delete(ref("folder"), expected_etag=revision)
    await fs.delete_empty_directory(ref("empty"))

    assert no_replace_rename_unsupported.calls == 2
    assert list(tmp_path.iterdir()) == []


@pytest.mark.skipif(os.name == "nt", reason="POSIX rename primitives")
@pytest.mark.parametrize("rooted", [True, False], ids=["rooted", "unrooted"])
def test_a_folder_claim_never_replaces_an_entry_without_a_no_replace_rename(
    tmp_path: Path, no_replace_rename_unsupported: _NoReplaceRenameUnsupported, rooted: bool
) -> None:
    """A plain rename would silently replace an empty folder at the claimed name."""
    from aws_tui.domain import local_fs

    (tmp_path / "folder").mkdir()
    (tmp_path / "taken").mkdir()
    taken = (tmp_path / "taken").stat().st_ino

    def claim() -> None:
        if not rooted:
            local_fs._rename_no_replace(
                str(tmp_path / "folder"), str(tmp_path / "taken"), fresh_destination=True
            )
            return
        parent_fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            local_fs._rename_no_replace_at(
                parent_fd, "folder", parent_fd, "taken", fresh_destination=True
            )
        finally:
            os.close(parent_fd)

    with pytest.raises(FileExistsError):
        claim()

    assert (tmp_path / "folder").is_dir()
    assert (tmp_path / "taken").stat().st_ino == taken


@pytest.mark.skipif(os.name == "nt", reason="POSIX rename primitives")
@pytest.mark.parametrize("rooted", [True, False], ids=["rooted", "unrooted"])
async def test_a_claimed_folder_is_never_renamed_back_without_a_no_replace_rename(
    tmp_path: Path,
    no_replace_rename_unsupported: _NoReplaceRenameUnsupported,
    monkeypatch: pytest.MonkeyPatch,
    rooted: bool,
) -> None:
    """Restoring a claim to the user's own name stays strict; the error says where it is.

    A non-empty folder is refused before any claim, so it keeps its name. A folder that passes
    the checks but whose delete then fails is claimed, and it is never renamed back without a
    no-replace rename; the error says where it is.
    """
    fs, ref = _rename_fs(tmp_path, rooted)
    (tmp_path / "folder").mkdir()
    (tmp_path / "folder" / "inside.txt").write_bytes(b"kept")

    with pytest.raises(ConflictError, match="not empty"):
        await fs.delete_empty_directory(ref("folder"))

    assert no_replace_rename_unsupported.calls == 0
    assert (tmp_path / "folder" / "inside.txt").read_bytes() == b"kept"
    assert not [entry for entry in tmp_path.iterdir() if entry.name.startswith(".aws-tui-")]

    (tmp_path / "empty").mkdir()
    from aws_tui.domain import local_fs

    def another_writer_adds_a_file(path: str, dir_fd: int | None = None) -> None:
        # The folder passed the checks and is claimed; another writer then puts a file in it.
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644, dir_fd=dir_fd)
        os.write(fd, b"kept")
        os.close(fd)

    if rooted:
        real_rename_at = local_fs._rename_no_replace_at

        def claim_then_another_writer(
            src_fd: int, src: str, dst_fd: int, dst: str, *, fresh_destination: bool = False
        ) -> None:
            real_rename_at(src_fd, src, dst_fd, dst, fresh_destination=fresh_destination)
            if fresh_destination:
                another_writer_adds_a_file(f"{dst}/inside.txt", dir_fd=dst_fd)

        monkeypatch.setattr(local_fs, "_rename_no_replace_at", claim_then_another_writer)
    else:
        real_rename = local_fs._rename_no_replace

        def claim_then_another_writer_unrooted(
            src: str, dst: str, *, fresh_destination: bool = False
        ) -> None:
            real_rename(src, dst, fresh_destination=fresh_destination)
            if fresh_destination:
                another_writer_adds_a_file(f"{dst}/inside.txt")

        monkeypatch.setattr(local_fs, "_rename_no_replace", claim_then_another_writer_unrooted)
    with pytest.raises(ProviderError, match="could not be restored") as caught:
        await fs.delete_empty_directory(ref("empty"))

    [claimed] = [entry for entry in tmp_path.iterdir() if entry.name.startswith(".aws-tui-rmdir-")]
    assert claimed.name.startswith(".aws-tui-rmdir-")
    assert claimed.name in str(caught.value)
    assert (claimed / "inside.txt").read_bytes() == b"kept"


@pytest.mark.skipif(os.name == "nt", reason="POSIX access modes")
@pytest.mark.parametrize("rooted", [True, False], ids=["rooted", "unrooted"])
async def test_an_empty_folder_whose_parent_refuses_removal_is_refused_before_its_claim(
    tmp_path: Path,
    no_replace_rename_unsupported: _NoReplaceRenameUnsupported,
    monkeypatch: pytest.MonkeyPatch,
    rooted: bool,
) -> None:
    """``rmdir`` needs write and search access to the parent; without it, the folder keeps its name."""
    fs, ref = _rename_fs(tmp_path, rooted)
    (tmp_path / "empty").mkdir()
    real_access = os.access

    def parent_refuses_writes(path: Any, mode: int, **kwargs: Any) -> bool:
        if mode & os.W_OK:
            return False
        return real_access(path, mode, **kwargs)

    monkeypatch.setattr(os, "access", parent_refuses_writes)
    with pytest.raises(PermissionDeniedError):
        await fs.delete_empty_directory(ref("empty"))

    assert no_replace_rename_unsupported.calls == 0
    assert (tmp_path / "empty").is_dir()
    assert not [entry for entry in tmp_path.iterdir() if entry.name.startswith(".aws-tui-")]
