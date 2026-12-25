from __future__ import annotations

from aws_tui.domain.byte_units import format_binary_bytes


def humanize_bytes(value: int | None) -> str:
    """Return a byte count for transfer UI surfaces, in binary (IEC) units.

    The value is divided by 1024 per step, so the labels are KiB, MiB and so on;
    ``kB`` and ``MB`` name powers of 1000.
    """
    if value is None:
        return "?"
    return format_binary_bytes(value, ("KiB", "MiB", "GiB", "TiB", "PiB"))


__all__ = ["humanize_bytes"]
