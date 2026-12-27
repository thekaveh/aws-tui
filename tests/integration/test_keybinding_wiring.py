"""Keystone wiring: the App installs BindingResolver-materialized bindings.

Guards that routing bindings through KeymapStore + BindingResolver +
ActionRegistry preserves dispatch targets while ``[keybindings]`` overlays
take effect. Bare printable keys yield to editors; modified and named keys
retain priority routing.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from textual.widgets import TextArea
from vmx import NULL_DISPATCHER, Message, MessageHub

from aws_tui.app import _MODAL_ROUTED_ACTIONS, AwsTuiApp
from aws_tui.composition import build_app_context
from aws_tui.domain.data_catalog import TableFormat
from aws_tui.infra.keymap_store import KeymapStore
from aws_tui.ui.widgets.athena.page import AthenaPage
from aws_tui.ui.widgets.command_palette import CommandPalette
from aws_tui.ui.widgets.help_modal import HelpModal
from aws_tui.vm.chrome.action_catalog import ACTION_SPECS
from aws_tui.vm.glue.iceberg_vm import GlueIcebergVM
from aws_tui.vm.messages import OpenAthenaTableRequest
from tests.helpers import focus_and_settle, seed_athena_sql, wait_until
from tests.integration.test_glue_page import open_service
from tests.unit.vm.glue.test_iceberg_vm import ICEBERG_REF, RecordingInspector

# The full set the App must install under the default keymap: our
# resolver-materialized bindings (dispatch form, Textual key names) plus
# Textual's built-in ctrl+q (alt-quit) and ctrl+p (command palette) that
# survive super().__init__(). (key, action, show, priority).
_EXPECTED: set[tuple[str, str, bool, bool]] = {
    ("q", "dispatch('app.quit')", True, False),
    ("ctrl+c", "dispatch('app.quit')", False, False),
    ("tab", "dispatch('pane.switch_focus')", True, True),
    ("shift+tab", "dispatch('pane.switch_focus_back')", False, True),
    ("up", "dispatch('pane.move_up')", True, True),
    ("k", "dispatch('pane.move_up')", False, False),
    ("down", "dispatch('pane.move_down')", True, True),
    ("j", "dispatch('pane.move_down')", False, False),
    ("enter", "dispatch('pane.descend')", True, True),
    ("backspace", "dispatch('pane.ascend')", True, True),
    ("left", "dispatch('pane.modal_left')", False, False),
    ("right", "dispatch('pane.modal_right')", False, False),
    ("r", "dispatch('pane.refresh')", True, False),
    ("a", "dispatch('auth.authenticate', 'a')", False, False),
    ("question_mark", "dispatch('app.help')", True, False),
    ("colon", "dispatch('app.command_palette')", True, False),
    ("ctrl+k", "dispatch('app.command_palette')", False, True),
    ("ctrl+t", "dispatch('app.transfer_history')", False, True),
    ("t", "dispatch('app.themes')", True, False),
    ("T", "dispatch('app.cycle_theme')", True, False),
    ("comma", "dispatch('app.open_settings')", True, False),
    ("c", "dispatch('pane.copy')", True, False),
    ("m", "dispatch('pane.move')", False, False),
    ("n", "dispatch('pane.new')", False, False),
    ("p", "dispatch('pane.copy_entry_path')", True, False),
    ("P", "dispatch('pane.copy_path')", True, False),
    ("d", "dispatch('pane.delete')", True, False),
    ("S", "dispatch('app.swap_source')", True, False),
    ("A", "dispatch('emr.next_application')", True, False),
    ("c", "dispatch('emr.clone')", False, False),
    ("N", "dispatch('emr.new_job')", False, False),
    ("U", "dispatch('emr.dashboard.open')", False, False),
    ("alt+u", "dispatch('emr.dashboard.copy')", False, True),
    ("x", "dispatch('emr.cancel')", False, False),
    ("f", "dispatch('emr.logs.filter')", False, False),
    ("ctrl+s", "dispatch('emr.logs.source')", False, True),
    ("alt+ctrl+l", "dispatch('emr.logs.follow')", False, True),
    ("1", "dispatch('glue.catalog')", False, False),
    ("2", "dispatch('glue.jobs')", False, False),
    ("3", "dispatch('glue.crawlers')", False, False),
    ("F", "dispatch('glue.choose_run_state')", False, False),
    ("G", "dispatch('glue.choose_crawler_state')", False, False),
    ("y", "dispatch('glue.copy_table_ref')", False, False),
    ("Q", "dispatch('glue.query_in_athena')", False, False),
    ("V", "dispatch('glue.time_travel_in_athena')", False, False),
    ("l", "dispatch('glue.load_more', 'l')", False, False),
    ("1", "dispatch('athena.query')", False, False),
    ("2", "dispatch('athena.history')", False, False),
    ("3", "dispatch('athena.results')", False, False),
    ("4", "dispatch('athena.saved')", False, False),
    ("W", "dispatch('athena.choose_workgroup')", False, False),
    ("C", "dispatch('athena.choose_catalog')", False, False),
    ("D", "dispatch('athena.choose_database')", False, False),
    ("i", "dispatch('athena.insert_table_ref')", False, False),
    ("ctrl+enter", "dispatch('athena.execute')", False, True),
    ("escape", "dispatch('athena.cancel')", False, False),
    ("l", "dispatch('athena.load_more', 'l')", False, False),
    ("alt+enter", "dispatch('athena.inspect_cell')", False, True),
    ("alt+c", "dispatch('athena.copy_cell')", False, True),
    ("alt+shift+c", "dispatch('athena.copy_row')", False, True),
    ("alt+f", "dispatch('athena.filter_results')", False, True),
    ("alt+s", "dispatch('athena.sort_results')", False, True),
    ("alt+r", "dispatch('athena.reset_results')", False, True),
    ("alt+x", "dispatch('athena.export_results')", False, True),
    ("alt+e", "dispatch('athena.sql_authoring')", False, True),
    ("ctrl+space", "dispatch('athena.complete')", False, True),
    ("alt+ctrl+f", "dispatch('athena.format_sql')", False, True),
    ("alt+ctrl+o", "dispatch('athena.open_sql')", False, True),
    ("alt+ctrl+s", "dispatch('athena.save_sql')", False, True),
    ("alt+ctrl+shift+s", "dispatch('athena.save_sql_as')", False, True),
    ("shift+up", "dispatch('pane.mark_up')", False, False),
    ("shift+down", "dispatch('pane.mark_down')", False, False),
    ("space", "dispatch('pane.quick_look', 'space')", False, False),
    ("ctrl+o", "dispatch('pane.object_details')", False, True),
    ("ctrl+g", "dispatch('glue.compare_tables')", False, True),
    ("v", "dispatch('pane.enter_multiselect')", False, False),
    ("space", "dispatch('pane.toggle_select', 'space')", False, False),
    ("a", "dispatch('pane.select_all', 'a')", False, False),
    ("u", "dispatch('pane.clear_selection')", False, False),
    ("ctrl+v", "dispatch('pane.exit_multiselect')", False, False),
    ("ctrl+q", "quit", False, True),
    ("ctrl+p", "dispatch('pane.fuzzy_find')", False, False),
    ("slash", "dispatch('pane.filter')", False, False),
}


def _installed(app: AwsTuiApp) -> set[tuple[str, str, bool, bool]]:
    out: set[tuple[str, str, bool, bool]] = set()
    for key, binds in app._bindings.key_to_bindings.items():
        for b in binds:
            out.add((key, b.action, b.show, b.priority))
    return out


def test_default_bindings_match_runtime_contract(app_context_factory) -> None:  # type: ignore[no-untyped-def]
    app = AwsTuiApp(app_context_factory())
    assert _installed(app) == _EXPECTED


def test_file_mutation_keys_have_registered_handlers(app_context_factory) -> None:  # type: ignore[no-untyped-def]
    app = AwsTuiApp(app_context_factory())
    for key, action in (("m", "pane.move"), ("n", "pane.new")):
        assert app._actions.has(action)
        assert (key, f"dispatch('{action}')", False, False) in _installed(app)


def test_auth_recovery_has_durable_key_and_palette_entry(app_context_factory) -> None:  # type: ignore[no-untyped-def]
    app = AwsTuiApp(app_context_factory())

    assert ("a", "dispatch('auth.authenticate', 'a')", False, False) in _installed(app)
    assert any(
        entry.id == "auth.authenticate" and entry.label == "Retry active source credentials"
        for entry in ACTION_SPECS
    )


def test_printable_selector_bindings_yield_to_athena_editor(app_context_factory) -> None:  # type: ignore[no-untyped-def]
    app = AwsTuiApp(app_context_factory())
    installed = _installed(app)

    for key, action_id in (
        ("F", "glue.choose_run_state"),
        ("G", "glue.choose_crawler_state"),
        ("W", "athena.choose_workgroup"),
        ("C", "athena.choose_catalog"),
        ("D", "athena.choose_database"),
        ("i", "athena.insert_table_ref"),
    ):
        assert (key, f"dispatch('{action_id}')", False, False) in installed


def test_dispatch_invokes_registered_handler(app_context_factory) -> None:  # type: ignore[no-untyped-def]
    app = AwsTuiApp(app_context_factory())
    calls: list[str] = []
    app._actions.register("pane.copy", lambda: calls.append("copy"))
    app.action_dispatch("pane.copy")
    assert calls == ["copy"]


@pytest.mark.asyncio
async def test_app_routes_emr_log_focus_actions_to_the_page(
    app_context_factory,
) -> None:  # type: ignore[no-untyped-def]
    app = AwsTuiApp(app_context_factory())
    adjacent: list[int] = []
    filters: list[str] = []

    page = SimpleNamespace(
        select_adjacent_log_file=lambda delta: adjacent.append(delta) or True,
        open_focused_log_filter=lambda: filters.append("open") or True,
    )
    app._emr_page = lambda: page  # type: ignore[method-assign,return-value]

    await app.action_modal_left_or_ascend()
    app.action_modal_right()
    app.action_filter_emr_logs()

    assert adjacent == [-1, 1]
    assert filters == ["open"]


@pytest.mark.asyncio
async def test_priority_binding_does_not_dispatch_behind_modal(app_context_factory) -> None:  # type: ignore[no-untyped-def]
    app = AwsTuiApp(app_context_factory())
    calls: list[str] = []
    app._actions.register("athena.execute", lambda: calls.append("execute"))

    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.press("question_mark")
        await wait_until(
            lambda: isinstance(app.screen, HelpModal),
            what="help modal to open before execution shortcut",
        )
        assert isinstance(app.screen, HelpModal)

        await pilot.press("ctrl+enter")
        # Deliver the shortcut before checking that the modal blocked execution.
        await pilot.pause()

        assert calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["q", "ctrl+c"])
async def test_quit_keys_dispatch_through_action_registry(
    app_context_factory,  # type: ignore[no-untyped-def]
    key: str,
) -> None:
    app = AwsTuiApp(app_context_factory())
    calls: list[str] = []
    app._actions.register("app.quit", lambda: calls.append("quit"))

    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.press(key)
        await wait_until(
            lambda: calls == ["quit"],
            what="quit shortcut to dispatch through the registry",
        )

        assert calls == ["quit"]


@pytest.mark.asyncio
async def test_quit_is_the_one_action_that_survives_a_modal(app_context_factory) -> None:  # type: ignore[no-untyped-def]
    """No modal state may be unquittable.

    ``action_dispatch`` deliberately drops every action while a screen sits
    on the stack, so the page behind the overlay cannot be mutated by a
    stray shortcut. ``app.quit`` is the ESCAPE HATCH exception: a modal that
    cannot be dismissed — e.g. one wedged by a deferred focus projection
    landing in its ``focused`` — used to take the whole app down with it,
    because ``q`` and ``ctrl+c`` both dispatch ``app.quit`` and both
    returned ``None``. Every other action must stay gated exactly as before.
    """
    app = AwsTuiApp(app_context_factory())
    quit_calls: list[str] = []
    gated_calls: list[str] = []
    app._actions.register("app.quit", lambda: quit_calls.append("quit"))
    app._actions.register("app.themes", lambda: gated_calls.append("themes"))

    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.press("question_mark")
        await wait_until(
            lambda: (isinstance(app.screen, HelpModal)) and (len(app.screen_stack) > 1),
            what="help modal to open on the screen stack",
        )
        assert isinstance(app.screen, HelpModal)
        assert len(app.screen_stack) > 1

        app.action_dispatch("app.themes")
        app.action_dispatch("app.quit")
        await wait_until(
            lambda: (gated_calls == []) and (quit_calls == ["quit"]),
            what="quit to dispatch while theme action remains gated",
        )

        assert gated_calls == []
        assert quit_calls == ["quit"]


def test_modal_routed_actions_are_the_pane_ring_plus_quit() -> None:
    """Pin the gate's membership.

    Widening this set is a UX decision, not an implementation detail: every
    id here stays live while a modal is open. The pane ring is here because
    the App hand-forwards those keys into the modal
    (``docs/keybindings.md`` §4); ``app.quit`` is here as the escape hatch.
    """
    expected = {
        "app.quit",
        "pane.switch_focus",
        "pane.switch_focus_back",
        "pane.move_up",
        "pane.move_down",
        "pane.descend",
        "pane.ascend",
        "pane.modal_left",
        "pane.modal_right",
    }
    assert set(_MODAL_ROUTED_ACTIONS) == expected


@pytest.mark.asyncio
async def test_global_v_dispatch_uses_active_snapshot_action_guard(
    app_context_factory,  # type: ignore[no-untyped-def]
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = app_context_factory()
    hub: MessageHub[Message] = MessageHub()
    inspector = RecordingInspector()
    iceberg = GlueIcebergVM(
        inspector=inspector,
        hub=hub,
        dispatcher=NULL_DISPATCHER,
    )
    iceberg.construct()
    await iceberg.bind_table(ICEBERG_REF, table_format=TableFormat.ICEBERG)
    await iceberg.select_view("snapshots")
    assert iceberg.select_snapshot(43)
    page = SimpleNamespace(
        vm=SimpleNamespace(
            actions_available=True,
            time_travel_in_athena=iceberg.time_travel_in_athena,
        )
    )
    received: list[OpenAthenaTableRequest] = []
    subscription = hub.messages.subscribe(
        on_next=lambda message: (
            received.append(message) if isinstance(message, OpenAthenaTableRequest) else None
        )
    )
    app = AwsTuiApp(ctx)

    async with app.run_test(size=(100, 30)) as pilot:
        monkeypatch.setattr(app, "_glue_page", lambda: page)
        assert ("V", "dispatch('glue.time_travel_in_athena')", False, False) in _installed(app)

        await pilot.press("V")
        await wait_until(
            lambda: received == [OpenAthenaTableRequest(table_ref=ICEBERG_REF, snapshot_id=43)],
            what="snapshot shortcut to publish the selected Iceberg request",
        )
        assert received == [OpenAthenaTableRequest(table_ref=ICEBERG_REF, snapshot_id=43)]

        await iceberg.select_view("history")
        await pilot.press("V")
        await wait_until(
            lambda: any(
                toast.model.id == "glue-athena-snapshot-unavailable"
                for toast in ctx.root_vm.chrome.toast_stack.toasts
            ),
            what="unavailable snapshot advisory to arrive",
        )

        assert received == [OpenAthenaTableRequest(table_ref=ICEBERG_REF, snapshot_id=43)]
        assert ctx.root_vm.chrome.toast_stack.toasts[-1].model.id == (
            "glue-athena-snapshot-unavailable"
        )

    subscription.dispose()
    iceberg.dispose()


def test_overlay_remaps_a_handled_action() -> None:
    from aws_tui.infra.keymap_store import KeymapStore
    from aws_tui.ui.actions import ActionRegistry
    from aws_tui.ui.bindings import BindingResolver

    keymap = KeymapStore(overlay={"pane.copy": "ctrl+y"})
    actions = ActionRegistry()
    actions.register("pane.copy", lambda: None)
    resolver = BindingResolver(keymap=keymap, actions=actions)
    keys = {b.key for b in resolver.to_textual_bindings()}
    assert "ctrl+y" in keys
    assert "c" not in keys


def test_config_overlay_reaches_live_textual_bindings(tmp_path: Path) -> None:
    config_dir = tmp_path / "config"
    cache_dir = tmp_path / "cache"
    config_dir.mkdir()
    cache_dir.mkdir()
    (config_dir / "config.toml").write_text(
        "[keybindings]\n"
        '"pane.copy" = "ctrl+y"\n'
        '"pane.delete" = []\n'
        '"emr.clone" = "ctrl+g"\n'
        '"glue.compare_tables" = []\n'
        '"emr.logs.filter" = "ctrl+f"\n',
        encoding="utf-8",
    )
    ctx = build_app_context(config_dir=config_dir, cache_dir=cache_dir)
    try:
        app = AwsTuiApp(ctx)
        installed = _installed(app)
        assert ("ctrl+y", "dispatch('pane.copy')", True, True) in installed
        assert not any(
            key == "c" and action == "dispatch('pane.copy')" for key, action, _, _ in installed
        )
        assert not any(action == "dispatch('pane.delete')" for _, action, _, _ in installed)
        assert ("ctrl+g", "dispatch('emr.clone')", False, True) in installed
        assert ("ctrl+f", "dispatch('emr.logs.filter')", False, True) in installed
        assert not any(
            key == "f" and action == "dispatch('emr.logs.filter')"
            for key, action, _, _ in installed
        )
        assert ctx.keymap_store.resolve("pane.copy") == ("ctrl+y",)
        assert ctx.root_vm.chrome.hint_legend._keymap is ctx.keymap_store
    finally:
        ctx.root_vm.dispose()
        ctx.log_sink.close()


@pytest.mark.asyncio
async def test_config_overlay_dispatches_the_registered_action_once(
    tmp_path: Path,
) -> None:
    config_dir = tmp_path / "config"
    cache_dir = tmp_path / "cache"
    config_dir.mkdir()
    cache_dir.mkdir()
    (config_dir / "config.toml").write_text(
        '[keybindings]\n"pane.copy" = "ctrl+y"\n',
        encoding="utf-8",
    )
    ctx = build_app_context(config_dir=config_dir, cache_dir=cache_dir)
    app = AwsTuiApp(ctx)
    calls: list[str] = []
    app._actions.register("pane.copy", lambda: calls.append("copy"))

    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.press("ctrl+y")
        # The spy appends synchronously during key dispatch; deliver any extra
        # messages before checking that it ran exactly once after teardown.
        await pilot.pause()

    assert calls == ["copy"]


@pytest.mark.asyncio
async def test_priority_tab_binding_fires_at_runtime(app_context_factory) -> None:  # type: ignore[no-untyped-def]
    # The "Tab does nothing" regression: without priority, Textual's Screen
    # consumes tab for focus traversal before the App binding fires. Pressing
    # tab must reach our dispatch -> switch_focus handler, proving the priority
    # binding is installed AND honored at runtime.
    app = AwsTuiApp(app_context_factory())
    calls: list[str] = []
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        app._actions.register("pane.switch_focus", lambda: calls.append("tab"))
        await pilot.press("tab")
        # The spy appends synchronously during key dispatch; deliver any extra
        # messages before checking that it ran exactly once after teardown.
        await pilot.pause()
    assert calls == ["tab"]


def test_ctrl_g_overlay_requires_explicitly_freeing_comparison_key() -> None:
    from aws_tui.infra.keymap_store import KeybindingCollision, KeymapStore

    with pytest.raises(KeybindingCollision, match=r"emr\.clone.*glue\.compare_tables"):
        KeymapStore(overlay={"emr.clone": "ctrl+g"})
    disabled = KeymapStore(overlay={"emr.clone": "ctrl+g", "glue.compare_tables": []})
    assert disabled.resolve("emr.clone") == ("ctrl+g",)
    assert disabled.resolve("glue.compare_tables") == ()
    remapped = KeymapStore(overlay={"emr.clone": "ctrl+g", "glue.compare_tables": "alt+g"})
    assert remapped.resolve("emr.clone") == ("ctrl+g",)
    assert remapped.resolve("glue.compare_tables") == ("alt+g",)


@pytest.mark.asyncio
async def test_ctrl_p_opens_no_palette_when_fuzzy_find_is_remapped(app_context_factory) -> None:  # type: ignore[no-untyped-def]
    """Textual's Ctrl+P must not survive when the keymap moves fuzzy find off it."""
    keymap = KeymapStore(overlay={"pane.fuzzy_find": "ctrl+f"})
    app = AwsTuiApp(app_context_factory(keymap=keymap))

    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.press("ctrl+p")
        assert not any(isinstance(screen, CommandPalette) for screen in app.screen_stack)

    assert all(key != "ctrl+p" for key, *_ in _installed(app))


def _quit_hints(ctx) -> list[str]:  # type: ignore[no-untyped-def]
    return [
        toast.model.text
        for toast in ctx.root_vm.chrome.toast_stack.toasts
        if toast.model.id == "quit-from-text-field"
    ]


@pytest.mark.asyncio
async def test_ctrl_c_in_a_text_field_shows_the_quit_hint_and_keeps_running(tmp_path: Path) -> None:
    """Ctrl+C with nothing selected is Textual's copy, which a field skips. It must not quit."""
    ctx = build_app_context(config_dir=tmp_path / "config", cache_dir=tmp_path / "cache", demo=True)
    app = AwsTuiApp(ctx)

    async with app.run_test(size=(120, 40)) as pilot:
        await open_service(ctx, pilot, "athena")
        editor = app.query_one(AthenaPage).query_one("#athena-editor", TextArea)
        await focus_and_settle(editor, require_focusable=True)
        assert app.focused is editor
        await pilot.press("ctrl+c")
        await wait_until(lambda: bool(_quit_hints(ctx)), what="the quit hint for a text field")
        assert "press q to quit" in _quit_hints(ctx)[-1]
        assert app.is_running


@pytest.mark.asyncio
async def test_ctrl_c_with_selected_text_copies_and_does_not_quit(tmp_path: Path) -> None:
    ctx = build_app_context(config_dir=tmp_path / "config", cache_dir=tmp_path / "cache", demo=True)
    app = AwsTuiApp(ctx)

    async with app.run_test(size=(120, 40)) as pilot:
        await open_service(ctx, pilot, "athena")
        page = app.query_one(AthenaPage)
        editor = page.query_one("#athena-editor", TextArea)
        await focus_and_settle(editor, require_focusable=True)
        await seed_athena_sql(pilot, page.vm.query, editor, "SELECT 1")
        editor.select_all()
        assert editor.selected_text == "SELECT 1"
        await pilot.press("ctrl+c")
        assert app.is_running
        assert _quit_hints(ctx) == []
