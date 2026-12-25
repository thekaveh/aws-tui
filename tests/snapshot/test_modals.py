"""Snapshot tests for modal overlays.

Pinned to ``(120, 40)`` terminal. Goldens live under
``tests/snapshot/__snapshots__/``.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.helpers import wait_until
from tests.snapshot.apps.modals import (
    CommandPaletteApp,
    ConfirmModalApp,
    CopyConfirmModalApp,
    CrashModalApp,
    QuickLookApp,
)
from tests.snapshot.conftest import TERMINAL_SIZE, THEMES


@pytest.mark.parametrize("theme", THEMES)
def test_command_palette(theme: str, snap_compare) -> None:
    assert snap_compare(CommandPaletteApp(theme=theme), terminal_size=TERMINAL_SIZE)


@pytest.mark.parametrize("theme", THEMES)
def test_confirm_modal_danger(theme: str, snap_compare) -> None:
    assert snap_compare(ConfirmModalApp(theme=theme), terminal_size=TERMINAL_SIZE)


@pytest.mark.parametrize("theme", THEMES)
def test_confirm_modal_copy_paths(theme: str, snap_compare) -> None:
    assert snap_compare(CopyConfirmModalApp(theme=theme), terminal_size=TERMINAL_SIZE)


async def _loaded_quick_look(pilot) -> None:
    await wait_until(
        lambda: pilot.app.screen._result is not None, what="snapshot preview body loaded"
    )
    await pilot.pause()


@pytest.mark.parametrize("theme", THEMES)
def test_quick_look(theme: str, snap_compare) -> None:
    assert snap_compare(
        QuickLookApp(theme=theme), terminal_size=TERMINAL_SIZE, run_before=_loaded_quick_look
    )


@pytest.mark.parametrize("theme", THEMES)
def test_quick_look_structured(theme: str, snap_compare) -> None:
    assert snap_compare(
        QuickLookApp(theme=theme, structured=True),
        terminal_size=TERMINAL_SIZE,
        run_before=_loaded_quick_look,
    )


@pytest.mark.parametrize("theme", THEMES)
def test_crash_modal(theme: str, snap_compare) -> None:
    assert snap_compare(CrashModalApp(theme=theme), terminal_size=TERMINAL_SIZE)


# ── Content-presence guards (per PR #53 lesson) ───────────────────────────
#
# pytest-textual-snapshot's parity-match can pass a uniformly-blank
# rendering across all 10 themes — every theme produces the same SVG
# (whitespace) so the comparison succeeds even when the modal failed
# to render. These guards read each generated SVG off disk and assert
# that the modal-specific text actually appears. One catches drift on
# any single theme before the trap can hide it.

# Text that only the palette body renders. The SVG window title is the app's
# class name, ``CommandPaletteApp``, so a word such as "Palette" is always present.
_PALETTE_BODY_TEXT = ["kaveh-dev", "minio-local"]

# Each entry: (snapshot stem, list of substrings that MUST be present)
_MODAL_GUARDS: list[tuple[str, list[str]]] = [
    ("test_command_palette", _PALETTE_BODY_TEXT),
    ("test_confirm_modal_danger", ["Delete", "Cancel"]),
    # Not a bare "Copy": the window title is the app's class name, ``CopyConfirmModalApp``.
    ("test_confirm_modal_copy_paths", ["Copy&#160;1&#160;item?", "Cancel"]),
    ("test_quick_look", ["voidline"]),  # the seeded preview text lists theme names
    ("test_quick_look_structured", ["sample_id", "structured-preview-row", "Structured"]),
    ("test_crash_modal", ["Traceback", "continue", "quit"]),
]


@pytest.mark.parametrize("theme", THEMES)
@pytest.mark.parametrize(("stem", "needles"), _MODAL_GUARDS, ids=[g[0] for g in _MODAL_GUARDS])
def test_modal_renders_expected_text(stem: str, needles: list[str], theme: str) -> None:
    p = Path(__file__).parent / "__snapshots__" / "test_modals" / f"{stem}[{theme}].raw"
    assert p.is_file(), (
        f"expected snapshot {p.name} on disk; the matching snap_compare "
        f"test should have generated it. Did the snapshot file path change?"
    )
    svg = p.read_text()
    for needle in needles:
        assert needle in svg, (
            f"snapshot {stem}[{theme}] is missing required text {needle!r}; "
            f"the modal may have failed to render (parity-match trap)."
        )


@pytest.mark.parametrize(
    ("with_entries", "open_palette", "renders_body", "anchor"),
    [
        (True, True, True, "kaveh-dev"),
        (False, True, False, "command..."),
        (True, False, False, "aws-tui&#160;main&#160;view"),
    ],
    ids=["palette-with-entries", "empty-palette", "no-palette"],
)
async def test_command_palette_guard_fails_without_the_palette_body(
    with_entries: bool, open_palette: bool, renders_body: bool, anchor: str
) -> None:
    """The palette guard's text must vanish with the palette body, or the guard cannot fail.

    ``anchor`` is text each screen must show once it has rendered: an entry label,
    the empty palette's input placeholder, or the view behind the palette. Waiting for
    it keeps the absence check from passing on a screen that has not painted yet.
    """
    app = CommandPaletteApp(with_entries=with_entries, open_palette=open_palette)
    async with app.run_test(size=TERMINAL_SIZE):
        await wait_until(lambda: anchor in app.export_screenshot(), what=f"{anchor!r} rendered")
        svg = app.export_screenshot()
    present = [needle for needle in _PALETTE_BODY_TEXT if needle in svg]
    assert present == (_PALETTE_BODY_TEXT if renders_body else [])
