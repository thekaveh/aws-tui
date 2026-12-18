"""The pure window function behind the file pane's row pool (#768)."""

from __future__ import annotations

from pathlib import Path

import pytest

from aws_tui.ui.widgets._row_window import row_window


def test_row_window_empty_listing_binds_nothing() -> None:
    assert row_window(0, 40, 0, 8) == range(0)
    assert row_window(-3, 40, 10, 8) == range(0)


def test_row_window_listing_shorter_than_the_viewport_binds_every_row() -> None:
    assert row_window(5, 40, 0, 8) == range(0, 5)
    assert row_window(5, 40, 3, 8) == range(0, 5)


def test_row_window_covers_the_viewport_and_the_overscan() -> None:
    window = row_window(5000, 40, 1000, 8)
    assert window == range(992, 1048)
    assert set(range(1000, 1040)) <= set(window)


def test_row_window_scroll_to_the_last_row_ends_at_the_listing() -> None:
    window = row_window(5000, 40, 5000 - 40, 8)
    assert window.stop == 5000
    assert len(window) == 40 + 2 * 8


@pytest.mark.parametrize(
    ("scroll_y", "expected"),
    [(0, range(0, 56)), (3, range(0, 56)), (-7, range(0, 56)), (9000, range(4944, 5000))],
)
def test_row_window_overscan_is_clamped_at_both_ends(scroll_y: int, expected: range) -> None:
    assert row_window(5000, 40, scroll_y, 8) == expected


def test_row_window_size_is_constant_while_scrolling() -> None:
    sizes = {len(row_window(5000, 40, y, 8)) for y in range(0, 5000, 7)}
    assert sizes == {56}


def test_row_window_tolerates_a_zero_viewport_and_overscan() -> None:
    assert row_window(100, 0, 10, 0) == range(10, 10)
    assert row_window(100, 0, 10, 2) == range(8, 12)


def test_row_window_module_imports_nothing_from_textual() -> None:
    source = Path(__file__).parents[3] / "src" / "aws_tui" / "ui" / "widgets" / "_row_window.py"
    assert "textual" not in source.read_text(encoding="utf-8")
