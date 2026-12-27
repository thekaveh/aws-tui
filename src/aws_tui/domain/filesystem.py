"""Norton-Commander unifier — provider-agnostic filesystem abstraction.

This module defines the :class:`FileSystemProvider` Protocol that the
LocalFS, S3FS, and any future provider must satisfy. Concrete providers
live alongside it (``local_fs.py``, ``s3_fs.py``). The cross-provider
streamer in ``cross_fs.py`` consumes the Protocol from both sides so it
works symmetrically across any pair (local↔local, local↔s3, s3↔s3).

Path semantics (``PathRef``):
- Always forward-slash separated, even on Windows hosts (consumers can
  convert to native via :meth:`PathRef.as_posix`).
- Immutable: methods like :meth:`join` and :meth:`parent` return new
  values; never mutate.
- Empty tuple ``()`` is the root; ``is_root`` returns True for it.

Error taxonomy (per spec §7.2): provider-side failures all surface as
:class:`ProviderError` subclasses so VMs and UIs above can pattern-match
without leaking AWS/OS specifics.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Protocol, runtime_checkable

if TYPE_CHECKING:
    from aws_tui.domain.preview_limits import PreviewBudget


class EntryKind(StrEnum):
    FILE = "file"
    DIRECTORY = "directory"
    SYMLINK = "symlink"


@dataclass(frozen=True, slots=True)
class FileEntry:
    """One entry in a directory listing or a stat result.

    ``size`` is ``None`` for directories. ``etag`` is an opaque provider
    revision token when available; callers may use it for conditional mutation.
    """

    name: str
    kind: EntryKind
    size: int | None
    modified: datetime | None
    etag: str | None = None


@dataclass(frozen=True, slots=True)
class PathRef:
    """An immutable, provider-agnostic path.

    Stored as a tuple of segments. The empty tuple denotes the root.
    Always renders with forward slashes.
    """

    segments: tuple[str, ...] = ()

    @property
    def is_root(self) -> bool:
        return len(self.segments) == 0

    def join(self, *parts: str) -> PathRef:
        """Append one or more path components, splitting on '/' if present."""
        extra: list[str] = []
        for part in parts:
            for seg in part.split("/"):
                if seg:
                    extra.append(seg)
        return PathRef(self.segments + tuple(extra))

    def parent(self) -> PathRef:
        if self.is_root:
            return self
        return PathRef(self.segments[:-1])

    @property
    def name(self) -> str:
        """The last segment, or empty string at the root."""
        return self.segments[-1] if self.segments else ""

    def with_name(self, new_name: str) -> PathRef:
        """Return a sibling PathRef with the last segment replaced."""
        if self.is_root:
            return PathRef((new_name,)) if new_name else self
        return PathRef((*self.segments[:-1], new_name))

    def as_posix(self) -> str:
        if self.is_root:
            return "/"
        return "/" + "/".join(self.segments)

    @classmethod
    def from_posix(cls, posix: str) -> PathRef:
        """Parse a posix-style path. Leading/trailing slashes are stripped."""
        segs = tuple(seg for seg in posix.split("/") if seg)
        return cls(segs)

    def __str__(self) -> str:
        return self.as_posix()


@dataclass(frozen=True, slots=True)
class TransferProgress:
    """One progress tick reported by a provider during a transfer."""

    bytes_transferred: int
    bytes_total: int | None


ProgressCallback = Callable[[TransferProgress], None]


@runtime_checkable
class FileSystemProvider(Protocol):
    """Async filesystem operations every provider must implement.

    All methods are coroutines. Implementations must map underlying
    errors (OSError, botocore ClientError, etc.) to :class:`ProviderError`
    subclasses so callers can handle them uniformly.
    """

    async def list(self, path: PathRef) -> list[FileEntry]: ...

    async def stat(self, path: PathRef) -> FileEntry: ...

    async def mkdir(self, path: PathRef) -> None:
        """Create a directory (or no-op marker for object stores)."""
        ...

    async def delete(self, path: PathRef, *, expected_etag: str | None = None) -> None:
        """Delete a path, optionally only if its revision is unchanged."""
        ...

    async def delete_empty_directory(
        self, path: PathRef, *, expected_etag: str | None = None
    ) -> None:
        """Delete an empty directory, optionally guarding its entry identity.

        A supplied revision must identify the same directory despite metadata
        changes caused by removing its children. Providers without a directory
        identity guarantee must reject conditional removal.
        """
        ...

    async def rename(self, src: PathRef, dst: PathRef) -> None:
        """Rename within the same provider. May be implemented as copy+delete."""
        ...

    async def read_stream(
        self, path: PathRef, *, chunk_size: int = 8 * 1024 * 1024
    ) -> AsyncIterator[bytes]:
        """Open ``path`` for reading and yield chunks of at most ``chunk_size`` bytes.

        Implementations typically return an ``async def`` generator, so
        callers ``await`` the method to acquire the iterator and then
        consume it with ``async for``.
        """
        ...

    async def write_stream(
        self,
        path: PathRef,
        source: AsyncIterator[bytes],
        *,
        total_size: int | None = None,
        progress: ProgressCallback | None = None,
        overwrite: bool = True,
        stage_claim: Callable[[str], None] | None = None,
    ) -> None:
        """Consume ``source`` and write to ``path``.

        When ``overwrite`` is false, creation must be conditional and raise
        :class:`ConflictError` if the destination already exists.
        When requested, ``stage_claim`` receives writer-owned opaque identity
        before partial data can remain, then the completed revision. A provider
        that cannot supply this ownership must reject the request before writing.
        The callback may run on the I/O worker thread and must not access UI state.
        """
        ...


@runtime_checkable
class PosixFileModeProvider(Protocol):
    """Provider capability: files that carry POSIX permission bits a copy can keep.

    ``posix_file_mode`` returns a regular file's mode masked to ``0o777`` (set-id and
    sticky bits dropped), or ``None`` where the platform has no POSIX modes. When the
    source and the destination both have this capability, a copy passes the mode to the
    destination's ``write_stream`` as ``file_mode``. The new file is created with it, so
    the umask applies as ``cp`` applies it. A provider without this capability keeps its
    default mode.
    """

    async def posix_file_mode(self, path: PathRef) -> int | None:
        """Return the file's permission bits masked to ``0o777``, or ``None``."""
        ...


@runtime_checkable
class DirectoryNavigationVerifier(Protocol):
    """Providers whose successful empty listing does not prove a directory exists."""

    async def verify_directory(self, path: PathRef) -> None:
        """Raise ProviderError if the exact directory destination cannot be verified."""
        ...


@dataclass(frozen=True, slots=True)
class BrowseListing:
    """A display listing. ``omitted_prefixes`` holds at most 10 literal provider prefixes."""

    entries: tuple[FileEntry, ...]
    omitted_prefixes: tuple[str, ...] = ()
    omitted_count: int = 0


@runtime_checkable
class BrowseListingProvider(Protocol):
    """Providers whose display listing can omit entries that ``list()`` must refuse."""

    async def list_for_browse(self, path: PathRef) -> BrowseListing: ...


@runtime_checkable
class AtomicNoReplacePublisher(Protocol):
    """Provider capability for atomic publication of a staged entry."""

    def supports_atomic_publish(self, kind: EntryKind) -> bool:
        """Return whether ``kind`` can be published with the required guarantees."""
        ...

    async def capture_stage_revision(self, path: PathRef) -> str:
        """Return an opaque ownership revision for a completed file stage."""
        ...

    async def atomic_publish_no_replace(
        self,
        staged: PathRef,
        destination: PathRef,
        *,
        expected_source_revision: str,
    ) -> str:
        """Atomically move ``staged`` to an absent ``destination``.

        The destination must be claimed without replacing any entry that appears
        concurrently, and the staged source must still match its opaque expected
        revision. On :class:`ConflictError`, neither a replaced stage nor a
        concurrent destination may be mutated. The returned revision identifies
        the published destination.
        """
        ...


@dataclass(frozen=True, slots=True)
class StageManifestEntry:
    """One provider-opaque revision in a staged directory tree."""

    relative_path: PathRef
    kind: EntryKind
    revision: str


@runtime_checkable
class AtomicDirectoryPublisher(Protocol):
    """Provider capability for manifest-conditioned directory publication."""

    async def atomic_publish_directory_no_replace(
        self,
        staged: PathRef,
        destination: PathRef,
        *,
        expected_manifest: tuple[StageManifestEntry, ...],
    ) -> str:
        """Publish only when the complete staged tree matches ``expected_manifest``."""
        ...


@runtime_checkable
class ExclusiveDirectoryClaimer(Protocol):
    """Provider capability for claiming one exact directory path exclusively."""

    async def claim_directory(self, path: PathRef, *, private: bool = True) -> str:
        """Create only ``path`` and return its opaque ownership revision.

        ``private`` creates it owner-only. A folder that is published gets
        ``private=False``: the mode of a new folder, set at creation.
        """
        ...


@runtime_checkable
class DirectoryRevisionCapturer(Protocol):
    """Capture a directory revision conditioned on its original entry identity."""

    async def capture_directory_revision(self, path: PathRef, revision: str) -> str:
        """Return the same observed revision whose identity was verified.

        Child creation/removal may change metadata. A replacement directory must
        fail; a separate validation followed by another lookup is insufficient.
        """
        ...


@runtime_checkable
class MoveNamespaceResolver(Protocol):
    """Resolve move locations without treating endpoint aliases as disjoint stores."""

    def canonical_move_path(self, path: PathRef) -> tuple[str | None, PathRef] | None:
        """Return a trusted namespace ID and literal resource path, without I/O.

        An unknown ID cannot prove separation from another namespace. Different
        nonempty IDs assert independently verified disjoint stores, never URL,
        DNS or credential identity. The resource path includes container names
        such as the S3 bucket. None denotes a virtual root with no one location.
        """
        ...


@runtime_checkable
class MoveRevisionPreflight(Protocol):
    """Provider hook for validating an opaque source revision before a move."""

    async def preflight_move_revision(self, path: PathRef, revision: str | None) -> None:
        """Reject revisions that cannot later be deleted conditionally."""
        ...


# ---------------------------------------------------------------------------
# Error taxonomy
# ---------------------------------------------------------------------------


class ProviderError(Exception):
    """Base class for all provider-surfaced errors. Per spec §7.2."""


@dataclass(frozen=True, slots=True)
class ReadSnapshot:
    """Size and opaque source identity captured at preview open."""

    size: int
    revision: str


class PreviewReadSession(Protocol):
    snapshot: ReadSnapshot

    async def read_range(self, offset: int, length: int) -> bytes: ...
    async def validate(self) -> None: ...
    async def aclose(self) -> None: ...


@runtime_checkable
class BoundedPreviewProvider(Protocol):
    async def open_preview(self, path: PathRef, *, budget: PreviewBudget) -> PreviewReadSession: ...


class PreviewSourceChangedError(ProviderError):
    """The captured preview source is no longer current."""


class NotFoundError(ProviderError):
    """The requested path does not exist."""


class PermissionDeniedError(ProviderError):
    """Caller is not authorized to perform the operation."""


class ConflictError(ProviderError):
    """The destination already exists (or another invariant clash)."""


class UnsupportedSourceError(ConflictError):
    """The *source* entry is not a regular file this app will copy.

    A subclass of :class:`ConflictError` so every existing handler keeps
    reporting it unchanged, but distinguishable so that destination-collision
    retry loops do not mistake a permanent source refusal for a name clash.
    ``CrossFilesystemCopier._copy_file_atomically`` did exactly that: copying a
    symlink with ``ConflictResolution.RENAME`` burned all 1000 rename attempts
    on an error no new destination name could fix, then reported "no available
    destination name" instead of "refusing symlink".
    """


class ProviderUnreachableError(ProviderError):
    """The underlying service is unreachable (network, endpoint, DNS)."""


class AuthRequiredError(ProviderError):
    """No usable credentials / expired SSO. UI should suggest
    ``aws sso login --profile X`` or ``$AWS_PROFILE`` setup."""


class ThrottledError(ProviderError):
    """Service throttled (boto ``ThrottlingException``). Callers
    should back off exponentially; user-facing toast is INFO-level."""


class ValidationError(ProviderError):
    """Request failed validation (e.g. boto ``ValidationException``
    on ``StartJobRun``). The boto message is forwarded verbatim."""


__all__ = [
    "AtomicDirectoryPublisher",
    "AtomicNoReplacePublisher",
    "AuthRequiredError",
    "BoundedPreviewProvider",
    "ConflictError",
    "DirectoryRevisionCapturer",
    "EntryKind",
    "ExclusiveDirectoryClaimer",
    "FileEntry",
    "FileSystemProvider",
    "MoveNamespaceResolver",
    "MoveRevisionPreflight",
    "NotFoundError",
    "PathRef",
    "PermissionDeniedError",
    "PreviewReadSession",
    "PreviewSourceChangedError",
    "ProgressCallback",
    "ProviderError",
    "ProviderUnreachableError",
    "ReadSnapshot",
    "StageManifestEntry",
    "ThrottledError",
    "TransferProgress",
    "ValidationError",
]
