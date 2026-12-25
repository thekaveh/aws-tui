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


@pytest.mark.parametrize(
    "value", [0, 1023, 1024, 1048525, 1048575, 1048576, 1073741823, 1 << 50, 5 * 1024**5, 1 << 60]
)
def test_the_pane_and_transfer_labels_share_one_unit_walk(value: int) -> None:
    """The pane column and the transfer box each copied the unit walk.

    The same boundary bug was then fixed in each copy separately. Both now call one helper and
    differ only in their unit labels.
    """
    from aws_tui.domain.byte_units import format_binary_bytes
    from aws_tui.vm.file_manager.entry_vm import format_byte_count

    pane_units = ("K", "M", "G", "T", "P", "E")
    transfer_units = ("KiB", "MiB", "GiB", "TiB", "PiB")
    assert format_byte_count(value) == format_binary_bytes(value, pane_units)
    assert humanize_bytes(value) == format_binary_bytes(value, transfer_units)
