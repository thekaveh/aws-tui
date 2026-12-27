"""Snapshot tests for SettingsView + content-presence guards x 10 themes."""

from __future__ import annotations

from pathlib import Path

import pytest
from textual.widgets import Input

from aws_tui.infra.theme_store import ThemeStore
from tests.helpers import wait_until
from tests.snapshot.apps.settings_view import (
    SettingsViewEmptyApp,
    SettingsViewFormOpenApp,
    SettingsViewPopulatedApp,
)

#: Derived from the source of truth; see tests/snapshot/conftest.py::THEMES.
THEMES = ThemeStore.BUILTIN_NAMES
TERMINAL_SIZE = (90, 40)


@pytest.mark.parametrize("theme", THEMES)
def test_settings_view_empty(theme: str, snap_compare) -> None:  # type: ignore[no-untyped-def]
    assert snap_compare(SettingsViewEmptyApp(theme=theme), terminal_size=TERMINAL_SIZE)


@pytest.mark.parametrize("theme", THEMES)
def test_settings_view_populated(theme: str, snap_compare) -> None:  # type: ignore[no-untyped-def]
    assert snap_compare(SettingsViewPopulatedApp(theme=theme), terminal_size=TERMINAL_SIZE)


async def _await_form_focus(pilot) -> None:  # type: ignore[no-untyped-def]
    """Capture the settled form, with its first field focused.

    `ConnectionFormInline.open_for_add` defers that focus through
    `call_after_refresh`, because `.-open` — which sets `display: block` — is not
    applied until then, and `App.set_focus` is a no-op on a widget that cannot
    take focus yet. Capturing before it lands would bake an unfocused form into
    the golden and quietly stop this snapshot covering the focus ring at all.
    """
    first_field = pilot.app.query_one("#form-name", Input)
    await wait_until(
        lambda: pilot.app.focused is first_field,
        what="the snapshot form to focus its first field",
    )


@pytest.mark.parametrize("theme", THEMES)
def test_settings_view_form_open(theme: str, snap_compare) -> None:  # type: ignore[no-untyped-def]
    assert snap_compare(
        SettingsViewFormOpenApp(theme=theme),
        terminal_size=TERMINAL_SIZE,
        run_before=_await_form_focus,
    )


@pytest.mark.parametrize("theme", THEMES)
def test_settings_view_empty_renders_title_and_section_header(theme: str) -> None:
    """Content-presence guard: SettingsView must render 'Settings' title
    and the 'S3-Compatible Connections' section header."""
    p = (
        Path(__file__).parent
        / "__snapshots__"
        / "test_settings_view"
        / f"test_settings_view_empty[{theme}].raw"
    )
    assert p.is_file(), (
        f"expected snapshot {p.name} on disk; the matching snap_compare "
        f"test should have generated it. Did the snapshot file path or "
        f"name change?"
    )
    # Normalise non-breaking spaces (U+00A0 / &#160;) before asserting.
    svg = p.read_text().replace("&#160;", " ")
    # A whole text element: the SVG window title is the app's class name,
    # ``SettingsViewEmptyApp``, so a bare "Settings" is always present.
    assert ">Settings<" in svg, f"title 'Settings' missing for theme {theme!r}"
    assert "S3-Compatible Connections" in svg, (
        f"Connections section header missing for theme {theme!r}"
    )


@pytest.mark.parametrize("theme", THEMES)
def test_settings_view_populated_renders_rows(theme: str) -> None:
    """Content-presence guard: populated SettingsView must show both
    seeded connection names."""
    p = (
        Path(__file__).parent
        / "__snapshots__"
        / "test_settings_view"
        / f"test_settings_view_populated[{theme}].raw"
    )
    assert p.is_file(), (
        f"expected snapshot {p.name} on disk; the matching snap_compare "
        f"test should have generated it. Did the snapshot file path or "
        f"name change?"
    )
    svg = p.read_text()
    # The seed data uses names "conn-0", "conn-1"
    assert "conn-0" in svg, f"row 'conn-0' missing for theme {theme!r}"
    assert "conn-1" in svg, f"row 'conn-1' missing for theme {theme!r}"


@pytest.mark.parametrize("theme", THEMES)
def test_settings_view_form_open_renders_input_labels(theme: str) -> None:
    """Content-presence guard: form-open SettingsView must show the
    form's input labels.

    The Save button used to be asserted here too, but with the post-
    PR-67 Pane-styled Collapsible borders the form sits inside its
    own border-framed section and the multi-row layout can push the
    footer past the 40-row terminal viewport in the snapshot. The
    ``VerticalScroll`` above scrolls to reach Save at runtime; the
    form is functional. The guard's job is to prove the inputs
    rendered (so the user can actually fill them in) — not to pin
    a specific viewport position for the footer.
    """
    p = (
        Path(__file__).parent
        / "__snapshots__"
        / "test_settings_view"
        / f"test_settings_view_form_open[{theme}].raw"
    )
    assert p.is_file(), (
        f"expected snapshot {p.name} on disk; the matching snap_compare "
        f"test should have generated it. Did the snapshot file path or "
        f"name change?"
    )
    # Normalise non-breaking spaces (U+00A0 / &#160;) before asserting.
    svg = p.read_text().replace("&#160;", " ")
    assert "Endpoint URL" in svg, f"form label 'Endpoint URL' missing for theme {theme!r}"
    assert "Access key ID" in svg, f"form label 'Access key ID' missing for theme {theme!r}"


@pytest.mark.parametrize("theme", THEMES)
@pytest.mark.parametrize("fixture", ["empty", "populated"])
def test_settings_drafts_section_content_guard(theme, fixture):
    from xml.etree import ElementTree

    p = (
        Path(__file__).parent
        / "__snapshots__"
        / "test_settings_view"
        / f"test_settings_view_{fixture}[{theme}].raw"
    )
    root = ElementTree.fromstring(p.read_text())
    spans = [
        "".join(node.itertext()).strip()
        for node in root.iter()
        if node.tag.endswith("}text") and node.get("clip-path")
    ]
    # The terminal wraps fixed copy; join painted spans, excluding border-only spans.
    text = " ".join(span for span in spans if any(character.isalnum() for character in span))
    svg = " ".join(text.split())
    assert "Athena SQL drafts" in svg
    assert "/fixture/config/athena-drafts" in svg
    assert "Enable local SQL drafts" in svg
    assert "SQL is stored as plaintext" in svg
    assert "results and credentials are not retained." in svg


@pytest.mark.asyncio
async def test_settings_form_session_token_input_is_present_and_reachable() -> None:
    """The session-token field is in the open add form and can be scrolled into view.

    It used to be pinned as visible in the 40-row snapshot. The required-field errors that the
    add form now shows take rows above it, so it sits below the fold; the guard's purpose is
    that the input exists, which is checked directly.
    """
    app = SettingsViewFormOpenApp(theme="nord")
    async with app.run_test(size=TERMINAL_SIZE) as pilot:
        await pilot.pause()
        field = app.query_one("#form-session_token", Input)
        field.scroll_visible()
        # Scrolling lays out asynchronously, so wait for the field to land inside the screen. A
        # non-empty region is not proof of visibility; it can sit below the fold.
        await wait_until(
            lambda: field.region.height > 0 and app.screen.region.contains_region(field.region),
            what="the session-token field inside the screen",
        )
        assert field.region.height > 0
