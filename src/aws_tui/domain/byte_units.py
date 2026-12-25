"""Byte counts in binary units, for the view and view-model layers alike."""

from __future__ import annotations

from collections.abc import Sequence


def format_binary_bytes(size: int, units: Sequence[str]) -> str:
    """Return ``size`` with one decimal, divided by 1024 per step through ``units``.

    ``units`` labels the steps above bytes, for example ``("K", "M")`` or ``("KiB", "MiB")``. A
    size below 1024 is a whole count of bytes. A value that rounds to 1024 rolls over to the next
    unit, so 1023.96 K prints as "1.0 M". The last unit takes every larger value.
    """
    if size < 1024:
        return f"{size} B"
    value = float(size)
    for unit in units:
        value /= 1024
        # Compare the displayed value: 1023.96 would print as "1024.0 K" otherwise.
        if round(value, 1) < 1024 or unit == units[-1]:
            return f"{value:.1f} {unit}"
    return f"{size} B"


__all__ = ["format_binary_bytes"]
