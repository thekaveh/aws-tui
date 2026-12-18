"""Guard: no built-in theme gives a container of the file rows a hover style.

Textual restyles the hovered widget and every descendant on each pointer move,
twice per move. When a container of the rows (``Pane``, ``#pane-body``,
``DualPane`` or the screen) has a hover style, each move costs time in
proportion to the number of rows, and fast pointer motion freezes the app
(#767). A hover style on a row itself is cheap and allowed.

Textual also gives a hover style to every widget that shares a selector name
with a rule set that contains ``:hover``. A rule set that lists
``ModalButton:hover`` together with ``ModalButton.-focused`` therefore gives
one to the focused pane, which also has the ``-focused`` class. The test
hovers a row in the focused pane and a row in the other pane to cover that.
"""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest

from aws_tui.app import AwsTuiApp
from aws_tui.demo.in_memory_fs import InMemoryFS
from aws_tui.domain.filesystem import PathRef
from aws_tui.infra.theme_store import ThemeStore
from aws_tui.ui.widgets.pane import EntryRow, Pane
from tests.helpers import drain_workers, wait_until
from tests.integration.conftest import AppContextBuilder

_ENTRY_COUNT = 50


async def _stream(data: bytes) -> AsyncIterator[bytes]:
    yield data


async def _seed_listing() -> InMemoryFS:
    fs = InMemoryFS()
    for index in range(_ENTRY_COUNT):
        await fs.write_stream(PathRef((f"object-{index:02d}.txt",)), _stream(b"x"))
    return fs


def _visible_row(app: AwsTuiApp, pane: Pane) -> EntryRow:
    return next(
        row for row in pane.query(EntryRow) if row.region.height and row.region in app.screen.region
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("theme", ThemeStore.BUILTIN_NAMES)
async def test_hover_never_targets_a_row_container(
    app_context_factory: AppContextBuilder, theme: str
) -> None:
    ctx = app_context_factory(fs=await _seed_listing(), initial_theme=theme)
    app = AwsTuiApp(ctx)
    async with app.run_test(size=(160, 50)) as pilot:
        await drain_workers(app)
        await wait_until(
            lambda: (
                all(len(pane.query(EntryRow)) >= 2 for pane in app.query(Pane))
                and any(
                    len(pane.vm.filtered_entries) >= _ENTRY_COUNT
                    and len(pane.query(EntryRow)) >= 30
                    for pane in app.query(Pane)
                )
            ),
            what="rows in both panes, with the seeded listing in one",
        )
        await pilot.pause()
        await pilot.pause()
        panes = list(app.query(Pane))
        assert len(panes) == 2
        # One pane must be focused: that is the state this guard exists for.
        assert any(pane.has_class("-focused") for pane in panes)
        for pane in panes:
            row = _visible_row(app, pane)
            await pilot.hover(row, offset=(2, 0))
            # The pointer must be over the row, or the assertion below proves nothing.
            assert app.mouse_over is not None
            assert row in app.mouse_over.ancestors_with_self
            hovered = app.hover_over
            assert hovered is None or not hovered.query(EntryRow), (
                f"theme {theme!r}, pane {pane.id!r}: each pointer move restyles "
                f"{hovered!r} and its {len(hovered.query(EntryRow)) if hovered else 0} rows"
            )
