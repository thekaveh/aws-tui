"""The sqlglot fuzz comparison: deterministic texts, exact comparison, and exit codes.

Only the locked sqlglot is used. A known divergence is made by copying that package and
restoring the non-nesting comment setting in its Presto dialect, which the Athena check reads.
"""

from __future__ import annotations

import copy
import shutil
from pathlib import Path

import pytest
import sqlglot
from scripts.sqlglot_fuzz import (
    EXIT_CLEAN,
    EXIT_MISMATCH,
    EXIT_USAGE,
    RootError,
    compare,
    generate_texts,
    main,
    run_root,
    snapshot,
)

LOCKED_ROOT = Path(sqlglot.__file__).resolve().parents[1]
NON_NESTING = "    NESTED_COMMENTS = False\n"


def test_generated_texts_repeat_for_a_seed_and_change_with_it() -> None:
    assert generate_texts(7, 200) == generate_texts(7, 200)
    assert generate_texts(7, 200) != generate_texts(8, 200)


def test_the_locked_snapshot_records_tokens_and_statements() -> None:
    record = snapshot("SELECT 1")

    assert record["statements"] == ["Select"]
    assert record["tokens"][0][0] == "SELECT"


def test_identical_snapshots_compare_clean() -> None:
    texts = generate_texts(1, 300)
    snapshots = [snapshot(text) for text in texts]

    assert compare(snapshots, snapshots, texts) == []


def test_a_changed_field_is_reported_with_its_index_and_text() -> None:
    texts = ["SELECT 1", "SHOW TABLES"]
    control = [snapshot(text) for text in texts]
    candidate = copy.deepcopy(control)
    candidate[1]["statements"] = ["Select", "Select"]

    (mismatch,) = compare(control, candidate, texts)

    assert mismatch.index == 1
    assert mismatch.text == "SHOW TABLES"
    assert mismatch.control["statements"] == control[1]["statements"]
    assert mismatch.candidate["statements"] == ["Select", "Select"]


def test_compare_offsets_indexes_for_a_later_chunk() -> None:
    texts = ["SELECT 1", "SELECT 2"]
    control = [snapshot(text) for text in texts]
    candidate = copy.deepcopy(control)
    candidate[0]["tokens"] = []

    (mismatch,) = compare(control, candidate, texts, first_index=40)

    assert mismatch.index == 40


def test_compare_refuses_a_missing_snapshot() -> None:
    with pytest.raises(ValueError, match="one snapshot per text"):
        compare([snapshot("SELECT 1")], [], ["SELECT 1"])


def test_an_install_that_does_not_provide_sqlglot_is_refused(tmp_path: Path) -> None:
    # Without its own package the worker would import the locked one from site-packages.
    with pytest.raises(RootError, match="not from this root"):
        run_root(tmp_path, ["SELECT 1"])


def test_the_locked_install_agrees_with_itself(capsys: pytest.CaptureFixture[str]) -> None:
    code = main(
        [
            "--control",
            str(LOCKED_ROOT),
            "--candidate",
            str(LOCKED_ROOT),
            "--count",
            "300",
            "--seed",
            "3",
        ]
    )
    out = capsys.readouterr().out

    assert code == EXIT_CLEAN
    assert "texts: 300 (seed 3)" in out
    assert "mismatches: 0" in out


def test_a_known_divergence_exits_non_zero(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    control = tmp_path / "control"
    shutil.copytree(LOCKED_ROOT / "sqlglot", control / "sqlglot")
    presto = control / "sqlglot" / "dialects" / "presto.py"
    source = presto.read_text(encoding="utf-8")
    assert source.count(NON_NESTING) == 1, "the Presto comment setting moved; update this test"
    presto.write_text(source.replace(NON_NESTING, "    NESTED_COMMENTS = True\n"), encoding="utf-8")

    code = main(["--control", str(control), "--candidate", str(LOCKED_ROOT), "--count", "400"])
    out = capsys.readouterr().out

    assert code == EXIT_MISMATCH
    assert "MISMATCH #" in out
    assert "mismatches: 0" not in out


def test_a_missing_root_is_a_usage_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code = main(
        ["--control", str(tmp_path / "absent"), "--candidate", str(LOCKED_ROOT), "--count", "5"]
    )

    assert code == EXIT_USAGE
    assert "not a directory" in capsys.readouterr().err
