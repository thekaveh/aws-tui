"""The DuckDB floor test stays out of the default local suite unless opted in."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
FLOOR_TEST = (
    "tests/minimum_runtime/test_dependency_floors.py"
    "::test_duckdb_floor_loads_iceberg_extensions_and_supports_interrupt"
)


def test_duckdb_floor_is_skipped_without_the_opt_in() -> None:
    """Without AWS_TUI_DUCKDB_FLOOR=1 the test must skip before any INSTALL runs.

    Run in a child pytest so the skip comes from the real marker, not from this
    process's environment. The opt-in variable is removed from the child only.
    """
    env = {key: value for key, value in os.environ.items() if key != "AWS_TUI_DUCKDB_FLOOR"}
    result = subprocess.run(
        [sys.executable, "-m", "pytest", FLOOR_TEST, "-q", "-rs", "-p", "no:cacheprovider"],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "1 skipped" in result.stdout, result.stdout
    assert "AWS_TUI_DUCKDB_FLOOR=1" in result.stdout, result.stdout
