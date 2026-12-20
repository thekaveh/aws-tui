"""The file pane mounts a fixed pool of rows and rebinds it as the view scrolls (#768).

Every full-screen restyle, layout and remount used to visit one row widget per
entry, up to the 10,000-entry listing limit. These tests drive the real app at
160x50 and check that the row widgets stay bounded while the listing behaves as
if every row were mounted.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import patch

import pytest
from textual.pilot import Pilot

from aws_tui.app import AwsTuiApp
from aws_tui.demo.in_memory_fs import InMemoryFS
from aws_tui.domain.filesystem import PathRef
from aws_tui.ui.widgets.pane import _OVERSCAN_ROWS, EntryRow, Pane
from aws_tui.vm.file_manager.pane_vm import PaneSortField
from tests.helpers import WAIT_UNTIL_TIMEOUT_SECONDS, drain_workers, wait_until
from tests.integration.conftest import AppContextBuilder

_SIZE = (160, 50)


async def _empty() -> AsyncIterator[bytes]:
    yield b""


async def _seed(count: int, *, stem: str = "file") -> InMemoryFS:
    fs = InMemoryFS()
    # The demo store sleeps per call to imitate a network; seeding needs no delay.
    with patch("aws_tui.demo.in_memory_fs._DEMO_LATENCY_SEC", 0):
        for index in range(count):
            await fs.write_stream(PathRef((f"{stem}-{index:05d}.txt",)), _empty())
    return fs


def _listing_pane(app: AwsTuiApp, count: int) -> Pane | None:
    return next((pane for pane in app.query(Pane) if len(pane.vm.filtered_entries) == count), None)


def _settled(pane: Pane) -> bool:
    rows = list(pane.query(EntryRow))
    return (
        bool(rows)
        and len(rows) == len(pane.bound_window)
        and all(row.is_mounted for row in rows)
        and pane.query_one("#pane-body").scrollable_content_region.height > 0
    )


def _visible_rows(pane: Pane) -> list[EntryRow]:
    body = pane.query_one("#pane-body").region
    rows = [
        row
        for row in pane.query(EntryRow)
        if row.region.height and row.region.y >= body.y and row.region.bottom <= body.bottom
    ]
    return sorted(rows, key=lambda row: row.region.y)


def _bound_correctly(pane: Pane) -> bool:
    """Every visible row shows the entry at its own index, inside the window."""
    entries = pane.vm.filtered_entries
    rows = _visible_rows(pane)
    return bool(rows) and all(
        row.index is not None
        and row.index in pane.bound_window
        and row.entry_vm is entries[row.index]
        for row in rows
    )


@asynccontextmanager
async def _listing_app(
    app_context_factory: AppContextBuilder, count: int, *, stem: str = "file"
) -> AsyncIterator[tuple[AwsTuiApp, Pilot[Any], Pane]]:
    ctx = app_context_factory(fs=await _seed(count, stem=stem))
    app = AwsTuiApp(ctx)
    async with app.run_test(size=_SIZE) as pilot:
        await drain_workers(app)
        await wait_until(
            lambda: (
                (pane := _listing_pane(app, count)) is not None
                and _settled(pane)
                # Rows are placed on screen after the pool settles.
                and len(_visible_rows(pane)) > 10
                and _bound_correctly(pane)
            ),
            what=f"pane with {count} entries and a settled, laid-out row pool",
        )
        pane = _listing_pane(app, count)
        assert pane is not None
        # The first render queued a cursor reveal for after the next refresh. If it
        # ran after a test scrolls, it scrolled back to the cursor at the top.
        # Callbacks run in the order they were queued, so once this one has run,
        # that reveal has too.
        revealed = asyncio.get_running_loop().create_future()
        pane.call_after_refresh(lambda: revealed.done() or revealed.set_result(None))
        await asyncio.wait_for(revealed, timeout=WAIT_UNTIL_TIMEOUT_SECONDS)
        yield app, pilot, pane


async def _scroll_to(pilot: Pilot[Any], pane: Pane, y: int) -> None:
    body = pane.query_one("#pane-body")
    body.scroll_to(y=y, animate=False, immediate=True)
    # The scroll offset changes at once, but the pool moves its window on a later
    # callback. Until then the rows on screen still match the old window, so
    # ``_bound_correctly`` alone held before any row was rebound.
    await wait_until(
        lambda: round(body.scroll_y) == y and y in pane.bound_window and _bound_correctly(pane),
        what=f"view scrolled to {y} with rows rebound",
    )
    await pilot.pause()


@pytest.mark.asyncio
async def test_pane_row_pool_is_bounded(app_context_factory: AppContextBuilder) -> None:
    counts: dict[int, int] = {}
    bound: dict[int, int] = {}
    for count in (200, 5000):
        async with _listing_app(app_context_factory, count) as (_app, _pilot, pane):
            viewport = pane.query_one("#pane-body").scrollable_content_region.height
            counts[count] = len(pane.query(EntryRow))
            bound[count] = viewport + 2 * _OVERSCAN_ROWS
    assert counts[200] == counts[5000], counts
    assert counts[5000] <= bound[5000], (counts, bound)


@pytest.mark.asyncio
async def test_pane_node_count_is_bounded(app_context_factory: AppContextBuilder) -> None:
    nodes: dict[int, int] = {}
    for count in (200, 5000):
        async with _listing_app(app_context_factory, count) as (_app, _pilot, pane):
            nodes[count] = len(list(pane.walk_children()))
    assert nodes[200] == nodes[5000], nodes


@pytest.mark.asyncio
async def test_pane_cursor_reaches_last_row(app_context_factory: AppContextBuilder) -> None:
    async with _listing_app(app_context_factory, 5000) as (_app, pilot, pane):
        pane.vm.move_cursor_to(4999)
        last = pane.vm.filtered_entries[4999]

        def cursor_row_visible() -> bool:
            row = pane.row_for(last)
            return (
                row is not None
                and row in _visible_rows(pane)
                and row.has_class("-selected")
                and row.render_line(0).text.startswith(last.cursor_glyph)
            )

        await wait_until(cursor_row_visible, what="last row visible with the cursor mark")
        assert pane.vm.cursor_index == 4999

        body = pane.query_one("#pane-body")
        body.focus()
        await pilot.press("home")
        await wait_until(
            lambda: round(body.scroll_y) == 0 and _visible_rows(pane)[0].index == 0,
            what="Home shows the first row",
        )
        page = body.scrollable_content_region.height
        await pilot.press("pagedown")
        await wait_until(
            lambda: (
                round(body.scroll_y) == page
                and _visible_rows(pane)[0].index == page
                and _bound_correctly(pane)
            ),
            what="PageDown shows the next page",
        )
        await pilot.press("pageup")
        await wait_until(
            lambda: round(body.scroll_y) == 0 and _visible_rows(pane)[0].index == 0,
            what="PageUp shows the first page again",
        )
        await pilot.press("end")
        await wait_until(
            lambda: _visible_rows(pane)[-1].index == 4999 and _bound_correctly(pane),
            what="End shows the last row",
        )


@pytest.mark.asyncio
async def test_pane_zebra_uses_global_index(app_context_factory: AppContextBuilder) -> None:
    async with _listing_app(app_context_factory, 5000) as (_app, pilot, pane):
        await _scroll_to(pilot, pane, 1001)
        rows = _visible_rows(pane)
        assert rows[0].index == 1001
        assert all(row.has_class("-alt") == bool(row.index % 2) for row in rows), [
            (row.index, row.has_class("-alt")) for row in rows
        ]


@pytest.mark.asyncio
async def test_pane_marks_survive_scroll(app_context_factory: AppContextBuilder) -> None:
    async with _listing_app(app_context_factory, 5000) as (_app, pilot, pane):
        entry = pane.vm.filtered_entries[10]
        pane.vm.toggle_mark_at(10)
        await _scroll_to(pilot, pane, 1000)
        assert pane.row_for(entry) is None
        await _scroll_to(pilot, pane, 0)

        def mark_shown() -> bool:
            row = pane.row_for(entry)
            return (
                row is not None
                and row.has_class("-marked")
                and entry.mark_glyph in row.render_line(0).text
            )

        await wait_until(mark_shown, what="mark shown again after scrolling back")
        assert entry.is_marked


@pytest.mark.asyncio
async def test_pane_rebind_drops_old_subscription(
    app_context_factory: AppContextBuilder, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _listing_app(app_context_factory, 5000) as (_app, pilot, pane):
        row = _visible_rows(pane)[3]
        old_index = row.index
        assert old_index is not None
        old_entry = row.entry_vm
        await _scroll_to(pilot, pane, 500)
        assert row.entry_vm is not old_entry
        assert all(row.index is not None for row in pane.query(EntryRow))
        assert _bound_correctly(pane)

        repaints: list[EntryRow] = []
        original = EntryRow.refresh

        def counting(self: EntryRow, *args: Any, **kwargs: Any) -> Any:
            repaints.append(self)
            return original(self, *args, **kwargs)

        monkeypatch.setattr(EntryRow, "refresh", counting)
        pane.vm.toggle_mark_at(old_index)
        await pilot.pause()
        await pilot.pause()
        assert old_entry.is_marked
        assert row not in repaints
        assert not row.has_class("-marked")


@pytest.mark.asyncio
async def test_pane_click_after_scroll(app_context_factory: AppContextBuilder) -> None:
    async with _listing_app(app_context_factory, 5000) as (_app, pilot, pane):
        await _scroll_to(pilot, pane, 2000)
        target = _visible_rows(pane)[5]
        index = target.index
        assert index is not None
        assert index >= 2000
        await pilot.click(target, offset=(4, 0))
        await wait_until(lambda: pane.vm.cursor_index == index, what="click moves the cursor")

        other = _visible_rows(pane)[7]
        other_index = other.index
        assert other_index is not None
        for modifier in ("shift", "control", "meta"):
            before = pane.vm.filtered_entries[other_index].is_marked
            await pilot.click(other, offset=(4, 0), **{modifier: True})
            await wait_until(
                lambda before=before: pane.vm.filtered_entries[other_index].is_marked is not before,
                what=f"{modifier}-click toggles the clicked entry",
            )
            assert pane.vm.cursor_index == other_index


@pytest.mark.asyncio
async def test_pane_tooltip_after_rebind(app_context_factory: AppContextBuilder) -> None:
    stem = "a-name-long-enough-to-be-truncated-in-a-half-width-pane-" * 2
    async with _listing_app(app_context_factory, 3000, stem=stem) as (_app, pilot, pane):
        row = _visible_rows(pane)[2]
        before = row.entry_vm
        await _scroll_to(pilot, pane, 1500)
        assert row.entry_vm is not before
        tooltip = row.tooltip
        assert tooltip is not None
        assert str(tooltip).startswith(row.entry_vm.display_name)
        assert before.display_name not in str(tooltip)


@pytest.mark.asyncio
async def test_pane_window_follows_filter(app_context_factory: AppContextBuilder) -> None:
    async with _listing_app(app_context_factory, 5000) as (_app, _pilot, pane):

        def cursor_shown() -> bool:
            entry = pane.vm.selected_entry
            row = pane.row_for(entry) if entry is not None else None
            return (
                row is not None
                and pane.vm.cursor_index in pane.bound_window
                and row in _visible_rows(pane)
                and row.has_class("-selected")
                and _bound_correctly(pane)
            )

        pane.vm.move_cursor_to(4200)
        await wait_until(cursor_shown, what="cursor row shown deep in the listing")

        pane.vm.set_filter_command.execute("file-04")
        await wait_until(
            lambda: len(pane.vm.filtered_entries) == 1000 and cursor_shown(),
            what="filter rebinds around the cursor",
        )

        pane.vm.set_filter_command.execute("")
        pane.vm.set_sort(PaneSortField.NAME, descending=True)
        await wait_until(
            lambda: (
                pane.vm.filtered_entries[0].display_name.startswith("file-04999") and cursor_shown()
            ),
            what="sort rebinds around the cursor",
        )

        pane.vm.move_cursor_to(3000)
        await wait_until(cursor_shown, what="cursor moved before the refresh")
        await pane.vm.refresh()
        # A refresh puts the cursor back on the first row; the view follows it.
        assert pane.vm.cursor_index == 0
        await wait_until(cursor_shown, what="refresh rebinds around the cursor")
        assert pane.query_one("#pane-body").scroll_y == 0


@pytest.mark.asyncio
async def test_pane_rebinds_rows_when_entries_change_behind_an_unchanged_window(
    app_context_factory: AppContextBuilder,
) -> None:
    """A reversed sort keeps the middle entry's index, so the window stays put.

    Every row still has to show the entry now at its index.
    """
    async with _listing_app(app_context_factory, 501) as (_app, pilot, pane):
        # The sort status line takes a row from the body; show it first so the
        # reversal below leaves the viewport, and so the window, unchanged.
        pane.vm.set_sort(PaneSortField.NAME)
        pane.vm.move_cursor_to(250)
        await wait_until(
            lambda: 250 in pane.bound_window and _bound_correctly(pane),
            what="window around the middle entry",
        )
        for _ in range(3):
            await pilot.pause()
        window = pane.bound_window
        before = {row.index: row.entry_vm for row in _visible_rows(pane)}
        pane.vm.set_sort(PaneSortField.NAME, descending=True)
        await wait_until(
            lambda: (
                pane.vm.filtered_entries[0].display_name.startswith("file-00500")
                and _bound_correctly(pane)
            ),
            what="rows rebound to the reversed entries",
        )
        assert pane.vm.cursor_index == 250
        assert pane.bound_window == window
        after = {row.index: row.entry_vm for row in _visible_rows(pane)}
        assert any(after[index] is not before[index] for index in after if index in before)
