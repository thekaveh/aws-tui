"""Scrollbars follow the active aws-tui theme.

Textual draws a scrollbar with its own palette unless a rule sets the
``scrollbar-*`` colours. The aws-tui themes do not set Textual's palette, so a
scroll area without such a rule showed Textual's dark scrollbar, also in the
light themes (seen in the Help dialog with github-light).

The thumb must also stand out from its track: ``$rule-dim`` was the same
colour as ``$bg-elev`` in gruvbox-dark, so a thumb in that colour was invisible.
"""

from __future__ import annotations

import re

import pytest
from textual.color import Color
from textual.containers import VerticalScroll

from aws_tui.app import AwsTuiApp
from aws_tui.infra.theme_store import ThemeStore
from aws_tui.ui.widgets.help_modal import HelpModal
from tests.helpers import drain_workers, wait_until


def _token(css: str, name: str) -> Color:
    match = re.search(rf"^\${name}:\s*(#[0-9a-fA-F]{{6}});", css, flags=re.MULTILINE)
    assert match is not None, name
    return Color.parse(match.group(1))


@pytest.mark.asyncio
@pytest.mark.parametrize("theme", ThemeStore.BUILTIN_NAMES)
async def test_help_dialog_scrollbar_uses_the_theme_colours(app_context_factory, theme) -> None:
    css = ThemeStore().load_builtin(theme)
    app = AwsTuiApp(app_context_factory(initial_theme=theme))
    async with app.run_test(size=(100, 30)) as pilot:
        await drain_workers(app)
        await pilot.press("question_mark")
        await wait_until(lambda: isinstance(app.screen, HelpModal), what="Help dialog open")
        scroll = app.screen.query_one(VerticalScroll)
        await wait_until(lambda: scroll.show_vertical_scrollbar, what="Help needs a scrollbar")

        assert scroll.styles.scrollbar_background == _token(css, "bg-elev")
        assert scroll.styles.scrollbar_color == _token(css, "text-dim")


_THUMB_FLOOR = 20.0
"""Smallest CIELAB lightness difference between the thumb and its track.

The chosen tokens give 25 to 40. ``$rule-dim`` gave 0 to 12, which is hard or
impossible to see (see the zebra-stripe floor for the same method).
"""


def _lightness(color: Color) -> float:
    def linear(channel: int) -> float:
        value = channel / 255
        return value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4

    y = 0.2126 * linear(color.r) + 0.7152 * linear(color.g) + 0.0722 * linear(color.b)
    return 116 * (y ** (1 / 3) if y > 0.008856 else 7.787 * y + 16 / 116) - 16


@pytest.mark.parametrize("theme", ThemeStore.BUILTIN_NAMES)
def test_scrollbar_thumb_is_visible_on_its_track(theme) -> None:
    css = ThemeStore().load_builtin(theme)
    contrast = abs(_lightness(_token(css, "text-dim")) - _lightness(_token(css, "bg-elev")))
    assert contrast >= _THUMB_FLOOR, f"{theme}: thumb contrast {contrast:.1f}"
