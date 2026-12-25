from __future__ import annotations

import asyncio
import hashlib
import itertools
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from botocore.exceptions import ClientError

from aws_tui.domain.filesystem import (
    ConflictError,
    EntryKind,
    FileEntry,
    NotFoundError,
    PathRef,
    ProviderError,
)
from aws_tui.domain.s3_fs import S3FS

pytestmark = pytest.mark.unit


class _CopyClient:
    def __init__(self) -> None:
        self.list_objects_v2 = AsyncMock(return_value={"Contents": [], "KeyCount": 0})
        self.destination_size = 5 * 1024**3 + 1
        self.destination_etag = '"multipart-etag"'
        self.destination_version_id: str | None = None
        self.copy_object: Any = AsyncMock(
            side_effect=lambda **_kwargs: self.copy_response('"copy-etag"', nested=True)
        )
        self.create_multipart_upload = AsyncMock(return_value={"UploadId": "copy-1"})
        self.upload_part_copy = AsyncMock(
            side_effect=lambda **kwargs: {
                "CopyPartResult": {"ETag": f'"etag-{kwargs["PartNumber"]}"'}
            }
        )
        self.complete_multipart_upload: Any = AsyncMock(
            side_effect=lambda **_kwargs: self.copy_response('"multipart-etag"', nested=False)
        )
        self.abort_multipart_upload = AsyncMock(return_value={})
        self.delete_object = AsyncMock(return_value={})
        self.head_object = AsyncMock(
            side_effect=lambda **kwargs: {
                "ContentLength": 5 * 1024**3 + 1,
                "ContentType": "application/octet-stream",
                "Metadata": {"origin": "test"},
                **(
                    {
                        "ETag": self.destination_etag,
                        "ContentLength": self.destination_size,
                        **(
                            {"VersionId": self.destination_version_id}
                            if self.destination_version_id is not None
                            else {}
                        ),
                    }
                    if kwargs["Key"] == "destination"
                    else {}
                ),
            }
        )
        self.get_object_tagging = AsyncMock(
            return_value={"TagSet": [{"Key": "purpose", "Value": "rename"}]}
        )

    def copy_response(self, etag: str, *, nested: bool) -> dict[str, object]:
        response: dict[str, object] = (
            {"CopyObjectResult": {"ETag": etag}} if nested else {"ETag": etag}
        )
        if self.destination_version_id is not None:
            response["VersionId"] = self.destination_version_id
        return response


class _BlockingCommittedCopyClient(_CopyClient):
    def __init__(self) -> None:
        super().__init__()
        del self.copy_object
        self.copy_committed = asyncio.Event()
        self.release_response = asyncio.Event()

    async def copy_object(self, **_kwargs: object) -> dict[str, object]:
        self.copy_committed.set()
        await self.release_response.wait()
        return self.copy_response('"copy-etag"', nested=True)


class _BlockingCommittedMultipartCopyClient(_CopyClient):
    def __init__(self) -> None:
        super().__init__()
        del self.complete_multipart_upload
        self.copy_committed = asyncio.Event()
        self.release_response = asyncio.Event()

    async def complete_multipart_upload(self, **_kwargs: object) -> dict[str, object]:
        self.copy_committed.set()
        await self.release_response.wait()
        return self.copy_response('"multipart-etag"', nested=False)


def _entry(size: int) -> FileEntry:
    return FileEntry(
        name="source",
        kind=EntryKind.FILE,
        size=size,
        modified=datetime.now(UTC),
        etag="source-etag",
    )


async def _rename_with_size(
    monkeypatch: pytest.MonkeyPatch,
    client: _CopyClient,
    size: int,
    *,
    revision: str = "source-etag",
) -> None:
    fs = S3FS(session=MagicMock(), bucket="bucket")
    client.destination_size = size
    client.destination_etag = '"copy-etag"' if size <= 5 * 1024**3 else '"multipart-etag"'

    async def stat(path: PathRef) -> FileEntry:
        if path.name == "source":
            entry = _entry(size)
            return FileEntry(
                name=entry.name,
                kind=entry.kind,
                size=entry.size,
                modified=entry.modified,
                etag=revision,
            )
        raise NotFoundError(path.as_posix())

    @asynccontextmanager
    async def client_context() -> AsyncIterator[_CopyClient]:
        yield client

    monkeypatch.setattr(fs, "stat", stat)
    monkeypatch.setattr(fs, "_client", client_context)
    await fs.rename(PathRef.from_posix("/source"), PathRef.from_posix("/destination"))


async def test_rename_at_copy_object_limit_uses_atomic_copy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _CopyClient()
    await _rename_with_size(monkeypatch, client, 5 * 1024**3)

    client.copy_object.assert_awaited_once()
    client.create_multipart_upload.assert_not_awaited()
    client.delete_object.assert_awaited_once_with(
        Bucket="bucket", Key="source", IfMatch='"source-etag"'
    )


async def test_rename_above_copy_object_limit_uses_multipart_copy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _CopyClient()
    await _rename_with_size(monkeypatch, client, 5 * 1024**3 + 1)

    client.copy_object.assert_not_awaited()
    client.create_multipart_upload.assert_awaited_once_with(
        Bucket="bucket",
        Key="destination",
        ContentType="application/octet-stream",
        Metadata={"origin": "test"},
        Tagging="purpose=rename",
    )
    assert client.upload_part_copy.await_count > 1
    assert all(
        call.kwargs["CopySourceIfMatch"] == '"source-etag"'
        for call in client.upload_part_copy.await_args_list
    )
    client.complete_multipart_upload.assert_awaited_once()
    assert client.complete_multipart_upload.await_args is not None
    assert client.complete_multipart_upload.await_args.kwargs["IfNoneMatch"] == "*"
    client.abort_multipart_upload.assert_not_awaited()
    client.delete_object.assert_awaited_once_with(
        Bucket="bucket", Key="source", IfMatch='"source-etag"'
    )


async def test_multipart_copy_ranges_cover_every_byte_exactly_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The byte ranges are the whole point of a multipart copy, and were unasserted.

    The sibling test above pins the create/complete/abort/delete calls and
    `CopySourceIfMatch`, but never looked at a single `CopySourceRange`. Both an
    off-by-one on the range end (`- 1` -> `- 2`) and a wrong start offset
    (`range(0, ...)` -> `range(1, ...)`) survived the whole repo suite. Either
    one silently drops bytes from the destination while
    `complete_multipart_upload` still succeeds — and `rename` then issues the
    conditional `delete_object` on the SOURCE. Corrupted copy, deleted original.
    """
    total_size = 5 * 1024**3 + 1
    client = _CopyClient()
    await _rename_with_size(monkeypatch, client, total_size)

    ranges = [call.kwargs["CopySourceRange"] for call in client.upload_part_copy.await_args_list]
    parsed: list[tuple[int, int]] = []
    for raw in ranges:
        assert raw.startswith("bytes="), raw
        start_text, _, end_text = raw.removeprefix("bytes=").partition("-")
        parsed.append((int(start_text), int(end_text)))

    # Contiguous, gapless, non-overlapping, and covering [0, total_size - 1].
    assert parsed[0][0] == 0, f"first part does not start at byte 0: {parsed[0]}"
    assert parsed[-1][1] == total_size - 1, f"last part does not reach EOF: {parsed[-1]}"
    for (_, previous_end), (next_start, _) in itertools.pairwise(parsed):
        assert next_start == previous_end + 1, f"gap or overlap at {previous_end}->{next_start}"
    covered = sum(end - start + 1 for start, end in parsed)
    assert covered == total_size, f"ranges cover {covered} bytes, object is {total_size}"

    # Part numbers must be 1-based and contiguous, or complete_multipart_upload
    # would reject the manifest.
    numbers = [call.kwargs["PartNumber"] for call in client.upload_part_copy.await_args_list]
    assert numbers == list(range(1, len(parsed) + 1))


async def test_rename_maps_concurrent_source_change_to_conflict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _CopyClient()
    client.copy_object.side_effect = ClientError(
        {"Error": {"Code": "PreconditionFailed", "Message": "changed"}},
        "CopyObject",
    )

    with pytest.raises(ConflictError):
        await _rename_with_size(monkeypatch, client, 5 * 1024**3)

    client.delete_object.assert_not_awaited()


async def test_rename_copy_and_delete_are_conditioned_on_observed_etag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _CopyClient()
    await _rename_with_size(monkeypatch, client, 5 * 1024**3)

    client.head_object.assert_any_await(Bucket="bucket", Key="source", IfMatch='"source-etag"')
    client.copy_object.assert_awaited_once_with(
        Bucket="bucket",
        Key="destination",
        CopySource={"Bucket": "bucket", "Key": "source"},
        CopySourceIfMatch='"source-etag"',
        IfNoneMatch="*",
    )
    client.delete_object.assert_awaited_once_with(
        Bucket="bucket", Key="source", IfMatch='"source-etag"'
    )


async def test_rename_copy_passes_source_fields_that_copy_object_does_not_keep(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CopyObject keeps content headers, metadata and tags, but not these five fields."""
    client = _CopyClient()
    source_fields = {
        "StorageClass": "STANDARD_IA",
        "ServerSideEncryption": "aws:kms",
        "SSEKMSKeyId": "key-1",
        "BucketKeyEnabled": True,
        "WebsiteRedirectLocation": "/elsewhere",
    }
    plain_head = client.head_object.side_effect

    def head_object(**kwargs: Any) -> dict[str, Any]:
        response = dict(plain_head(**kwargs))
        if kwargs["Key"] == "source":
            response.update(source_fields)
        return response

    client.head_object.side_effect = head_object
    await _rename_with_size(monkeypatch, client, 5 * 1024**3)

    client.copy_object.assert_awaited_once_with(
        Bucket="bucket",
        Key="destination",
        CopySource={"Bucket": "bucket", "Key": "source"},
        CopySourceIfMatch='"source-etag"',
        IfNoneMatch="*",
        **source_fields,
    )


@pytest.mark.parametrize("size", [5 * 1024**3, 5 * 1024**3 + 1])
async def test_rename_removes_owned_version_when_source_delete_conflicts(
    monkeypatch: pytest.MonkeyPatch,
    size: int,
) -> None:
    client = _CopyClient()
    client.destination_version_id = "owned-version"
    client.delete_object.side_effect = [
        ClientError(
            {"Error": {"Code": "PreconditionFailed", "Message": "changed"}},
            "DeleteObject",
        ),
        {},
    ]

    with pytest.raises(ConflictError):
        await _rename_with_size(monkeypatch, client, size)

    source_delete, cleanup = [call.kwargs for call in client.delete_object.await_args_list]
    assert source_delete == {
        "Bucket": "bucket",
        "Key": "source",
        "IfMatch": '"source-etag"',
    }
    assert cleanup["Bucket"] == "bucket"
    assert cleanup["Key"] == "destination"
    assert cleanup["VersionId"] == "owned-version"
    assert "IfMatch" not in cleanup


async def test_rename_removes_owned_version_for_non_client_source_delete_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _CopyClient()
    client.destination_version_id = "owned-version"
    client.delete_object.side_effect = [RuntimeError("connection closed"), {}]

    with pytest.raises(RuntimeError, match="connection closed"):
        await _rename_with_size(monkeypatch, client, 5 * 1024**3)

    cleanup = client.delete_object.await_args_list[-1].kwargs
    assert cleanup["Bucket"] == "bucket"
    assert cleanup["Key"] == "destination"
    assert cleanup["VersionId"] == "owned-version"
    assert "IfMatch" not in cleanup


@pytest.mark.parametrize("size", [5 * 1024**3, 5 * 1024**3 + 1])
@pytest.mark.parametrize("response_version_id", [None, "", "   ", "null", "NULL", " NuLl "])
async def test_non_owned_version_id_source_failure_does_not_remove_same_etag_replacement(
    monkeypatch: pytest.MonkeyPatch,
    size: int,
    response_version_id: str | None,
) -> None:
    client = _CopyClient()
    client.destination_version_id = response_version_id
    destination_heads = 0
    replacement_installed = False

    async def head_object(**kwargs: object) -> dict[str, object]:
        nonlocal destination_heads
        if kwargs["Key"] == "source":
            return {
                "ContentLength": size,
                "ContentType": "application/octet-stream",
                "Metadata": {"origin": "test"},
            }
        destination_heads += 1
        return {"ETag": client.destination_etag, "ContentLength": size}

    async def delete_object(**kwargs: object) -> dict[str, object]:
        nonlocal replacement_installed
        if kwargs["Key"] == "source":
            replacement_installed = True
            raise RuntimeError("source delete failed after replacement")
        pytest.fail("an unversioned destination must never be deleted during rollback")

    client.head_object.side_effect = head_object
    client.delete_object.side_effect = delete_object

    with pytest.raises(ProviderError, match=r"manual cleanup required.*VersionId"):
        await _rename_with_size(monkeypatch, client, size)

    assert replacement_installed
    assert destination_heads == 0
    assert client.delete_object.await_count == 1


@pytest.mark.parametrize(
    ("size", "client_type"),
    [
        (5 * 1024**3, _BlockingCommittedCopyClient),
        (5 * 1024**3 + 1, _BlockingCommittedMultipartCopyClient),
    ],
)
@pytest.mark.parametrize("response_version_id", [None, "", "   ", "null", "NULL", " NuLl "])
async def test_non_owned_version_id_cancelled_copy_does_not_remove_same_etag_replacement(
    monkeypatch: pytest.MonkeyPatch,
    size: int,
    client_type: type[_BlockingCommittedCopyClient] | type[_BlockingCommittedMultipartCopyClient],
    response_version_id: str | None,
) -> None:
    client = client_type()
    client.destination_version_id = response_version_id
    destination_heads = 0
    replacement_installed = False

    async def head_object(**kwargs: object) -> dict[str, object]:
        nonlocal destination_heads
        if kwargs["Key"] == "source":
            return {
                "ContentLength": size,
                "ContentType": "application/octet-stream",
                "Metadata": {"origin": "test"},
            }
        destination_heads += 1
        return {"ETag": client.destination_etag, "ContentLength": size}

    client.head_object.side_effect = head_object
    rename = asyncio.create_task(_rename_with_size(monkeypatch, client, size))
    await client.copy_committed.wait()

    rename.cancel()
    replacement_installed = True
    client.release_response.set()
    with pytest.raises(asyncio.CancelledError) as exc_info:
        await rename

    assert any("manual cleanup required" in note for note in exc_info.value.__notes__)
    assert replacement_installed
    assert destination_heads == 0
    client.delete_object.assert_not_awaited()


@pytest.mark.parametrize(
    ("size", "client_type"),
    [
        (5 * 1024**3, _BlockingCommittedCopyClient),
        (5 * 1024**3 + 1, _BlockingCommittedMultipartCopyClient),
    ],
)
async def test_cancelled_copy_removes_only_response_owned_version(
    monkeypatch: pytest.MonkeyPatch,
    size: int,
    client_type: type[_BlockingCommittedCopyClient] | type[_BlockingCommittedMultipartCopyClient],
) -> None:
    client = client_type()
    client.destination_version_id = "owned-version"
    rename = asyncio.create_task(_rename_with_size(monkeypatch, client, size))
    await client.copy_committed.wait()

    rename.cancel()
    client.release_response.set()
    with pytest.raises(asyncio.CancelledError):
        await rename

    client.delete_object.assert_awaited_once_with(
        Bucket="bucket", Key="destination", VersionId="owned-version"
    )


@pytest.mark.parametrize("multipart", [False, True])
async def test_rename_requires_manual_cleanup_when_response_omits_etag(
    monkeypatch: pytest.MonkeyPatch,
    multipart: bool,
) -> None:
    client = _CopyClient()
    size = 5 * 1024**3 + 1 if multipart else 5 * 1024**3
    if multipart:
        client.complete_multipart_upload.side_effect = None
        client.complete_multipart_upload.return_value = {}
    else:
        client.copy_object.side_effect = None
        client.copy_object.return_value = {}
    with pytest.raises(ProviderError, match=r"manual cleanup required.*copy response had no ETag"):
        await _rename_with_size(monkeypatch, client, size)

    assert all(call.kwargs["Key"] != "destination" for call in client.head_object.await_args_list)
    client.delete_object.assert_not_awaited()


@pytest.mark.parametrize(
    ("size", "version_id"),
    [
        (5 * 1024**3, None),
        (5 * 1024**3, "owned-version"),
        (5 * 1024**3 + 1, None),
        (5 * 1024**3 + 1, "owned-version"),
    ],
)
async def test_cancel_then_source_delete_error_preserves_cancellation(
    monkeypatch: pytest.MonkeyPatch,
    size: int,
    version_id: str | None,
) -> None:
    client = _CopyClient()
    client.destination_version_id = version_id
    delete_started = asyncio.Event()
    release_delete = asyncio.Event()

    async def delete_object(**kwargs: object) -> dict[str, object]:
        if kwargs["Key"] == "source":
            delete_started.set()
            await release_delete.wait()
            raise RuntimeError("source delete failed after cancellation")
        if version_id is None:
            pytest.fail("an unversioned destination must not be deleted during rollback")
        assert kwargs["VersionId"] == version_id
        return {}

    client.delete_object.side_effect = delete_object
    rename = asyncio.create_task(_rename_with_size(monkeypatch, client, size))
    await delete_started.wait()

    rename.cancel()
    release_delete.set()
    with pytest.raises(asyncio.CancelledError) as exc_info:
        await rename

    assert isinstance(exc_info.value.__cause__, RuntimeError)
    assert any(
        "source delete failed after cancellation" in note for note in exc_info.value.__notes__
    )
    if version_id is None:
        assert any("manual cleanup required" in note for note in exc_info.value.__notes__)
        assert client.delete_object.await_count == 1
    else:
        cleanup = client.delete_object.await_args_list[-1].kwargs
        assert cleanup == {"Bucket": "bucket", "Key": "destination", "VersionId": version_id}


async def test_delete_fails_closed_when_revision_has_version_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _CopyClient()
    client.head_object.side_effect = None
    client.head_object.return_value = {
        "ETag": '"same-content"',
        "VersionId": "version-7",
        "ContentLength": 4,
        "LastModified": datetime(2026, 8, 3, tzinfo=UTC),
    }
    fs = S3FS(session=MagicMock(), bucket="bucket")

    @asynccontextmanager
    async def client_context() -> AsyncIterator[_CopyClient]:
        yield client

    monkeypatch.setattr(fs, "_client", client_context)
    observed = await fs.stat(PathRef.from_posix("/source"))
    with pytest.raises(ProviderError, match="versioned S3 object"):
        await fs.delete(PathRef.from_posix("/source"), expected_etag=observed.etag)

    client.delete_object.assert_not_awaited()


async def test_delete_fallback_conditions_on_etag_size_and_modified_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _CopyClient()
    client.head_object.side_effect = None
    modified = datetime(2026, 8, 3, tzinfo=UTC)
    client.head_object.return_value = {
        "ETag": '"same-content"',
        "ContentLength": 4,
        "LastModified": modified,
    }
    fs = S3FS(session=MagicMock(), bucket="data--usw2-az1--x-s3")

    @asynccontextmanager
    async def client_context() -> AsyncIterator[_CopyClient]:
        yield client

    monkeypatch.setattr(fs, "_client", client_context)
    observed = await fs.stat(PathRef.from_posix("/source"))
    await fs.delete(PathRef.from_posix("/source"), expected_etag=observed.etag)

    client.delete_object.assert_awaited_once_with(
        Bucket="data--usw2-az1--x-s3",
        Key="source",
        IfMatch='"same-content"',
        IfMatchLastModifiedTime=modified,
        IfMatchSize=4,
    )


async def test_general_bucket_fallback_uses_supported_etag_condition(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _CopyClient()
    client.head_object.side_effect = None
    client.head_object.return_value = {
        "ETag": '"same-content"',
        "ContentLength": 4,
        "LastModified": datetime(2026, 8, 3, tzinfo=UTC),
    }
    fs = S3FS(session=MagicMock(), bucket="bucket")

    @asynccontextmanager
    async def client_context() -> AsyncIterator[_CopyClient]:
        yield client

    monkeypatch.setattr(fs, "_client", client_context)
    observed = await fs.stat(PathRef.from_posix("/source"))
    await fs.delete(PathRef.from_posix("/source"), expected_etag=observed.etag)

    client.delete_object.assert_awaited_once_with(
        Bucket="bucket", Key="source", IfMatch='"same-content"'
    )


@pytest.mark.parametrize("size", [5 * 1024**3, 5 * 1024**3 + 1])
async def test_rename_fails_closed_for_versioned_source(
    monkeypatch: pytest.MonkeyPatch,
    size: int,
) -> None:
    client = _CopyClient()
    revision = (
        's3:v1:{"etag":"source-etag","modified":null,'
        f'"size":{size},"version_id":"source-version"}}'
    )

    with pytest.raises(ProviderError, match="versioned S3 object"):
        await _rename_with_size(
            monkeypatch,
            client,
            size,
            revision=revision,
        )

    client.copy_object.assert_not_awaited()
    client.delete_object.assert_not_awaited()


async def test_cancellation_during_successful_source_delete_keeps_destination(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _CopyClient()
    delete_started = asyncio.Event()
    release_delete = asyncio.Event()

    async def delete_object(**kwargs: object) -> dict[str, object]:
        assert kwargs["Key"] == "source"
        delete_started.set()
        await release_delete.wait()
        return {}

    client.delete_object.side_effect = delete_object
    rename = asyncio.create_task(_rename_with_size(monkeypatch, client, 5 * 1024**3))
    await delete_started.wait()

    rename.cancel()
    release_delete.set()
    with pytest.raises(asyncio.CancelledError):
        await rename

    assert client.delete_object.await_count == 1


async def test_delete_empty_directory_conditions_the_marker_delete_on_its_etag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The marker delete must carry `IfMatch`, or a lost-update window opens.

    Between the emptiness probe and the delete, the marker can be recreated —
    e.g. by another client re-making the folder. The `IfMatch` on the observed
    ETag makes the delete refuse in that window. Dropping the `if marker_etag`
    branch survived the whole suite: no test inspected the DeleteObject
    request's kwargs.
    """
    fs = S3FS(session=MagicMock(), bucket="bucket")
    client = _CopyClient()
    client.list_objects_v2 = AsyncMock(
        return_value={"Contents": [{"Key": "empty/", "ETag": '"marker-etag"'}]}
    )

    @asynccontextmanager
    async def client_context() -> AsyncIterator[_CopyClient]:
        yield client

    monkeypatch.setattr(fs, "_client", client_context)

    await fs.delete_empty_directory(PathRef.from_posix("/empty"))

    client.delete_object.assert_awaited_once_with(
        Bucket="bucket", Key="empty/", IfMatch='"marker-etag"'
    )


async def test_cross_bucket_rename_refuses_before_opening_mutation_client(monkeypatch):
    session = MagicMock()
    fs = S3FS(session=session, bucket=None)
    source = PathRef(("first-bucket", "source"))
    destination = PathRef(("second-bucket", "destination"))

    async def stat(path):
        if path == source:
            return FileEntry(
                name="source", kind=EntryKind.FILE, size=1, modified=None, etag="source-etag"
            )
        raise NotFoundError(path.as_posix())

    monkeypatch.setattr(fs, "stat", stat)
    with pytest.raises(ProviderError, match="cross-bucket rename"):
        await fs.rename(source, destination)
    session.client.assert_not_called()


class _RetriedCompletionClient(_CopyClient):
    """A multipart copy whose CompleteMultipartUpload comes back as an error after a retry.

    ``other_object`` makes the destination someone else's object instead of the one the
    completed parts produce.
    """

    def __init__(self, *, code: str, retries: int, other_object: bool = False) -> None:
        self._other_object = other_object
        super().__init__()
        self.upload_part_copy = AsyncMock(
            side_effect=lambda **kwargs: {
                "CopyPartResult": {
                    "ETag": f'"{hashlib.md5(str(kwargs["PartNumber"]).encode()).hexdigest()}"'
                }
            }
        )
        self.complete_multipart_upload = AsyncMock(
            side_effect=ClientError(
                {
                    "Error": {"Code": code, "Message": "fixture"},
                    "ResponseMetadata": {"RetryAttempts": retries},
                },
                "CompleteMultipartUpload",
            )
        )

    @property
    def destination_etag(self) -> str:
        if self._other_object:
            return '"someone-else-2"'
        digests = b"".join(
            bytes.fromhex(self._part_etag(call.kwargs["PartNumber"]))
            for call in self.upload_part_copy.await_args_list
        )
        return f'"{hashlib.md5(digests).hexdigest()}-{len(self.upload_part_copy.await_args_list)}"'

    @destination_etag.setter
    def destination_etag(self, _value: str) -> None:
        return

    @staticmethod
    def _part_etag(part_number: int) -> str:
        return hashlib.md5(str(part_number).encode()).hexdigest()


@pytest.mark.parametrize("code", ["PreconditionFailed", "NoSuchUpload"])
async def test_multipart_rename_whose_completion_response_was_lost_succeeds(
    monkeypatch: pytest.MonkeyPatch, code: str
) -> None:
    """A retried completion found its own earlier success and the rename reported a failure.

    The destination already holds the object these parts produce, so the rename finishes
    and deletes the source.
    """
    client = _RetriedCompletionClient(code=code, retries=1)

    await _rename_with_size(monkeypatch, client, 5 * 1024**3 + 1)

    client.abort_multipart_upload.assert_not_awaited()
    client.delete_object.assert_awaited_once_with(
        Bucket="bucket", Key="source", IfMatch='"source-etag"'
    )


@pytest.mark.parametrize(
    ("retries", "other_object"),
    [(0, False), (1, True)],
    ids=["first-attempt-refusal", "another-writers-object"],
)
async def test_multipart_rename_completion_refusal_still_conflicts(
    monkeypatch: pytest.MonkeyPatch, retries: int, other_object: bool
) -> None:
    client = _RetriedCompletionClient(
        code="PreconditionFailed", retries=retries, other_object=other_object
    )

    with pytest.raises(ConflictError):
        await _rename_with_size(monkeypatch, client, 5 * 1024**3 + 1)

    client.abort_multipart_upload.assert_awaited_once()
    client.delete_object.assert_not_awaited()
