"""Unit tests for KeymapStore."""

from __future__ import annotations

import string
from itertools import combinations

import pytest
from textual import events
from textual._xterm_parser import XTermParser
from textual.binding import BindingsMap

from aws_tui.infra.keymap_store import (
    InvalidKeybinding,
    KeymapStore,
    UnknownAction,
    textual_key_name,
)

_APPROVED_ALIAS_PAIRS = (
    ("pane.quick_look", "pane.toggle_select"),
    ("auth.authenticate", "pane.select_all"),
    ("emr.clone", "pane.copy"),
    ("athena.query", "glue.catalog"),
    ("athena.history", "glue.jobs"),
    ("athena.results", "glue.crawlers"),
    ("athena.load_more", "glue.load_more"),
)


@pytest.mark.parametrize(
    ("configured", "sequence"),
    [
        ("ctrl+alt+f", "\x1b[102;7u"),
        ("ctrl+alt+o", "\x1b[111;7u"),
        ("ctrl+alt+s", "\x1b[115;7u"),
        ("ctrl+alt+shift+s", "\x1b[115;8u"),
    ],
)
def test_modifier_order_matches_actual_terminal_parser(configured, sequence):
    token = next(token for token in XTermParser().feed(sequence) if isinstance(token, events.Key))
    assert textual_key_name(configured) == token.key


def test_reordered_modifiers_cannot_bypass_overlay_collision_detection():
    from aws_tui.infra.keymap_store import KeybindingCollision

    with pytest.raises(KeybindingCollision):
        KeymapStore(overlay={"athena.format_sql": "alt+ctrl+s"})


class TestDefaults:
    def test_object_details_has_unique_default_and_can_be_remapped(self) -> None:
        assert KeymapStore().resolve("pane.object_details") == ("ctrl+o",)
        assert KeymapStore(overlay={"pane.object_details": "ctrl+e"}).resolve(
            "pane.object_details"
        ) == ("ctrl+e",)

    def test_resolve_quit_default(self) -> None:
        store = KeymapStore()
        assert store.resolve("app.quit") == ("q", "ctrl+c")

    def test_resolve_command_palette_default(self) -> None:
        store = KeymapStore()
        assert store.resolve("app.command_palette") == (":", "ctrl+k")

    def test_emr_next_application_has_dedicated_binding(self) -> None:
        store = KeymapStore()
        assert store.resolve("app.swap_source") == ("S",)
        assert store.resolve("emr.next_application") == ("A",)

    def test_glue_views_have_dedicated_number_bindings(self) -> None:
        store = KeymapStore()
        assert store.resolve("glue.catalog") == ("1",)
        assert store.resolve("glue.jobs") == ("2",)
        assert store.resolve("glue.crawlers") == ("3",)
        assert store.resolve("glue.time_travel_in_athena") == ("V",)

    def test_glue_query_in_athena_has_a_dedicated_binding(self) -> None:
        store = KeymapStore()
        assert store.resolve("glue.query_in_athena") == ("Q",)

    def test_resolve_glue_load_more_default(self) -> None:
        assert KeymapStore().resolve("glue.load_more") == ("l",)

    def test_athena_controls_have_dedicated_bindings(self) -> None:
        store = KeymapStore()
        assert store.resolve("athena.query") == ("1",)
        assert store.resolve("athena.history") == ("2",)
        assert store.resolve("athena.results") == ("3",)
        assert store.resolve("athena.saved") == ("4",)
        assert store.resolve("athena.execute") == ("ctrl+enter",)
        assert store.resolve("athena.cancel") == ("escape",)

    def test_vi_navigation_defaults_match_live_app_bindings(self) -> None:
        store = KeymapStore()
        assert store.resolve("pane.move_up") == ("up", "k")
        assert store.resolve("pane.move_down") == ("down", "j")

    def test_default_bindings_reproduce_runtime_keys(self) -> None:
        d = KeymapStore().all()
        assert d["app.help"] == ("?",)
        assert d["app.command_palette"] == (":", "ctrl+k")  # ":" back on the palette
        assert d["pane.ascend"] == ("backspace",)  # "left" split out
        assert d["pane.modal_left"] == ("left",)
        assert d["pane.modal_right"] == ("right",)
        assert d["app.open_settings"] == (",",)
        assert d["pane.mark_up"] == ("shift+up",)
        assert d["pane.mark_down"] == ("shift+down",)

    def test_unknown_action_raises(self) -> None:
        store = KeymapStore()
        with pytest.raises(UnknownAction):
            store.resolve("nope.notreal")

    def test_all_returns_all_defaults(self) -> None:
        store = KeymapStore()
        all_bindings = store.all()
        # Spot-check a handful of known actions from spec §4.2.
        assert "app.quit" in all_bindings
        assert "pane.copy" in all_bindings
        assert "modal.cancel" not in all_bindings
        # And the full set should match DEFAULT_BINDINGS exactly when
        # there's no overlay.
        assert set(all_bindings) == set(KeymapStore.DEFAULT_BINDINGS)


class TestOverlay:
    def test_overlay_single_key_replaces_defaults(self) -> None:
        store = KeymapStore(overlay={"app.quit": "ctrl+d"})
        assert store.resolve("app.quit") == ("ctrl+d",)

    def test_overlay_list_keys_replaces_defaults(self) -> None:
        store = KeymapStore(overlay={"pane.copy": ["c", "ctrl+y"]})
        assert store.resolve("pane.copy") == ("c", "ctrl+y")

    @pytest.mark.parametrize(
        "keys",
        ["", "   ", " q", "q ", "q,y", ["q", ""], ["ctrl+y", " q"]],
    )
    def test_overlay_rejects_malformed_key_tokens(self, keys: str | list[str]) -> None:
        with pytest.raises(ValueError, match="invalid keybinding"):
            KeymapStore(overlay={"pane.copy": keys})

    def test_empty_key_list_remains_an_intentional_disable(self) -> None:
        assert KeymapStore(overlay={"pane.copy": []}).resolve("pane.copy") == ()

    def test_approved_alias_allowlist_matches_all_default_collision_pairs(self) -> None:
        actions_by_key: dict[str, set[str]] = {}
        for action, keys in KeymapStore.DEFAULT_BINDINGS.items():
            for key in keys:
                actions_by_key.setdefault(textual_key_name(key), set()).add(action)
        default_pairs = frozenset(
            pair for actions in actions_by_key.values() for pair in combinations(sorted(actions), 2)
        )

        assert frozenset(_APPROVED_ALIAS_PAIRS) == default_pairs
        assert default_pairs == KeymapStore.APPROVED_ALIAS_PAIRS

    @pytest.mark.parametrize(("left", "right"), _APPROVED_ALIAS_PAIRS)
    def test_overlay_can_remap_approved_alias_pair_to_another_key(
        self,
        left: str,
        right: str,
    ) -> None:
        store = KeymapStore(overlay={left: "7", right: "7"})

        assert store.resolve(left) == ("7",)
        assert store.resolve(right) == ("7",)

    def test_overlay_rejects_textual_equivalent_key_names(self) -> None:
        with pytest.raises(
            ValueError,
            match=r"'colon'.*'app\.command_palette'.*'pane\.copy'",
        ):
            KeymapStore(overlay={"pane.copy": "colon"})

    def test_overlay_does_not_add_unknown_actions(self) -> None:
        # The overlay can override existing actions but adding wholly
        # new ones is rejected, since they wouldn't be bound to any
        # command anywhere in the app.
        with pytest.raises(UnknownAction):
            KeymapStore(overlay={"bogus.action": "x"})

    def test_unrelated_defaults_untouched_by_overlay(self) -> None:
        store = KeymapStore(overlay={"app.quit": "ctrl+d"})
        assert store.resolve("pane.copy") == ("c",)
        assert store.resolve("app.command_palette") == (":", "ctrl+k")

    def test_all_includes_overlay_overrides(self) -> None:
        store = KeymapStore(overlay={"app.quit": "ctrl+d"})
        all_bindings = store.all()
        assert all_bindings["app.quit"] == ("ctrl+d",)
        # Other actions still have their defaults.
        assert all_bindings["pane.copy"] == ("c",)


@pytest.mark.parametrize("key", string.punctuation)
def test_single_ascii_punctuation_matches_public_textual_normalization(key: str) -> None:
    if key == ",":
        assert textual_key_name(key) == "comma"
        assert "comma" in BindingsMap([("comma", "noop")]).key_to_bindings
        return

    runtime_key = next(iter(BindingsMap([(key, "noop")]).key_to_bindings))
    assert textual_key_name(key) == runtime_key


@pytest.mark.parametrize(
    ("configured", "expected"),
    [
        ("Ctrl+K", "ctrl+k"),
        ("ctrl+k", "ctrl+k"),
        ("PageUp", "pageup"),
        ("F1", "f1"),
        ("Escape", "escape"),
    ],
)
def test_multi_character_keys_fold_to_textual_casing(configured: str, expected: str) -> None:
    """Textual key names are all lowercase and are matched verbatim.

    ``docs/cookbook.md`` documents ``"app.command_palette" = ["Ctrl+K", ":"]``.
    Passing that casing through unchanged bound a key no event ever emits, and
    because an overlay replaces the defaults wholesale it silently unbound the
    action instead of failing.
    """
    assert textual_key_name(configured) == expected


@pytest.mark.parametrize("key", ["K", "k", "Z", "z"])
def test_single_character_keys_keep_their_case(key: str) -> None:
    """``K`` and ``k`` are distinct keys, so folding must not reach them."""
    assert textual_key_name(key) == key


def test_documented_uppercase_overlay_reaches_the_runtime_key() -> None:
    store = KeymapStore(overlay={"app.command_palette": ["Ctrl+K", ":"]})

    resolved = [textual_key_name(key) for key in store.resolve("app.command_palette")]

    assert "ctrl+k" in resolved


def test_selection_defaults_and_independent_alias_remapping() -> None:
    store = KeymapStore()
    assert store.resolve("pane.clear_selection") == ("u",)
    assert store.resolve("pane.exit_multiselect") == ("ctrl+v",)
    remapped = KeymapStore(
        overlay={"pane.toggle_select": "x", "pane.select_all": "b", "emr.cancel": "z"}
    )
    assert remapped.resolve("pane.quick_look") == ("space",)
    assert remapped.resolve("auth.authenticate") == ("a",)
    assert remapped.resolve("pane.toggle_select") == ("x",)
    assert remapped.resolve("pane.select_all") == ("b",)


def test_emr_cancel_has_one_dedicated_printable_default() -> None:
    store = KeymapStore()
    assert store.resolve("emr.cancel") == ("x",)
    assert [action for action, keys in store.DEFAULT_BINDINGS.items() if "x" in keys] == [
        "emr.cancel"
    ]
    assert KeymapStore(overlay={"emr.cancel": "z"}).resolve("emr.cancel") == ("z",)


def test_athena_result_controls_bind_canonical_parser_keys():
    from textual._xterm_parser import XTermParser
    from textual.events import Key

    store = KeymapStore()
    expected = {
        "inspect_cell": "alt+enter",
        "copy_cell": "alt+c",
        "copy_row": "alt+shift+c",
        "filter_results": "alt+f",
        "sort_results": "alt+s",
        "reset_results": "alt+r",
    }
    for action, key in expected.items():
        assert store.resolve("athena." + action) == (key,)
    parser = XTermParser()
    events = list(parser.feed("\x1bC")) + list(parser.feed(""))
    assert [event.key for event in events if isinstance(event, Key)] == ["alt+shift+c"]


def test_cloudwatch_source_and_follow_defaults_and_overlay():
    assert KeymapStore().resolve("emr.logs.source") == ("ctrl+s",)
    assert KeymapStore().resolve("emr.logs.follow") == ("ctrl+alt+l",)
    rebound = KeymapStore(overlay={"emr.logs.source": "ctrl+e", "emr.logs.follow": "ctrl+y"})
    assert rebound.resolve("emr.logs.source") == ("ctrl+e",)
    assert rebound.resolve("emr.logs.follow") == ("ctrl+y",)


def test_athena_control_l_overlay_preserved_without_global_collision_waiver():
    from aws_tui.infra.keymap_store import KeybindingCollision

    keymap = KeymapStore(overlay={"athena.load_more": "ctrl+l"})
    assert keymap.resolve("athena.load_more") == ("ctrl+l",)
    assert keymap.resolve("emr.logs.follow") == ("ctrl+alt+l",)
    with pytest.raises(KeybindingCollision, match=r"athena\.load_more.*emr\.logs\.follow"):
        KeymapStore(overlay={"athena.load_more": "ctrl+l", "emr.logs.follow": "ctrl+l"})


@pytest.mark.parametrize("key", ["ctrl+q", "Ctrl+Q", ["c", "ctrl+q"]])
def test_overlay_refuses_ctrl_q_because_quit_cannot_be_remapped(key: str | list[str]) -> None:
    """Textual's Ctrl+Q quit is never rebound: an overlay entry would silently replace quit."""
    overlay = {"app.help": key} if isinstance(key, str) else {"pane.copy": key}
    with pytest.raises(InvalidKeybinding, match="Ctrl\\+Q"):
        KeymapStore(overlay=overlay)
