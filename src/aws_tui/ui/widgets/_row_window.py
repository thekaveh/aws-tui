"""Which listing rows the file pane binds to its fixed pool of row widgets.

The pane mounts a pool of rows that covers the viewport plus an overscan
on each side, and rebinds them to entries as the view scrolls. This module
decides the window. It is pure, so the view can be tested without a
terminal, and it imports nothing from Textual.
"""

from __future__ import annotations


def row_window(total: int, viewport_rows: int, scroll_y: int, overscan: int) -> range:
    """Return the listing indexes to bind, for a view scrolled to ``scroll_y``.

    The window holds ``viewport_rows + 2 * overscan`` rows, or the whole
    listing when it is shorter. It starts ``overscan`` rows above the first
    visible row and is shifted, not shortened, where it meets either end of
    the listing. So the pool keeps one size while the view scrolls.

    ``scroll_y`` counts rows from the first listing row. Negative values and
    values past the end are clamped.
    """
    if total <= 0:
        return range(0)
    size = min(total, max(0, viewport_rows) + 2 * max(0, overscan))
    start = max(0, scroll_y - max(0, overscan))
    start = min(start, total - size)
    return range(start, start + size)


__all__ = ["row_window"]
