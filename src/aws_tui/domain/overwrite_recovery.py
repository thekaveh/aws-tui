"""Put back the original of a local overwrite that a killed process left aside.

An overwrite moves the original destination to a hidden ``.aws-tui-backup-<id>`` beside it,
publishes the new content from ``.aws-tui-stage-<id>/payload``, and then deletes the backup.
A process that dies between the two renames leaves the destination missing and the original
only in the backup. Before the first rename, the transfer journal records both host paths
and the writer's process id.

A later start applies the dead-owner rule of ``infra.staging``: it acts only when that
process has exited. Then it moves the backup back with a no-replace rename, and only when
the destination is missing. It never deletes and never replaces anything: a backup beside
an existing destination, and every stage folder, stay where they are for the user to
inspect. Each record is dealt with once, so deleting the destination later does not bring
an old version back. Windows is not covered, because the dead-owner probe is POSIX only.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from aws_tui.domain._operation_names import is_operation_name
from aws_tui.domain.filesystem import ProviderError
from aws_tui.domain.local_fs import restore_overwrite_backup
from aws_tui.domain.transfer_journal import InterruptedBackup, TransferJournal
from aws_tui.infra.staging import owner_has_exited

Outcome = Literal["restored", "kept", "gone", "refused", "failed"]


@dataclass(frozen=True, slots=True)
class BackupOutcome:
    """What a start did with one recorded backup; ``failed`` is tried again next start."""

    transfer_id: str
    destination: Path
    backup: Path
    stage: Path | None
    outcome: Outcome
    detail: str = ""


def restore_interrupted_overwrites(journal: TransferJournal) -> tuple[BackupOutcome, ...]:
    """Deal with every recorded backup whose writing process has exited. Blocking disk work."""
    if os.name != "posix":
        return ()
    outcomes: list[BackupOutcome] = []
    for record in journal.interrupted_backups():
        if not owner_has_exited(record.pid):
            continue
        outcome, detail = _restore(record)
        if outcome != "failed":
            try:
                journal.mark_backup_checked(
                    record.transfer_id, backup=str(record.backup), outcome=outcome
                )
            except (OSError, ValueError) as exc:
                detail = f"the outcome could not be recorded: {exc}"
        outcomes.append(
            BackupOutcome(
                record.transfer_id,
                record.destination,
                record.backup,
                record.stage,
                outcome,
                detail,
            )
        )
    return tuple(outcomes)


def _restore(record: InterruptedBackup) -> tuple[Outcome, str]:
    # The journal is the user's own metadata, but it can move only an aws-tui backup to a
    # free name in the same folder.
    if record.backup.parent != record.destination.parent or not is_operation_name(
        record.backup.name, "backup"
    ):
        return "refused", "the record does not name an aws-tui backup beside its destination"
    try:
        return restore_overwrite_backup(record.backup, record.destination), ""
    except (OSError, ValueError, ProviderError) as exc:
        # ProviderError: this file system cannot move a folder back without risking a replace.
        return "failed", str(exc)


__all__ = ["BackupOutcome", "restore_interrupted_overwrites"]
