"""The catalog owns metadata; projection preserves unavailable diagnostics."""

from dataclasses import FrozenInstanceError

import pytest

from aws_tui.app import AwsTuiApp
from aws_tui.composition import build_app_context
from aws_tui.vm.chrome.action_catalog import (
    ACTION_SPECS,
    ActionSpec,
    format_effective_keys,
    project_actions,
    scope_label,
)


def assert_catalog_coverage(app: AwsTuiApp) -> None:
    by_id = {spec.id: spec for spec in ACTION_SPECS}
    assert len(by_id) == len(ACTION_SPECS)
    assert set(by_id) == set(app._actions.known_actions())
    bindings = app.app_ctx.keymap_store.all()
    for action_id, spec in by_id.items():
        assert spec.label.strip()
        assert spec.category.strip()
        if spec.key_source == "keymap":
            assert action_id in bindings
            expected = app.app_ctx.keymap_store.resolve(action_id)
        else:
            assert action_id not in bindings
            expected = ()
        row = project_actions(
            (spec,),
            registered_ids=frozenset({action_id}),
            bindings=bindings,
            active_service_id=None,
            unavailable_reasons={},
        )[0]
        assert row.effective_keys == expected


def test_complete_actual_app_catalog(tmp_path):
    ctx = build_app_context(config_dir=tmp_path, cache_dir=tmp_path, demo=True)
    try:
        assert_catalog_coverage(AwsTuiApp(ctx))
    finally:
        ctx.root_vm.dispose()
        ctx.log_sink.close()


def test_all_sql_authoring_commands_are_discoverable_and_remappable(tmp_path):
    from aws_tui.infra.keymap_store import KeymapStore

    expected = {
        "athena.sql_authoring",
        "athena.complete",
        "athena.format_sql",
        "athena.open_sql",
        "athena.save_sql",
        "athena.save_sql_as",
        "athena.insert_snippet",
        "athena.save_snippet",
    }
    assert expected <= {spec.id for spec in ACTION_SPECS}
    keymap = KeymapStore(overlay={"athena.format_sql": "ctrl+alt+h"})
    assert keymap.resolve("athena.format_sql") == ("ctrl+alt+h",)


@pytest.mark.parametrize(
    ("registered", "active", "reasons", "expected"),
    [
        (frozenset(), "athena", {"x": "busy"}, "handler_missing"),
        (frozenset({"x"}), "glue", {"x": "busy"}, "service_inactive"),
        (frozenset({"x"}), "athena", {"x": "busy"}, "busy"),
        (frozenset({"x"}), "athena", {}, None),
    ],
)
def test_reason_precedence_and_retention(registered, active, reasons, expected):
    spec = ActionSpec("x", "Query", "Athena", service_ids=frozenset({"athena"}))
    rows = project_actions(
        (spec,),
        registered_ids=registered,
        bindings={"x": ("ctrl+g",)},
        active_service_id=active,
        unavailable_reasons=reasons,
    )
    assert len(rows) == 1
    assert rows[0].availability_reason == expected
    assert rows[0].available is (expected is None)
    assert rows[0].effective_keys == ("ctrl+g",)
    with pytest.raises(FrozenInstanceError):
        rows[0].label = "changed"


def test_required_binding_and_explicit_unbound():
    with pytest.raises(KeyError):
        project_actions(
            (ActionSpec("x", "Label", "App"),),
            registered_ids=frozenset({"x"}),
            bindings={},
            active_service_id=None,
            unavailable_reasons={},
        )
    row = project_actions(
        (ActionSpec("x", "Label", "App", key_source="unbound"),),
        registered_ids=frozenset({"x"}),
        bindings={"x": ("g",)},
        active_service_id=None,
        unavailable_reasons={},
    )[0]
    assert row.effective_keys == ()


@pytest.mark.parametrize(
    ("keys", "expected"),
    [
        ((), "Unbound"),
        (("CTRL+SHIFT+ENTER", "Alt+g", "G"), "Ctrl+Shift+Enter / Alt+g / G"),
        (("escape", "tab", "left", "question_mark"), "Esc / Tab / ← / ?"),
    ],
)
def test_format_keys(keys, expected):
    assert format_effective_keys(keys) == expected


def test_scope_format():
    assert scope_label(frozenset(), "s3") == "Global"
    assert scope_label(frozenset({"s3", "athena"}), "athena") == "Athena"


def test_mark_and_move_labels_say_the_mark_toggles():
    """The palette and Help said "Extend selection up/down".

    Shift+Up and Shift+Down toggle the mark on the row the cursor leaves, so
    moving back over marked rows unmarks them; nothing extends.
    """
    labels = {spec.id: spec.label for spec in ACTION_SPECS}

    assert labels["pane.mark_up"] == "Toggle mark and move up"
    assert labels["pane.mark_down"] == "Toggle mark and move down"


def _rendered_chips() -> list[tuple[str, str]]:
    from aws_tui.vm.chrome.hint_legend_vm import (
        _ACTION_LABELS,
        _GLOBAL_ACTIONS,
        _SERVICE_ACTIONS,
    )

    ids = {*_GLOBAL_ACTIONS, *(a for actions in _SERVICE_ACTIONS.values() for a in actions)}
    ids.discard("app.command_palette")  # its chip opens the palette itself
    return sorted((_ACTION_LABELS[a], a) for a in ids if a in _ACTION_LABELS)


@pytest.mark.parametrize(("query", "action_id"), _rendered_chips())
def test_the_palette_finds_every_action_by_its_commands_legend_chip(
    query: str, action_id: str
) -> None:
    """The chips said run, stop, themes or switch app; the palette search found none of them."""
    from vmx import NULL_DISPATCHER

    from aws_tui.vm.chrome.command_palette_vm import CommandPaletteVM, PaletteEntry
    from tests.helpers import new_hub

    palette = CommandPaletteVM(hub=new_hub(), dispatcher=NULL_DISPATCHER)
    palette.construct()
    for spec in ACTION_SPECS:
        entry = PaletteEntry(
            id=spec.id, label=spec.label, category=spec.category, keywords=spec.keywords
        )
        palette.register_entry(entry, lambda: None)
    palette.open_command.execute()
    palette.filter_text = query

    assert action_id in {row.id for row in palette.filtered_entries}
    palette.dispose()
