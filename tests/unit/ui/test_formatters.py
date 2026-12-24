"""Byte labels roll over at the displayed 1024 boundary and use binary (IEC) units."""

from __future__ import annotations

import pytest

from aws_tui.ui.formatters import humanize_bytes


@pytest.mark.parametrize(
    ("value", "label"),
    [
        (0, "0 B"),
        (1023, "1023 B"),
        (1024, "1.0 KiB"),
        (1048525, "1.0 MiB"),
        (1048575, "1.0 MiB"),
        (1048576, "1.0 MiB"),
        (5 * 1024**5, "5.0 PiB"),
        (None, "?"),
    ],
)
def test_humanize_bytes_rolls_over_at_the_displayed_boundary(value: int | None, label: str) -> None:
    assert humanize_bytes(value) == label
