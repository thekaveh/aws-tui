"""A later start puts back the original of an overwrite that a killed process left aside."""

from __future__ import annotations

import errno
import os
import subprocess
import sys
from pathlib import Path
from typing import Literal

import pytest

from aws_tui.domain import local_fs, overwrite_recovery
from aws_tui.domain.cross_fs import ConflictResolution, CrossFsCopy, OverwriteBackup
from aws_tui.domain.filesystem import PathRef, ProviderError
from aws_tui.domain.overwrite_recovery import restore_interrupted_overwrites
from aws_tui.domain.transfer_history import TransferConnectionIdentity, TransferHistoryDescriptor
from aws_tui.domain.transfer_journal import TransferJournal

pytestmark = [
    pytest.mark.unit,
    pytest.mark.skipif(os.name != "posix", reason="owner liveness uses POSIX signals"),
]

REPO_ROOT = Path(__file__).resolve().parents[3]

BACKUP = ".aws-tui-backup-" + "0" * 32
STAGE = ".aws-tui-stage-" + "1" * 32


def _exited_pid() -> int:
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    return proc.pid


def _killed_overwrite(
    tmp_path: Path, *, pid: int, destination_present: bool = False
) -> tuple[TransferJournal, str, Path]:
    """Leave the disk and the journal as a process killed between the two renames would."""
    folder = tmp_path / "data"
    folder.mkdir()
    (folder / BACKUP).write_bytes(b"original")
    (folder / STAGE).mkdir()
    (folder / STAGE / "payload").write_bytes(b"new")
    if destination_present:
        (folder / "report.csv").write_bytes(b"new")
    journal = TransferJournal(base_dir=tmp_path / "journal")
    tid = journal.begin(source_uri="/source/report.csv", destination_uri=str(folder / "report.csv"))
    journal._append(
        tid,
        {
            "kind": "backup",
            "destination": str(folder / "report.csv"),
            "backup": str(folder / BACKUP),
            "stage": str(folder / STAGE),
            "pid": pid,
            "ts": "2026-12-21T00:00:00+00:00",
        },
    )
    return journal, tid, folder


def test_a_killed_overwrite_is_put_back_when_its_destination_is_missing(tmp_path: Path) -> None:
    """Run a real overwrite in a process that dies between moving the original aside and
    publishing the new file. The next start finds the original and puts it back.
    """
    source = tmp_path / "source"
    folder = tmp_path / "data"
    source.mkdir()
    folder.mkdir()
    (source / "report.csv").write_bytes(b"new")
    (folder / "report.csv").write_bytes(b"original")
    journal_dir = tmp_path / "journal"
    script = """
import asyncio, os, sys
from pathlib import Path
from aws_tui.domain import local_fs
from aws_tui.domain.cross_fs import ConflictResolution, CrossFsCopy
from aws_tui.domain.filesystem import PathRef
from aws_tui.domain.transfer_journal import TransferJournal

source, folder, journal_dir = (Path(arg) for arg in sys.argv[1:4])
journal = TransferJournal(base_dir=journal_dir)
tid = journal.begin(source_uri="/report.csv", destination_uri="/report.csv")
publish = local_fs._rooted_atomic_publish_no_replace

def die_before_the_new_file_is_published(root, src, dst, revision):
    if src.name == "payload":
        os._exit(9)
    return publish(root, src, dst, revision)

local_fs._rooted_atomic_publish_no_replace = die_before_the_new_file_is_published

async def record(backup):
    journal.mark_backup(
        tid,
        destination=str(backup.destination),
        backup=str(backup.backup),
        stage=None if backup.stage is None else str(backup.stage),
    )

asyncio.run(
    CrossFsCopy(
        source=local_fs.LocalFS(root=source),
        destination=local_fs.LocalFS(root=folder),
        before_backup=record,
    ).copy(
        PathRef.from_posix("/report.csv"),
        PathRef.from_posix("/report.csv"),
        on_conflict=ConflictResolution.OVERWRITE,
    )
)
raise SystemExit("the overwrite finished instead of dying")
"""
    child = subprocess.run(
        [sys.executable, "-c", script, str(source), str(folder), str(journal_dir)],
        capture_output=True,
        text=True,
        timeout=60,
        env=os.environ | {"PYTHONPATH": str(REPO_ROOT / "src")},
        check=False,
    )
    assert child.returncode == 9, child.stdout + child.stderr
    assert not (folder / "report.csv").exists(), "precondition: the original was moved aside"
    [backup] = [entry for entry in folder.iterdir() if entry.name.startswith(".aws-tui-backup-")]
    assert backup.read_bytes() == b"original"

    [outcome] = restore_interrupted_overwrites(TransferJournal(base_dir=journal_dir))

    assert outcome.outcome == "restored"
    assert (folder / "report.csv").read_bytes() == b"original"
    assert not backup.exists()
    [stage] = [entry for entry in folder.iterdir() if entry.name.startswith(".aws-tui-stage-")]
    assert outcome.stage == stage.resolve()
    assert restore_interrupted_overwrites(TransferJournal(base_dir=journal_dir)) == ()


def test_a_backup_beside_a_present_destination_is_kept(tmp_path: Path) -> None:
    """The destination may hold the new content or a later change; neither may be replaced,
    and the original in the backup may not be deleted."""
    journal, _tid, folder = _killed_overwrite(tmp_path, pid=_exited_pid(), destination_present=True)

    [outcome] = restore_interrupted_overwrites(journal)

    assert outcome.outcome == "kept"
    assert (folder / "report.csv").read_bytes() == b"new"
    assert (folder / BACKUP).read_bytes() == b"original"
    assert (folder / STAGE / "payload").read_bytes() == b"new"
    assert restore_interrupted_overwrites(journal) == ()


def test_a_backup_of_a_running_transfer_is_not_touched(tmp_path: Path) -> None:
    journal, _tid, folder = _killed_overwrite(tmp_path, pid=os.getpid())

    assert restore_interrupted_overwrites(journal) == ()

    assert not (folder / "report.csv").exists()
    assert (folder / BACKUP).read_bytes() == b"original"
    assert len(journal.interrupted_backups()) == 1


def test_a_restored_original_is_not_restored_again_after_the_user_deletes_it(
    tmp_path: Path,
) -> None:
    journal, _tid, folder = _killed_overwrite(tmp_path, pid=_exited_pid())
    [outcome] = restore_interrupted_overwrites(journal)
    assert outcome.outcome == "restored"
    (folder / "report.csv").unlink()
    (folder / BACKUP).write_bytes(b"a later file with the same name")

    assert restore_interrupted_overwrites(journal) == ()

    assert not (folder / "report.csv").exists()


def test_a_backup_that_is_already_gone_is_settled(tmp_path: Path) -> None:
    journal, _tid, folder = _killed_overwrite(tmp_path, pid=_exited_pid())
    (folder / BACKUP).unlink()

    [outcome] = restore_interrupted_overwrites(journal)

    assert outcome.outcome == "gone"
    assert not (folder / "report.csv").exists()
    assert restore_interrupted_overwrites(journal) == ()


@pytest.mark.parametrize(
    "backup",
    [
        "elsewhere/" + BACKUP,
        "data/not-a-backup",
        "data/.aws-tui-stage-" + "0" * 32,
        "data/.aws-tui-backup-short",
    ],
)
def test_a_record_that_names_no_backup_beside_its_destination_is_refused(
    tmp_path: Path, backup: str
) -> None:
    """A journal is user-writable metadata; it can move only an aws-tui backup to a free
    name beside it."""
    journal, tid, folder = _killed_overwrite(tmp_path, pid=_exited_pid())
    target = tmp_path / backup
    target.parent.mkdir(exist_ok=True)
    target.write_bytes(b"someone's file")
    journal.mark_backup_checked(tid, backup=str(folder / BACKUP), outcome="kept")
    journal._append(
        tid,
        {
            "kind": "backup",
            "destination": str(folder / "report.csv"),
            "backup": str(target),
            "stage": None,
            "pid": _exited_pid(),
            "ts": "2026-12-21T00:00:00+00:00",
        },
    )

    [outcome] = restore_interrupted_overwrites(journal)

    assert outcome.outcome == "refused"
    assert target.read_bytes() == b"someone's file"
    assert not (folder / "report.csv").exists()


def test_a_symlink_in_place_of_the_backup_is_refused(tmp_path: Path) -> None:
    journal, _tid, folder = _killed_overwrite(tmp_path, pid=_exited_pid())
    (folder / BACKUP).unlink()
    (folder / BACKUP).symlink_to(tmp_path / "outside")

    [outcome] = restore_interrupted_overwrites(journal)

    assert outcome.outcome == "refused"
    assert not (folder / "report.csv").exists()
    assert (folder / BACKUP).is_symlink()


@pytest.mark.skipif(
    # Windows first: it has no os.geteuid, and pytest evaluates this condition at import.
    sys.platform == "win32" or os.geteuid() == 0,
    reason="needs POSIX folder permissions; Windows has none and root ignores them",
)
def test_a_restore_that_fails_is_tried_again_at_the_next_start(tmp_path: Path) -> None:
    journal, _tid, folder = _killed_overwrite(tmp_path, pid=_exited_pid())
    folder.chmod(0o500)
    try:
        [outcome] = restore_interrupted_overwrites(journal)
    finally:
        folder.chmod(0o700)

    assert outcome.outcome == "failed"
    assert outcome.detail
    assert (folder / BACKUP).read_bytes() == b"original"
    [again] = restore_interrupted_overwrites(journal)
    assert again.outcome == "restored"
    assert (folder / "report.csv").read_bytes() == b"original"


def _local_overwrite(
    tmp_path: Path, *, safe: bool
) -> tuple[TransferJournal, str, Path, CrossFsCopy]:
    """An overwrite of ``data/report.csv`` whose journal records its backup, as the app wires it."""
    source = tmp_path / "source"
    folder = tmp_path / "data"
    source.mkdir()
    folder.mkdir()
    (source / "report.csv").write_bytes(b"new")
    (folder / "report.csv").write_bytes(b"original")
    journal = TransferJournal(base_dir=tmp_path / "journal")
    local = TransferConnectionIdentity("local", "Local", "a" * 64)
    descriptor = TransferHistoryDescriptor(
        operation="copy",
        source_connection=local,
        destination_connection=local,
        source_uri=str(source / "report.csv"),
        destination_uri=str(folder / "report.csv"),
        bytes_total=3,
    )
    tid = journal.begin(
        source_uri=descriptor.source_uri,
        destination_uri=descriptor.destination_uri or "",
        bytes_total=descriptor.bytes_total,
        descriptor=descriptor if safe else None,
    )

    async def record(backup: OverwriteBackup) -> None:
        journal.mark_backup(
            tid,
            destination=str(backup.destination),
            backup=str(backup.backup),
            stage=None if backup.stage is None else str(backup.stage),
        )

    copy = CrossFsCopy(
        source=local_fs.LocalFS(root=source),
        destination=local_fs.LocalFS(root=folder),
        before_backup=record,
    )
    return journal, tid, folder, copy


def _settle(
    journal: TransferJournal, tid: str, *, safe: bool, status: Literal["completed", "failed"]
) -> None:
    if safe:
        journal.mark_terminal(tid, status=status)
    elif status == "completed":
        journal.mark_finished(tid)
    else:
        journal.mark_aborted(tid)


@pytest.mark.parametrize("safe", [True, False], ids=["summary", "legacy"])
async def test_a_failed_overwrite_whose_rollback_failed_keeps_the_backup_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, safe: bool
) -> None:
    """The new file and the rollback both fail to publish, so the original is only in the
    backup. Settling the transfer keeps the journal that records it, and a later start puts
    the original back."""
    journal, tid, folder, copy = _local_overwrite(tmp_path, safe=safe)
    publish = local_fs._rooted_atomic_publish_no_replace

    def refuse_the_destination_name(root: Path, src: PathRef, dst: PathRef, revision: str) -> str:
        if dst.name == "report.csv":
            raise OSError(errno.EIO, os.strerror(errno.EIO))
        return publish(root, src, dst, revision)

    with monkeypatch.context() as patched:
        patched.setattr(local_fs, "_rooted_atomic_publish_no_replace", refuse_the_destination_name)
        with pytest.raises(ProviderError, match="rollback was incomplete"):
            await copy.copy(
                PathRef.from_posix("/report.csv"),
                PathRef.from_posix("/report.csv"),
                on_conflict=ConflictResolution.OVERWRITE,
            )
    assert not (folder / "report.csv").exists(), "precondition: the original is only aside"

    _settle(journal, tid, safe=safe, status="failed")

    [record] = journal.interrupted_backups()
    assert record.backup.read_bytes() == b"original"
    # The summary is saved, and the kept journal is not shown as an interrupted transfer.
    assert [(entry.id, entry.status) for entry in journal.load_history()] == (
        [(tid, "failed")] if safe else []
    )
    # A later start, once this process has exited, puts the original back.
    monkeypatch.setattr(overwrite_recovery, "owner_has_exited", lambda pid: True)
    [outcome] = restore_interrupted_overwrites(journal)
    assert outcome.outcome == "restored"
    assert (folder / "report.csv").read_bytes() == b"original"
    # Once the backup is dealt with, the kept journal has served its purpose.
    assert not (tmp_path / "journal" / f"{tid}.jsonl").exists()
    assert journal.interrupted_backups() == ()


@pytest.mark.parametrize("safe", [True, False], ids=["summary", "legacy"])
async def test_a_finished_overwrite_still_purges_its_journal(tmp_path: Path, safe: bool) -> None:
    """A finished overwrite removed its backup; its journal must not be kept."""
    journal, tid, folder, copy = _local_overwrite(tmp_path, safe=safe)
    await copy.copy(
        PathRef.from_posix("/report.csv"),
        PathRef.from_posix("/report.csv"),
        on_conflict=ConflictResolution.OVERWRITE,
    )
    assert (folder / "report.csv").read_bytes() == b"new"

    _settle(journal, tid, safe=safe, status="completed")

    assert not (tmp_path / "journal" / f"{tid}.jsonl").exists()
    assert journal.interrupted_backups() == ()
