from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from aws_tui.infra.config_store import Config, ConfigStore, Defaults, Keybindings
from aws_tui.infra.staging import sweep_orphaned_stages

posix_only = pytest.mark.skipif(os.name != "posix", reason="owner liveness uses POSIX signals")


def _exited_pid() -> int:
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    return proc.pid


def _idle_for_two_hours(path: Path) -> None:
    """Age a stage past the sweep's one-hour margin, as a writer killed long ago leaves it."""
    two_hours_ago = time.time() - 2 * 60 * 60
    os.utime(path, (two_hours_ago, two_hours_ago))


@posix_only
def test_sweep_removes_only_stages_whose_owner_has_exited(tmp_path: Path) -> None:
    dead = _exited_pid()
    orphan = tmp_path / f".config-{dead}-aaaa.toml.tmp"
    orphan.write_bytes(b"partial")
    _idle_for_two_hours(orphan)
    live = tmp_path / f".config-{os.getpid()}-bbbb.toml.tmp"
    live.write_bytes(b"in progress")
    unknown = tmp_path / ".config-cccc.toml.tmp"
    unknown.write_bytes(b"unknown owner")
    other = tmp_path / "notes.txt"
    other.write_bytes(b"not ours")
    wrong_suffix = tmp_path / f".config-{dead}-dddd.toml.tmp.other"
    wrong_suffix.write_bytes(b"not ours")
    target = tmp_path / "real.txt"
    target.write_bytes(b"real")
    link = tmp_path / f".config-{dead}-eeee.toml.tmp"
    link.symlink_to(target)

    removed = sweep_orphaned_stages(tmp_path, ".config-", ".toml.tmp")

    assert removed == 1
    assert not orphan.exists()
    assert live.exists()
    assert unknown.exists()
    assert other.exists()
    assert wrong_suffix.exists()
    assert link.is_symlink()
    assert target.read_bytes() == b"real"


@posix_only
def test_sweep_keeps_a_stage_of_an_absent_owner_until_it_is_an_hour_idle(tmp_path: Path) -> None:
    """A pid absent here may belong to a live writer in another PID namespace.

    A stage is swept only after it has been unmodified for an hour, so a live writer's
    stage survives the sweep of a writer that shares the folder.
    """
    dead = _exited_pid()
    fresh = tmp_path / f".config-{dead}-fresh.toml.tmp"
    fresh.write_bytes(b"written just now")
    stale = tmp_path / f".config-{dead}-stale.toml.tmp"
    stale.write_bytes(b"killed long ago")
    two_hours_ago = time.time() - 2 * 60 * 60
    os.utime(stale, (two_hours_ago, two_hours_ago))

    removed = sweep_orphaned_stages(tmp_path, ".config-", ".toml.tmp")

    assert removed == 1
    assert fresh.read_bytes() == b"written just now"
    assert not stale.exists()


@posix_only
def test_saving_the_config_removes_a_stage_left_by_an_exited_writer(tmp_path: Path) -> None:
    """A killed save left its staging file behind, and the next save clears it."""
    orphan = tmp_path / f".config-{_exited_pid()}-killed.toml.tmp"
    orphan.write_bytes(b"partial")
    _idle_for_two_hours(orphan)

    ConfigStore(path=tmp_path / "config.toml").save(
        Config(connections={}, defaults=Defaults(), keybindings=Keybindings())
    )

    assert not orphan.exists()


@posix_only
def test_writing_sql_removes_a_stage_left_by_an_exited_writer(tmp_path: Path) -> None:
    from aws_tui.infra.sql_authoring_store import SqlFileStore

    orphan = tmp_path / f".sql-{_exited_pid()}-killed.sql.tmp"
    orphan.write_bytes(b"partial")
    _idle_for_two_hours(orphan)

    SqlFileStore().write(tmp_path / "query.sql", "SELECT 1")

    assert not orphan.exists()


@posix_only
def test_beginning_an_export_removes_a_stage_left_by_an_exited_writer(tmp_path: Path) -> None:
    from aws_tui.infra.result_export_store import ResultExportStore

    orphan = tmp_path / f".aws-tui-export-{_exited_pid()}-killed.stage"
    orphan.write_bytes(b"partial")
    _idle_for_two_hours(orphan)
    store = ResultExportStore()
    stage = store.begin(store.inspect(tmp_path / "result.json"))
    stage.abort()

    assert not orphan.exists()


@posix_only
def test_sweep_never_treats_a_non_ascii_digit_string_as_a_pid(tmp_path: Path) -> None:
    """Arabic-Indic digits pass str.isdigit() and int() reads them as a pid, so the sweep probed an
    owner that was never identified and removed a file that was not a stage of this app.
    """
    arabic = tmp_path / ".config-\u0661\u0662\u0663-aaaa.toml.tmp"
    arabic.write_bytes(b"not a stage")

    removed = sweep_orphaned_stages(tmp_path, ".config-", ".toml.tmp")

    assert removed == 0
    assert arabic.exists()


@posix_only
def test_sweep_never_probes_an_oversized_digit_string_as_a_pid(tmp_path: Path) -> None:
    """A pid too large for os.kill raised out of the sweep, and the save that ran it failed."""
    oversized = tmp_path / ".config-99999999999999999999-bbbb.toml.tmp"
    oversized.write_bytes(b"not a stage")

    removed = sweep_orphaned_stages(tmp_path, ".config-", ".toml.tmp")

    assert removed == 0
    assert oversized.exists()


@posix_only
def test_writing_sql_leaves_a_user_file_that_only_looks_like_a_stage(tmp_path: Path) -> None:
    """The SQL save swept every file with the stage prefix and a dead pid, not only its stages."""
    from aws_tui.infra.sql_authoring_store import SqlFileStore

    user_file = tmp_path / f".sql-{_exited_pid()}-notes.sql"
    user_file.write_bytes(b"mine")

    SqlFileStore().write(tmp_path / "query.sql", "SELECT 1")

    assert user_file.read_bytes() == b"mine"
