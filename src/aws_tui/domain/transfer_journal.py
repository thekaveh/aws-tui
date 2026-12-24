"""Active transfer journal, durable terminal summaries and explicit recovery.

Each transfer owns one append-only JSONL file at
``<cache-dir>/transfers/<id>.jsonl``. The journal records:

- a ``begin`` line with source/destination URIs, total size and, for a
  copy, move or delete with verified connections, a safe descriptor,
- optional ``attempted`` and ``destination`` lines written before provider
  mutation,
- a ``backup`` line before an overwrite moves the original destination aside,
  with the host paths and the writer's process id, and a ``backup_checked``
  line once a later start has dealt with it (see ``domain.overwrite_recovery``),
- a terminal ``finished`` or ``aborted`` marker; current terminal operations
  purge the file immediately after the durable summary is saved, unless an
  overwrite backup it recorded is still on disk.

Startup loads durable summaries and scans current-schema interrupted journals in
a background worker, surfacing them as outcome-unknown in Recovery. Legacy
diagnostic streams, including any multipart ``upload_id`` or ``part`` lines an
older version wrote, are excluded from History and Recovery. Automatic replay
and multipart resume are unsupported.

The journal is intentionally sync-only. Call disk operations in owned workers;
await begin/attempt durability before provider mutation, and terminal durability
before settling a batch. New safe descriptors support explicit recovery without
exposing legacy diagnostics in history summaries.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import secrets
import threading
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TextIO

from aws_tui.domain.transfer_history import (
    MAX_METADATA_BYTES,
    FailureReason,
    HistoryStatus,
    TransferHistoryDescriptor,
    TransferHistoryRecord,
    TransferHistoryStore,
    descriptor_from_json,
    descriptor_to_json,
    ensure_private_directory,
    open_regular_metadata,
    parse_metadata_json,
    read_metadata,
)
from aws_tui.fsync import fsync_directory as _fsync_directory


def _default_journal_dir() -> Path:
    # Pure-domain fallback: cross-platform cache resolution belongs to the
    # ``infra`` layer (``aws_tui.infra.paths.cache_home``). The composition
    # root passes ``base_dir`` explicitly so this default is only hit in
    # tests / direct-construction scenarios. Keeping ``Path.home()`` here
    # preserves the layer boundary (domain → infra is technically allowed
    # but cleaner to avoid for a fallback constant like this).
    return Path.home() / ".cache" / "aws-tui" / "transfers"


def _ensure_private_dir(path: Path) -> None:
    ensure_private_directory(path)


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


@dataclass(frozen=True, slots=True)
class InterruptedBackup:
    """An overwrite backup that a transfer recorded and no start has dealt with yet."""

    transfer_id: str
    destination: Path
    backup: Path
    stage: Path | None
    pid: int


class TransferJournal:
    """Append-only JSONL journal for interrupted-transfer recovery."""

    def __init__(
        self, *, base_dir: Path | None = None, history_store: TransferHistoryStore | None = None
    ) -> None:
        self._dir = base_dir if base_dir is not None else _default_journal_dir()
        # 0o700: transfer journals embed S3 source/destination URIs that
        # shouldn't be readable by other local users on shared systems.
        # Match ConfigStore.save's defense-in-depth.
        _ensure_private_dir(self._dir)
        self.history_store = (
            history_store
            if history_store is not None
            else TransferHistoryStore(self._dir / "history")
        )
        self._lock = threading.RLock()

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def begin(
        self,
        *,
        source_uri: str,
        destination_uri: str,
        bytes_total: int | None = None,
        descriptor: TransferHistoryDescriptor | None = None,
    ) -> str:
        """Allocate a transfer id, write the ``begin`` line, return the id."""
        if descriptor is not None:
            descriptor = descriptor_from_json(descriptor_to_json(descriptor))
            if (
                source_uri != descriptor.source_uri
                or destination_uri != (descriptor.destination_uri or "")
                or bytes_total != descriptor.bytes_total
            ):
                raise ValueError("diagnostic begin fields must match safe descriptor")
        transfer_id = secrets.token_hex(8)  # 16 hex chars
        self._append(
            transfer_id,
            {
                "kind": "begin",
                "transfer_id": transfer_id,
                "source_uri": source_uri,
                "destination_uri": destination_uri,
                "bytes_total": bytes_total,
                "ts": _now_iso(),
                **(
                    {"descriptor": descriptor_to_json(descriptor)} if descriptor is not None else {}
                ),
            },
        )
        return transfer_id

    def mark_finished(self, transfer_id: str) -> None:
        safe = self._safe_state(self._path_for(transfer_id))
        if safe is not None:
            self.mark_terminal(transfer_id, status="completed", bytes_total=safe.bytes_total)
            return
        self._append(transfer_id, {"kind": "finished", "ts": _now_iso()})
        self._purge_settled(transfer_id)

    def mark_aborted(self, transfer_id: str) -> None:
        safe = self._safe_state(self._path_for(transfer_id))
        if safe is not None:
            self.mark_terminal(transfer_id, status="cancelled", bytes_total=safe.bytes_total)
            return
        self._append(transfer_id, {"kind": "aborted", "ts": _now_iso()})
        self._purge_settled(transfer_id)

    def purge(self, transfer_id: str) -> None:
        """Remove the journal file for a transfer. Safe to call on missing."""
        target = self._path_for(transfer_id)
        if target.is_symlink():
            return
        target.unlink(missing_ok=True)

    def mark_attempted(self, transfer_id: str) -> None:
        """Durably write before any provider mutation; callers await worker completion."""
        with self._lock:
            if self._safe_state(self._path_for(transfer_id)) is None:
                raise ValueError("attempt requires a validated current descriptor")
            self._append(transfer_id, {"kind": "attempted", "ts": _now_iso()})

    def mark_destination(self, transfer_id: str, *, destination_uri: str) -> None:
        """Durably bind a resolved publication destination before mutation."""
        with self._lock:
            safe = self._safe_state(self._path_for(transfer_id))
            if safe is None or safe.operation == "delete":
                raise ValueError("destination intent requires a validated copy or move")
            # Reuse current-schema path validation without changing endpoint identity.
            replace(safe, destination_uri=destination_uri)
            intent = {"kind": "destination", "destination_uri": destination_uri, "ts": _now_iso()}
            existing = read_metadata(self._path_for(transfer_id)).encode("utf-8")
            encoded = json.dumps(intent, separators=(",", ":")).encode("utf-8") + b"\n"
            if len(existing) + len(encoded) > MAX_METADATA_BYTES:
                raise ValueError("destination intent exceeds metadata size limit")
            self._append(transfer_id, intent)

    def mark_backup(
        self,
        transfer_id: str,
        *,
        destination: str,
        backup: str,
        stage: str | None = None,
    ) -> None:
        """Durably record an overwrite's host paths before the original is moved aside.

        Works for every journal, with or without a safe descriptor: the backup is the
        user's original either way.
        """
        with self._lock:
            self._append_within_bound(
                transfer_id,
                {
                    "kind": "backup",
                    "destination": destination,
                    "backup": backup,
                    "stage": stage,
                    "pid": os.getpid(),
                    "ts": _now_iso(),
                },
                "backup record exceeds metadata size limit",
            )

    def mark_backup_checked(self, transfer_id: str, *, backup: str, outcome: str) -> None:
        """Record that a start dealt with ``backup``, so a later start leaves it alone.

        A settled journal kept only for its backup is purged once no backup in it is
        left unchecked: nothing else would ever remove it.
        """
        with self._lock:
            self._append_within_bound(
                transfer_id,
                {"kind": "backup_checked", "backup": backup, "outcome": outcome, "ts": _now_iso()},
                "backup outcome exceeds metadata size limit",
            )
            path = self._path_for(transfer_id)
            if self._is_settled(path) and not self._backups_in(path):
                self.purge(transfer_id)

    def interrupted_backups(self) -> tuple[InterruptedBackup, ...]:
        """Return recorded overwrite backups that no start has dealt with yet.

        A line that cannot be read is skipped on its own, so a torn final line does not
        hide a backup recorded before it.
        """
        with self._lock:
            found: list[InterruptedBackup] = []
            for path in sorted(self._dir.glob("*.jsonl")):
                found.extend(self._backups_in(path))
            return tuple(found)

    def mark_terminal(
        self,
        transfer_id: str,
        *,
        status: HistoryStatus,
        bytes_done: int = 0,
        bytes_total: int | None = None,
        failure_reason: FailureReason | None = None,
    ) -> None:
        """Persist terminal summary before diagnostic append/purge.

        None means an unknown observed total; zero is preserved. A confirmed
        failed/cancelled status does not establish whether bytes were published.
        """
        with self._lock:
            safe = self._safe_state(self._path_for(transfer_id))
            if safe is None or status == "outcome_unknown":
                raise ValueError(
                    "terminal recording requires a current descriptor and terminal status"
                )
            # A wall clock that stepped back since the last record must not make
            # the terminal record precede it; record validation would refuse it.
            now = max(datetime.now(UTC), safe.updated_at)
            publication = safe.publication
            if status == "completed":
                publication = "confirmed_terminal"
            if failure_reason is None:
                if status == "failed":
                    failure_reason = "provider_error"
                elif status == "cancelled":
                    failure_reason = "cancelled"
            record = TransferHistoryRecord(
                id=safe.id,
                operation=safe.operation,
                source_connection=safe.source_connection,
                destination_connection=safe.destination_connection,
                source_uri=safe.source_uri,
                destination_uri=safe.destination_uri,
                started_at=safe.started_at,
                updated_at=now,
                finished_at=now,
                bytes_done=bytes_done,
                bytes_total=bytes_total,
                status=status,
                publication=publication,
                failure_reason=failure_reason,
            )
            self.history_store.save(record)
            self._append(
                transfer_id,
                {
                    "kind": "finished" if status in {"completed", "skipped"} else "aborted",
                    "ts": now.isoformat(),
                },
            )
            self._purge_settled(transfer_id)

    def load_history(self) -> tuple[TransferHistoryRecord, ...]:
        """Merge summaries and validated interruptions; summaries win duplicate ids."""
        with self._lock:
            records = {record.id: record for record in self.history_store.load()}
            for path in self._dir.glob("*.jsonl"):
                if path.stem in records:
                    continue
                record = self._safe_state(path)
                if record is not None:
                    records[record.id] = record
            return tuple(sorted(records.values(), key=lambda r: (r.updated_at, r.id), reverse=True))

    def clear_history(
        self,
        *,
        exclude_ids: frozenset[str] = frozenset(),
        exclude_interrupted: bool = False,
    ) -> None:
        """Clear validated owned metadata only, preserving reserved operations.

        A journal that still records an overwrite backup no start has dealt
        with is kept: it is the pointer a later start uses to restore the
        original file.
        """
        with self._lock:
            self.history_store.clear(exclude_ids=exclude_ids)
            if not exclude_interrupted:
                for path in self._dir.glob("*.jsonl"):
                    if path.stem in exclude_ids or self._backups_in(path):
                        continue
                    record = self._safe_state(path)
                    if record is not None and self._safe_state(path) == record:
                        self.purge(record.id)
            _fsync_directory(self._dir)

    def _safe_state(self, path: Path) -> TransferHistoryRecord | None:
        try:
            self._path_for(path.stem)
            raw = read_metadata(path)
            if not raw.endswith("\n"):
                return None
            lines = [parse_metadata_json(line) for line in raw.splitlines() if line.strip()]
            if not lines or not all(isinstance(line, dict) for line in lines):
                return None
            begin = lines[0]
            if begin.get("kind") != "begin" or begin.get("transfer_id") != path.stem:
                return None
            descriptor = descriptor_from_json(begin.get("descriptor"))
            if (
                begin.get("source_uri") != descriptor.source_uri
                or begin.get("destination_uri") != (descriptor.destination_uri or "")
                or begin.get("bytes_total") != descriptor.bytes_total
            ):
                return None
            started = datetime.fromisoformat(begin["ts"])
            updated = started
            attempted = False
            destination_uri = descriptor.destination_uri
            for line in lines[1:]:
                timestamp = datetime.fromisoformat(line["ts"])
                # A wall clock that steps back is ordinary; only a different zone is corruption.
                if timestamp.utcoffset() != started.utcoffset():
                    return None
                # A wall clock that steps back keeps the latest stamp, never an earlier one.
                updated = max(updated, timestamp)
                if line.get("kind") == "attempted":
                    attempted = True
                elif line.get("kind") == "destination":
                    if descriptor.operation == "delete":
                        return None
                    destination_uri = replace(
                        descriptor, destination_uri=line["destination_uri"]
                    ).destination_uri
                elif line.get("kind") in {"backup", "backup_checked"}:
                    # Overwrite recovery data; it changes nothing in the summary.
                    continue
                elif line.get("kind") in {"finished", "aborted"} or line.get("kind") != "part":
                    return None
            return TransferHistoryRecord(
                id=path.stem,
                operation=descriptor.operation,
                source_connection=descriptor.source_connection,
                destination_connection=descriptor.destination_connection,
                source_uri=descriptor.source_uri,
                destination_uri=destination_uri,
                started_at=started,
                updated_at=updated,
                finished_at=None,
                bytes_done=0,
                bytes_total=descriptor.bytes_total,
                status="outcome_unknown",
                publication="possibly_published" if attempted else "never_attempted",
                failure_reason="interrupted",
            )
        except (OSError, ValueError, TypeError, KeyError, UnicodeError, RecursionError):
            return None

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _purge_settled(self, transfer_id: str) -> None:
        """Purge a terminal journal unless an overwrite backup it recorded is still on disk.

        An overwrite that failed and could not put the original back leaves the original only
        in its backup, and this journal is the only record of it: a later start needs the
        record to restore it. A finished overwrite removed its backup, so its journal goes.
        """
        backups = self._backups_in(self._path_for(transfer_id))
        if not any(os.path.lexists(backup.backup) for backup in backups):
            self.purge(transfer_id)

    def _is_settled(self, path: Path) -> bool:
        """Whether the journal records that its transfer finished or was aborted."""
        try:
            raw = read_metadata(path)
        except (OSError, ValueError, UnicodeError):
            return False
        for text in raw.splitlines():
            try:
                line = parse_metadata_json(text)
            except (ValueError, TypeError, RecursionError):
                continue
            if isinstance(line, dict) and line.get("kind") in {"finished", "aborted"}:
                return True
        return False

    def _backups_in(self, path: Path) -> list[InterruptedBackup]:
        try:
            self._path_for(path.stem)
            raw = read_metadata(path)
        except (OSError, ValueError, UnicodeError):
            return []
        recorded: dict[str, InterruptedBackup] = {}
        for text in raw.splitlines():
            try:
                line = parse_metadata_json(text)
            except (ValueError, TypeError, RecursionError):
                continue
            if not isinstance(line, dict):
                continue
            if line.get("kind") == "backup":
                backup = _backup_from_line(path.stem, line)
                if backup is not None:
                    recorded[str(backup.backup)] = backup
            elif line.get("kind") == "backup_checked" and isinstance(line.get("backup"), str):
                recorded.pop(line["backup"], None)
        return list(recorded.values())

    def _append_within_bound(self, transfer_id: str, record: dict[str, Any], message: str) -> None:
        existing = read_metadata(self._path_for(transfer_id)).encode("utf-8")
        encoded = json.dumps(record, separators=(",", ":")).encode("utf-8") + b"\n"
        if len(existing) + len(encoded) > MAX_METADATA_BYTES:
            raise ValueError(message)
        self._append(transfer_id, record)

    def _path_for(self, transfer_id: str) -> Path:
        if re.fullmatch(r"[0-9a-f]{16}", transfer_id) is None:
            raise ValueError("transfer_id must be exactly 16 lowercase hexadecimal characters")
        return self._dir / f"{transfer_id}.jsonl"

    def _append(self, transfer_id: str, record: dict[str, Any]) -> None:
        path = self._path_for(transfer_id)
        _ensure_private_dir(self._dir)
        if path.is_symlink():
            raise ValueError("refusing symlink journal")
        line = json.dumps(record, separators=(",", ":"))
        # A directory fsync makes the file's ENTRY durable, which only changes
        # when the file is created. Doing it on every append doubled the sync
        # cost of a batch: pre-registering the 1,000-entry cap performed ~2,000
        # fsyncs synchronously on the event loop before the first byte moved
        # (measured: 400 for 200 entries). The per-file fsync in
        # `_write_journal_line` still makes the CONTENT durable on every record.
        created = not path.exists()
        fd = _private_append_opener(str(path), os.O_APPEND | os.O_WRONLY)
        try:
            fh = os.fdopen(fd, "a", encoding="utf-8")
        except BaseException:
            with contextlib.suppress(OSError):
                os.close(fd)
            raise
        with fh:
            _write_journal_line(fh, line)
        if created:
            _fsync_directory(path.parent)


def _backup_from_line(transfer_id: str, line: dict[str, Any]) -> InterruptedBackup | None:
    destination, backup, stage, pid = (
        line.get("destination"),
        line.get("backup"),
        line.get("stage"),
        line.get("pid"),
    )
    if (
        not isinstance(destination, str)
        or not isinstance(backup, str)
        or not (stage is None or isinstance(stage, str))
        or type(pid) is not int
    ):
        return None
    return InterruptedBackup(
        transfer_id,
        Path(destination),
        Path(backup),
        None if stage is None else Path(stage),
        pid,
    )


def _private_append_opener(path: str, flags: int) -> int:
    return open_regular_metadata(Path(path), flags=flags | os.O_APPEND | os.O_WRONLY, create=True)


def _write_journal_line(fh: TextIO, line: str) -> None:
    if os.name == "posix":
        os.fchmod(fh.fileno(), 0o600)
    fh.write(line + "\n")
    # A normal close flushes stdio buffers but does not force filesystem
    # journal or metadata updates to disk. Make each diagnostic append durable
    # across power loss; the syscall cost is negligible beside transfer I/O.
    fh.flush()
    os.fsync(fh.fileno())


__all__ = ["InterruptedBackup", "TransferJournal"]
