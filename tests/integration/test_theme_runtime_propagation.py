"""Theme runtime swap — full propagation across the chrome.

Locks in:
- ``switch_theme`` broadcasts ``ThemeChangedMessage`` on the hub
- The banner widget repaints in the new theme's palette
- Multiple swaps don't accumulate stylesheet sources (read_from key
  is reused so the source is REPLACED, not appended)
- Cycle binding (``Shift+T``) advances to the next theme
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from textual.color import Color

from aws_tui.app import AwsTuiApp
from aws_tui.infra.theme_store import ThemeStore
from aws_tui.ui.widgets.brand_banner import _THEME_PALETTES, BrandBanner
from aws_tui.vm.messages import ThemeChangedMessage
from tests.helpers import drain_workers, wait_until
from tests.integration.conftest import AppContextBuilder
from tests.snapshot.apps.athena import AthenaPageApp


@pytest.mark.asyncio
async def test_switch_theme_repaints_banner_via_hub(
    app_context_factory: AppContextBuilder,
) -> None:
    ctx = app_context_factory()
    app = AwsTuiApp(ctx)
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        await pilot.pause()
        banner = app.query_one(BrandBanner)
        assert banner.palette == _THEME_PALETTES["carbon"]

        app.switch_theme("amber")
        await wait_until(
            lambda: (banner.palette == _THEME_PALETTES["amber"]) and (ctx.initial_theme == "amber"),
            what="amber palette to reach the banner and app theme",
        )

        assert banner.palette == _THEME_PALETTES["amber"]
        assert ctx.initial_theme == "amber"


@pytest.mark.asyncio
async def test_repeated_theme_swaps_dont_accumulate_sources(
    app_context_factory: AppContextBuilder,
) -> None:
    """A stable ``read_from`` key makes subsequent ``switch_theme``
    calls REPLACE the theme source instead of stacking them. Without
    that key the stylesheet would grow unbounded across swaps."""
    ctx = app_context_factory()
    app = AwsTuiApp(ctx)
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        await pilot.pause()
        baseline = len(app.stylesheet.source)
        for theme in ("amber", "voidline", "lattice", "carbon"):
            app.switch_theme(theme)
            await pilot.pause()
        # Stylesheet source count should not have grown by the number
        # of switches — at most by 1 (the new theme source replacing
        # any pre-existing one).
        assert len(app.stylesheet.source) <= baseline + 1


@pytest.mark.asyncio
async def test_shift_t_cycles_theme(
    app_context_factory: AppContextBuilder,
) -> None:
    ctx = app_context_factory()
    app = AwsTuiApp(ctx)
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        await pilot.pause()
        before = ctx.initial_theme
        await pilot.press("T")  # uppercase T = Shift+t
        await wait_until(
            lambda: ctx.initial_theme != before,
            what="theme-cycle key to change the active theme",
        )
        assert ctx.initial_theme != before


@pytest.mark.asyncio
async def test_user_overlay_styles_athena_context_row(
    tmp_path: Path,
) -> None:
    overlay = tmp_path / "theme.tcss"
    overlay.write_text(
        "AthenaPage > #athena-context-row { border: solid #ff00ff; }\n",
        encoding="utf-8",
    )
    theme = ThemeStore(
        user_themes_dir=tmp_path / "themes",
        user_overlay=overlay,
    ).load("carbon")
    app = AthenaPageApp(theme="carbon", fixture="empty-query")
    app.CSS = theme

    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        row = app.query_one("#athena-context-row")
        assert row.styles.border_top == ("solid", Color.parse("#ff00ff"))


@pytest.mark.asyncio
async def test_invalid_configured_theme_starts_with_packaged_carbon_fallback(
    app_context_factory: AppContextBuilder,
    tmp_path: Path,
) -> None:
    user_themes = tmp_path / "themes"
    user_themes.mkdir()
    (user_themes / "broken.tcss").write_text(
        "Screen { color: definitely-not-a-color; }\n",
        encoding="utf-8",
    )
    store = ThemeStore(
        user_themes_dir=user_themes,
        user_overlay=tmp_path / "theme.tcss",
    )
    ctx = app_context_factory(initial_theme="broken")
    ctx.theme_store = store
    app = AwsTuiApp(ctx)
    changed: list[str] = []
    subscription = ctx.hub.messages.subscribe(
        on_next=lambda message: (
            changed.append(message.name) if isinstance(message, ThemeChangedMessage) else None
        )
    )

    try:
        async with app.run_test(size=(120, 40)) as _pilot:
            await wait_until(
                lambda: (
                    (ctx.initial_theme == ThemeStore.DEFAULT_NAME)
                    and (
                        app.stylesheet.source[app._THEME_SOURCE_KEY].content
                        == store.load_builtin(ThemeStore.DEFAULT_NAME)
                    )
                    and (
                        "definitely-not-a-color"
                        not in app.stylesheet.source[app._THEME_SOURCE_KEY].content
                    )
                    and (changed == [])
                    and (
                        not any(
                            toast.model.id.startswith("theme-")
                            for toast in ctx.root_vm.chrome.toast_stack.toasts
                        )
                    )
                ),
                what="invalid startup theme to apply packaged fallback CSS",
            )

            assert ctx.initial_theme == ThemeStore.DEFAULT_NAME
            assert app.stylesheet.source[app._THEME_SOURCE_KEY].content == store.load_builtin(
                ThemeStore.DEFAULT_NAME
            )
            assert (
                "definitely-not-a-color" not in app.stylesheet.source[app._THEME_SOURCE_KEY].content
            )
            assert changed == []
            assert not any(
                toast.model.id.startswith("theme-")
                for toast in ctx.root_vm.chrome.toast_stack.toasts
            )
            ctx.log_sink.flush()
            events = [
                json.loads(line)["event"]
                for line in ctx.log_sink.path.read_text(encoding="utf-8").splitlines()
            ]
            assert events.count("app.theme.initial_failed") == 1
            assert events.count("app.theme.fallback_applied") == 1
            assert "app.theme.switch_failed" not in events

            assert app.switch_theme("amber") is True
            await wait_until(
                lambda: (
                    ctx.initial_theme == "amber"
                    and app.query_one(BrandBanner).palette == _THEME_PALETTES["amber"]
                ),
                what="amber palette to reach the banner after fallback",
            )
            assert ctx.initial_theme == "amber"
    finally:
        subscription.dispose()


@pytest.mark.asyncio
async def test_invalid_overlay_starts_with_packaged_carbon_fallback(
    app_context_factory: AppContextBuilder,
    tmp_path: Path,
) -> None:
    overlay = tmp_path / "theme.tcss"
    overlay.write_text("Screen { color: definitely-not-a-color; }\n", encoding="utf-8")
    store = ThemeStore(user_themes_dir=tmp_path / "themes", user_overlay=overlay)
    ctx = app_context_factory(initial_theme="amber")
    ctx.theme_store = store
    app = AwsTuiApp(ctx)
    changed: list[str] = []
    subscription = ctx.hub.messages.subscribe(
        on_next=lambda message: (
            changed.append(message.name) if isinstance(message, ThemeChangedMessage) else None
        )
    )

    try:
        async with app.run_test(size=(120, 40)) as _pilot:
            await wait_until(
                lambda: (
                    (ctx.initial_theme == ThemeStore.DEFAULT_NAME)
                    and (
                        app.stylesheet.source[app._THEME_SOURCE_KEY].content
                        == store.load_builtin(ThemeStore.DEFAULT_NAME)
                    )
                    and (
                        "definitely-not-a-color"
                        not in app.stylesheet.source[app._THEME_SOURCE_KEY].content
                    )
                    and (changed == [])
                    and (
                        app.query_one(BrandBanner).palette
                        == _THEME_PALETTES[ThemeStore.DEFAULT_NAME]
                    )
                ),
                what="invalid overlay to apply packaged fallback CSS and palette",
            )

            assert ctx.initial_theme == ThemeStore.DEFAULT_NAME
            assert app.stylesheet.source[app._THEME_SOURCE_KEY].content == store.load_builtin(
                ThemeStore.DEFAULT_NAME
            )
            assert (
                "definitely-not-a-color" not in app.stylesheet.source[app._THEME_SOURCE_KEY].content
            )
            assert changed == []
            assert app.query_one(BrandBanner).palette == _THEME_PALETTES[ThemeStore.DEFAULT_NAME]
            ctx.log_sink.flush()
            events = [
                json.loads(line)["event"]
                for line in ctx.log_sink.path.read_text(encoding="utf-8").splitlines()
            ]
            assert events.count("app.theme.initial_failed") == 1
            assert events.count("app.theme.fallback_applied") == 1

            overlay.unlink()
            assert app.switch_theme("amber") is True
            await wait_until(
                lambda: (
                    ctx.initial_theme == "amber"
                    and app.query_one(BrandBanner).palette == _THEME_PALETTES["amber"]
                ),
                what="amber palette to reach the banner after overlay removal",
            )
            assert ctx.initial_theme == "amber"
    finally:
        subscription.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("variable", ["border", "foreground", "surface"])
async def test_overlay_with_an_invalid_palette_value_starts_with_carbon_and_new_folder_opens(
    app_context_factory: AppContextBuilder,
    tmp_path: Path,
    variable: str,
) -> None:
    """An overlay that gives a Textual palette name an invalid value is refused.

    Textual parses a widget's ``DEFAULT_CSS`` only when the class first mounts,
    and that CSS takes the overlay's value of a Textual palette name. The check
    must cover that CSS too: otherwise the app starts with the overlay and exits
    when the New folder dialog mounts.
    """
    from aws_tui.ui.widgets.file_operation_modals import FileNameModal

    overlay = tmp_path / "theme.tcss"
    overlay.write_text(f"${variable}: c26-not-a-colour;\n", encoding="utf-8")
    store = ThemeStore(user_themes_dir=tmp_path / "themes", user_overlay=overlay)
    ctx = app_context_factory(initial_theme="amber")
    ctx.theme_store = store
    app = AwsTuiApp(ctx)

    async with app.run_test(size=(120, 40)) as pilot:
        await wait_until(
            lambda: (
                (ctx.initial_theme == ThemeStore.DEFAULT_NAME)
                and (
                    app.stylesheet.source[app._THEME_SOURCE_KEY].content
                    == store.load_builtin(ThemeStore.DEFAULT_NAME)
                )
            ),
            what=f"the overlay with an invalid ${variable} to be refused at startup",
        )
        ctx.log_sink.flush()
        events = [
            json.loads(line)["event"]
            for line in ctx.log_sink.path.read_text(encoding="utf-8").splitlines()
        ]
        assert events.count("app.theme.initial_failed") == 1
        assert events.count("app.theme.fallback_applied") == 1

        await drain_workers(app)
        await pilot.press("n")
        await wait_until(
            lambda: isinstance(app.screen, FileNameModal),
            what="n to open the New folder dialog",
        )
        assert app.return_code is None
        assert app._crash_report is None


@pytest.mark.asyncio
async def test_initial_live_apply_failure_uses_packaged_fallback(
    app_context_factory: AppContextBuilder,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = app_context_factory(initial_theme="amber")
    app = AwsTuiApp(ctx)
    original_refresh = app.refresh_css
    refresh_calls = 0

    def fail_first_refresh(animate: bool = True) -> Any:
        nonlocal refresh_calls
        refresh_calls += 1
        if refresh_calls == 1:
            raise RuntimeError("forced startup apply failure")
        return original_refresh(animate)

    monkeypatch.setattr(app, "refresh_css", fail_first_refresh)

    async with app.run_test(size=(120, 40)) as _pilot:
        await wait_until(
            lambda: (
                (refresh_calls >= 3)
                and (ctx.initial_theme == ThemeStore.DEFAULT_NAME)
                and (
                    app.stylesheet.source[app._THEME_SOURCE_KEY].content
                    == ctx.theme_store.load_builtin(ThemeStore.DEFAULT_NAME)
                )
            ),
            what="startup CSS failure to apply the packaged fallback",
        )

        assert refresh_calls >= 3
        assert ctx.initial_theme == ThemeStore.DEFAULT_NAME
        assert app.stylesheet.source[app._THEME_SOURCE_KEY].content == ctx.theme_store.load_builtin(
            ThemeStore.DEFAULT_NAME
        )
        ctx.log_sink.flush()
        records = [
            json.loads(line) for line in ctx.log_sink.path.read_text(encoding="utf-8").splitlines()
        ]
        initial_failures = [
            record for record in records if record["event"] == "app.theme.initial_failed"
        ]
        assert len(initial_failures) == 1
        assert initial_failures[0]["stage"] == "apply"
        assert sum(record["event"] == "app.theme.fallback_applied" for record in records) == 1


@pytest.mark.asyncio
async def test_live_apply_failure_rolls_back_and_next_switch_succeeds(
    app_context_factory: AppContextBuilder,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = app_context_factory()
    app = AwsTuiApp(ctx)
    changed: list[str] = []
    subscription = ctx.hub.messages.subscribe(
        on_next=lambda message: (
            changed.append(message.name) if isinstance(message, ThemeChangedMessage) else None
        )
    )

    try:
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause()
            previous_stylesheet = app.stylesheet
            previous_sources = previous_stylesheet.source
            previous_theme_source = previous_sources[app._THEME_SOURCE_KEY]
            previous_theme = ctx.initial_theme
            original_refresh = app.refresh_css
            refresh_calls = 0

            def fail_first_refresh(animate: bool = True) -> Any:
                nonlocal refresh_calls
                refresh_calls += 1
                if refresh_calls == 1:
                    raise RuntimeError("forced live apply failure")
                return original_refresh(animate)

            monkeypatch.setattr(app, "refresh_css", fail_first_refresh)

            assert app.switch_theme("amber") is False
            await wait_until(
                lambda: any(
                    toast.model.id == "theme-switch-failed-amber"
                    for toast in ctx.root_vm.chrome.toast_stack.toasts
                ),
                what="failed live theme application to report its failure toast",
            )

            assert app.stylesheet is previous_stylesheet
            assert app.stylesheet.source is previous_sources
            assert app.stylesheet.source[app._THEME_SOURCE_KEY] is previous_theme_source
            assert ctx.initial_theme == previous_theme
            assert changed == []
            toast_ids = [toast.model.id for toast in ctx.root_vm.chrome.toast_stack.toasts]
            assert toast_ids.count("theme-switch-failed-amber") == 1
            assert "theme-changed-amber" not in toast_ids
            ctx.log_sink.flush()
            events = [
                json.loads(line)["event"]
                for line in ctx.log_sink.path.read_text(encoding="utf-8").splitlines()
            ]
            assert events.count("app.theme.switch_failed") == 1

            assert app.switch_theme("voidline") is True
            await wait_until(
                lambda: (
                    (ctx.initial_theme == "voidline")
                    and (changed == ["voidline"])
                    and (app.query_one(BrandBanner).palette == _THEME_PALETTES["voidline"])
                ),
                what="voidline theme change to publish and reach the banner",
            )
            assert ctx.initial_theme == "voidline"
            assert changed == ["voidline"]
            assert app.query_one(BrandBanner).palette == _THEME_PALETTES["voidline"]
    finally:
        subscription.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("theme", ["carbon", "github-light"])
async def test_widget_css_palette_names_take_the_theme_values(
    app_context_factory: AppContextBuilder, theme: str
) -> None:
    """Widget CSS that names ``$accent`` or ``$error`` shows the theme's colour.

    Widget ``DEFAULT_CSS`` is parsed with Textual's palette. A theme that defines
    a variable of the same name still changes it there, because Textual's parser
    copies its variable table shallowly and a definition extends the shared token
    list. The overlay maps ``$error`` to the theme's ``$danger``. Many dialog
    titles, errors and focus states depend on this, and no snapshot shows them,
    so this test fails if a Textual upgrade gives widget CSS Textual's own orange
    and red again.
    """
    import re
    from types import SimpleNamespace

    from textual.containers import Vertical
    from textual.screen import ModalScreen
    from textual.widgets import Static

    from aws_tui.ui.widgets.file_operation_modals import FileNameModal
    from aws_tui.ui.widgets.first_run import ConnectionChoice

    css = ThemeStore().load_builtin(theme)

    def defined(name: str) -> Color:
        found = re.search(rf"^\${name}:\s*(#[0-9a-fA-F]{{6}});", css, flags=re.MULTILINE)
        assert found is not None, name
        return Color.parse(found.group(1))

    class Choices(ModalScreen[None]):
        def compose(self):  # type: ignore[no-untyped-def]
            with Vertical():
                yield ConnectionChoice(connection=SimpleNamespace(name="dev", source="config"))

    ctx = app_context_factory()
    app = AwsTuiApp(ctx)
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        assert app.switch_theme(theme)
        palette = app.get_css_variables()
        assert defined("accent") != Color.parse(palette["accent"])
        assert defined("danger") != Color.parse(palette["error"])

        modal = FileNameModal(title="New folder", location="local · /synthetic", initial="")
        await app.push_screen(modal)
        error = modal.query_one("#file-name-error", Static)
        await wait_until(lambda: error.is_mounted, what="the error line to mount")
        assert error.styles.color == defined("danger")

        modal.dismiss()
        await wait_until(lambda: len(app.screen_stack) == 1, what="the name prompt to close")
        choices = Choices()
        await app.push_screen(choices)
        choice = choices.query_one(ConnectionChoice)
        choice.focus()
        await wait_until(lambda: choice.has_focus, what="the connection choice to take focus")
        await pilot.pause()
        assert choice.styles.color == defined("accent")
