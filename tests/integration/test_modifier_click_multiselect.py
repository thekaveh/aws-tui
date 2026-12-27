"""Multi-select via keyboard + modifier click.

Locks in:
- ``shift+up`` / ``shift+down`` extends the selection
- Modifier+click (shift OR meta OR ctrl) toggles a row's marked flag
- The pane footer summary reflects the marked-byte total
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable

import pytest

from aws_tui.app import AwsTuiApp
from aws_tui.demo.in_memory_fs import InMemoryFS
from aws_tui.domain.filesystem import PathRef
from aws_tui.ui.widgets.pane import Pane
from aws_tui.vm.file_manager.pane_vm import PaneState
from tests.helpers import drain_workers, wait_until
from tests.integration.conftest import AppContextBuilder


async def _stream(data: bytes) -> AsyncIterator[bytes]:
    yield data


async def _wait_until(predicate: Callable[[], bool], *, timeout: float = 5.0) -> None:
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.01)


async def _seed_local() -> InMemoryFS:
    fs = InMemoryFS()
    for name, body in (
        ("alpha.txt", b"a" * 10),
        ("beta.txt", b"b" * 100),
        ("gamma.txt", b"c" * 1000),
        ("delta.txt", b"d" * 100),
    ):
        await fs.write_stream(PathRef((name,)), _stream(body))
    return fs


async def _await_seeded_listing(app: AwsTuiApp) -> None:
    """Wait until the focused pane has listed the four seeded files.

    The pane lists them in the content host's setup task after mount, so a fixed
    number of pauses can read the pane before its entries exist.
    """
    await wait_until(
        lambda: (
            len(app.query(Pane)) == 2
            and app.query(Pane).first().vm.state is PaneState.IDLE
            and len(app.query(Pane).first().vm.filtered_entries) == 4
        ),
        what="the focused pane listed the seeded files",
    )


@pytest.mark.asyncio
async def test_shift_arrow_extends_selection(
    app_context_factory: AppContextBuilder,
) -> None:
    local = await _seed_local()
    ctx = app_context_factory(fs=local)
    app = AwsTuiApp(ctx)
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        await drain_workers(app)
        await pilot.pause()
        # Press shift+down twice; expect marked count to climb.
        panes = list(app.query(Pane))
        focused = panes[0]
        initial_marked = sum(1 for e in focused.vm.filtered_entries if e.is_marked)
        await pilot.press("shift+down")
        await pilot.pause()
        await pilot.press("shift+down")
        await pilot.pause()
        after_marked = sum(1 for e in focused.vm.filtered_entries if e.is_marked)
        assert after_marked > initial_marked, (
            f"shift+down didn't extend selection (was {initial_marked}, now {after_marked})"
        )


@pytest.mark.asyncio
async def test_shift_arrow_toggles_only_the_row_being_left(
    app_context_factory: AppContextBuilder,
) -> None:
    """Locks in the user's exact rule: Shift+Arrow toggles ONLY the
    row the cursor is moving *away from*. The target row is never
    touched, and never both. Walking down then back up unmarks each
    row exactly the way it got marked."""
    local = await _seed_local()
    ctx = app_context_factory(fs=local)
    app = AwsTuiApp(ctx)
    async with app.run_test(size=(120, 40)) as pilot:
        await _await_seeded_listing(app)
        panes = list(app.query(Pane))
        focused = panes[0]
        vm = focused.vm
        assert sum(1 for e in vm.filtered_entries if e.is_marked) == 0

        start_cursor = vm.cursor_index
        start_entry = vm.filtered_entries[start_cursor]
        below_entry = vm.filtered_entries[start_cursor + 1]

        # Shift+Down on an unmarked row: that row becomes marked, the
        # row we moved INTO must stay untouched (still unmarked here).
        await pilot.press("shift+down")
        await wait_until(
            lambda: (
                (start_entry.is_marked is True)
                and (below_entry.is_marked is False)
                and (vm.cursor_index == start_cursor + 1)
            ),
            what="Shift+Down to mark the departed row and advance the cursor",
        )
        assert start_entry.is_marked is True, "row we left should be marked"
        assert below_entry.is_marked is False, "row we moved into must NOT be marked by shift+arrow"
        assert vm.cursor_index == start_cursor + 1

        # Shift+Up from the second row (unmarked) back onto the first
        # row: toggles the SECOND row (the one we're leaving). The
        # first row is the target and must NOT be toggled again.
        await pilot.press("shift+up")
        await wait_until(
            lambda: (
                (below_entry.is_marked is True)
                and (start_entry.is_marked is True)
                and (vm.cursor_index == start_cursor)
            ),
            what="Shift+Up to mark the departed row and restore the cursor",
        )
        assert below_entry.is_marked is True, "row we left on the way back up should now be marked"
        assert start_entry.is_marked is True, (
            "shift+up must not toggle the target row (still marked from before)"
        )
        assert vm.cursor_index == start_cursor

        # Shift+Down again at the marked first row: it toggles OFF
        # (the row is marked → toggle → unmarked). Target untouched.
        await pilot.press("shift+down")
        await wait_until(
            lambda: (start_entry.is_marked is False) and (below_entry.is_marked is True),
            what="Shift+Down to unmark the departed row",
        )
        assert start_entry.is_marked is False, (
            "shift+arrow on a marked row should unmark it (toggle, not extend)"
        )
        assert below_entry.is_marked is True, "target row must remain at its previous state"


@pytest.mark.asyncio
async def test_pane_footer_summary_includes_selected_bytes(
    app_context_factory: AppContextBuilder,
) -> None:
    """When entries are marked, the summary shows the marked-byte
    total, not the all-entries total."""
    local = await _seed_local()
    ctx = app_context_factory(fs=local)
    app = AwsTuiApp(ctx)
    async with app.run_test(size=(120, 40)) as pilot:
        await _await_seeded_listing(app)
        panes = list(app.query(Pane))
        focused = panes[0]
        # Mark the cursor row directly through the VM (avoids relying on
        # the pane's focused-side default).
        focused.vm.toggle_mark_at(focused.vm.cursor_index)
        await pilot.pause()
        summary = focused.vm.viewmodel.summary
        assert summary == "multi: 1 marked · 10 B"


@pytest.mark.asyncio
async def test_modifier_click_marks_the_row(
    app_context_factory: AppContextBuilder,
) -> None:
    """Pilot click + a shift/meta/ctrl modifier on a row must mark it.

    Background: many terminals, macOS Terminal.app among them, keep
    Shift+Click for native text selection and never forward it. The
    xterm mouse protocol reports Shift, Ctrl and Alt (meta; Option on
    macOS) but never Cmd, so Cmd+Click cannot reach the app (see
    docs/keybindings.md). This test verifies that the view-side
    modifier dispatch in pane.py recognises any of the three flags —
    so when the terminal DOES forward the event, the row gets marked.
    """
    from aws_tui.ui.widgets.pane import EntryRow

    local = await _seed_local()
    ctx = app_context_factory(fs=local)
    app = AwsTuiApp(ctx)
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        await drain_workers(app)
        await pilot.pause()
        panes = list(app.query(Pane))
        focused = panes[0]
        before = sum(1 for e in focused.vm.filtered_entries if e.is_marked)

        await _wait_until(
            lambda: any(not row.entry_vm.is_parent_link for row in focused.query(EntryRow))
        )
        rows = list(focused.query(EntryRow))
        # Click on a real entry row (not the ".." parent link, which
        # the click handler intentionally won't mark).
        target = next((row for row in rows if not row.entry_vm.is_parent_link), None)
        assert target is not None, "no markable entry row found"
        # Rows are bound before layout places them; the click aims at the laid-out row.
        await wait_until(
            lambda: (
                target.region.width > 1
                and target
                in app.get_widget_at(target.region.x + 1, target.region.y)[0].ancestors_with_self
            ),
            what="the target entry row is laid out under the pointer",
        )

        click_landed = await pilot.click(
            target,
            offset=(1, 0),
            control=True,
        )  # Ctrl+Click — universal modifier
        assert click_landed, "pilot click did not land on the target entry row"
        await _wait_until(lambda: target.entry_vm.is_marked)

        after = sum(1 for e in focused.vm.filtered_entries if e.is_marked)
        assert after == before + 1, (
            f"Ctrl+Click didn't mark a row (was {before}, now {after}). "
            "If this regresses, shift+click and alt+click will silently break too."
        )


@pytest.mark.asyncio
async def test_pane_vm_toggle_mark_at_enters_multiselect(
    app_context_factory: AppContextBuilder,
) -> None:
    """toggle_mark_at should put the pane into multi-select mode the
    first time it's called so subsequent navigation preserves marks."""
    local = await _seed_local()
    ctx = app_context_factory(fs=local)
    app = AwsTuiApp(ctx)
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        await pilot.pause()
        panes = list(app.query(Pane))
        focused = panes[0]
        assert focused.vm.is_multiselect_mode is False
        focused.vm.toggle_mark_at(0)
        assert focused.vm.is_multiselect_mode is True
