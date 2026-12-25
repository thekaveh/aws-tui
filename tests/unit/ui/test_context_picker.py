"""Behavior tests for the shared inline context picker."""

from __future__ import annotations

import asyncio
from collections.abc import Callable

import pytest
from textual.app import App, ComposeResult
from textual.color import Color
from textual.containers import Horizontal
from textual.events import Click, MouseDown
from textual.widgets import OptionList, Static

from aws_tui.infra.theme_store import ThemeStore
from aws_tui.ui.widgets.context_picker import ContextOption, ContextPicker
from aws_tui.ui.widgets.overlay_option_list import OverlayOptionList, PickerOpenIntent
from tests.helpers import (
    DATA_CONTROL_SEQUENCES,
    DATA_CONTROL_SEQUENCES_SHOWN,
    EVENT_TIMEOUT_SECONDS,
    assert_no_data_control_sequences,
    focus_and_settle,
    terminal_frame,
    wait_until,
)

_OPTIONS = (
    ContextOption("primary", "primary"),
    ContextOption("analytics", "analytics"),
)


class PickerHost(App[None]):
    CSS = """
    #outside-picker {
        margin-top: 3;
    }
    """

    def __init__(self, picker: ContextPicker) -> None:
        super().__init__()
        self.picker = picker
        self.changes: list[str] = []

    def compose(self) -> ComposeResult:
        yield self.picker
        yield _FocusableStatic(id="after-picker")
        yield _OutsideClickTarget(id="outside-picker")

    def on_context_picker_changed(self, event: ContextPicker.Changed) -> None:
        self.changes.append(event.value)

    def on_mouse_down(self, event: MouseDown) -> None:
        ContextPicker.close_open_for_outside_mouse_down(
            self.screen.query(ContextPicker),
            event.widget,
        )


def _picker(*, selected: str | None = "primary") -> ContextPicker:
    return ContextPicker("Workgroup", _OPTIONS, selected=selected, id="workgroup-picker")


class _FocusableStatic(Static, can_focus=True):
    pass


class _OutsideClickTarget(Static):
    def __init__(self, *, id: str) -> None:
        super().__init__("outside", id=id)
        self.clicks = 0

    def on_click(self, _event: Click) -> None:
        self.clicks += 1


class _FocusCycleHost(App[None]):
    def __init__(self, picker: ContextPicker) -> None:
        super().__init__()
        self.picker = picker

    def compose(self) -> ComposeResult:
        yield self.picker


class _SharedPickerHost(App[None]):
    def __init__(self, first: ContextPicker, newest: ContextPicker) -> None:
        super().__init__()
        self.first = first
        self.newest = newest

    def compose(self) -> ComposeResult:
        yield self.first
        yield self.newest


class _ThemedPickerHost(PickerHost):
    CSS = ThemeStore().load_builtin("carbon")


def _track_picker_focus(
    picker: ContextPicker,
    monkeypatch: pytest.MonkeyPatch,
) -> asyncio.Event:
    focused = asyncio.Event()
    options = picker.query_one(OverlayOptionList)
    focus_options = picker._focus_options

    def track_focus(epoch: int) -> None:
        focus_options(epoch)
        if picker.is_open and picker.app.focused is options:
            focused.set()

    monkeypatch.setattr(picker, "_focus_options", track_focus)
    return focused


async def _wait_for_picker_focus(focused: asyncio.Event) -> None:
    await asyncio.wait_for(focused.wait(), timeout=EVENT_TIMEOUT_SECONDS)


@pytest.mark.asyncio
async def test_context_picker_renders_its_label_and_selected_value() -> None:
    picker = _picker()

    async with PickerHost(picker).run_test():
        await wait_until(
            lambda: (
                str(picker.query_one(".context-picker-value", Static).render()) == "primary"
                and str(picker.query_one(".context-picker-indicator", Static).render()) == "▾"
            ),
            what="picker selected value and closed indicator rendered",
        )

        assert picker.value == "primary"
        assert picker.border_title == "Workgroup"
        assert str(picker.query_one(".context-picker-value", Static).render()) == "primary"
        assert str(picker.query_one(".context-picker-indicator", Static).render()) == "▾"


@pytest.mark.asyncio
async def test_context_picker_has_no_default_border_without_a_theme() -> None:
    picker = _picker()

    async with PickerHost(picker).run_test() as pilot:
        # Apply mount styles before checking that no default border was introduced.
        await pilot.pause()

        assert picker.styles.border_top[0] in {"", "none"}


@pytest.mark.asyncio
async def test_context_picker_indicator_tracks_open_state() -> None:
    picker = _picker()

    async with PickerHost(picker).run_test() as pilot:
        await pilot.pause()
        indicator = picker.query_one(".context-picker-indicator", Static)

        assert str(indicator.render()) == "▾"

        picker.open()
        await wait_until(
            lambda: str(indicator.render()) == "▴",
            what="picker open indicator rendered",
        )

        assert str(indicator.render()) == "▴"


@pytest.mark.asyncio
async def test_context_picker_overlay_never_reflows_its_host_or_sibling() -> None:
    picker = _picker()
    async with PickerHost(picker).run_test(size=(60, 16)) as pilot:
        await pilot.pause()
        sibling = pilot.app.query_one("#after-picker", Static)
        before = (picker.region, sibling.region)

        picker.open()
        await pilot.pause()

        options = picker.query_one(OverlayOptionList)
        assert options.display
        assert options.styles.overlay == "screen"
        assert options.region.width == picker.content_region.width
        assert (picker.region, sibling.region) == before

        picker.close()
        # Deliver close and layout messages before checking geometry stayed unchanged.
        await pilot.pause()
        assert (picker.region, sibling.region) == before


@pytest.mark.asyncio
async def test_context_picker_loses_open_state_without_refocusing_on_blur(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    picker = _picker()
    async with PickerHost(picker).run_test() as pilot:
        focus_complete = _track_picker_focus(picker, monkeypatch)
        picker.open()
        await _wait_for_picker_focus(focus_complete)
        pilot.app.query_one("#after-picker", Static).focus()
        await wait_until(
            lambda: (
                not picker.is_open
                and pilot.app.focused is pilot.app.query_one("#after-picker", Static)
            ),
            what="picker closed after outside focus",
        )

        assert not picker.is_open
        assert pilot.app.focused.id == "after-picker"


@pytest.mark.asyncio
async def test_context_picker_closed_before_deferred_focus_cannot_reclaim_focus() -> None:
    picker = _picker()
    async with PickerHost(picker).run_test() as pilot:
        outside = pilot.app.query_one("#after-picker", Static)

        picker.open()
        picker.close(refocus=False)
        outside.focus()
        # Deliver stale deferred focus callbacks before checking they did not reclaim focus.
        await pilot.pause()

        assert not picker.is_open
        assert pilot.app.focused is outside


@pytest.mark.asyncio
async def test_context_picker_deferred_focus_yields_to_newer_outside_focus(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    picker = _picker()
    async with PickerHost(picker).run_test() as pilot:
        await pilot.pause()
        outside = pilot.app.query_one("#after-picker", Static)
        picker.focus()
        assert pilot.app.focused is picker
        callbacks: list[Callable[[], None]] = []
        monkeypatch.setattr(picker, "call_after_refresh", callbacks.append)

        picker.open()
        assert len(callbacks) == 1
        outside.focus()
        callbacks[0]()
        await wait_until(
            lambda: not picker.is_open and pilot.app.focused is outside,
            what="newer outside focus superseded picker callback",
        )

        assert not picker.is_open
        assert pilot.app.focused is outside


@pytest.mark.asyncio
async def test_context_picker_close_reopen_invalidates_stale_refocus(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    picker = _picker()
    async with PickerHost(picker).run_test() as pilot:
        callbacks: list[Callable[[], None]] = []
        monkeypatch.setattr(picker, "call_after_refresh", callbacks.append)

        picker.open()
        picker.close()
        picker.open()
        # Drain queued messages before counting captured callbacks; do not invoke them yet.
        await pilot.pause()

        assert len(callbacks) == 3
        callbacks[2]()
        await wait_until(
            lambda: pilot.app.focused is picker.query_one(OverlayOptionList),
            what="reopened picker overlay took focus",
        )
        assert pilot.app.focused is picker.query_one(OverlayOptionList)

        callbacks[1]()
        callbacks[0]()
        # Deliver stale callbacks before checking they did not close or refocus the picker.
        await pilot.pause()
        assert picker.is_open
        assert pilot.app.focused is picker.query_one(OverlayOptionList)


@pytest.mark.asyncio
async def test_shared_open_intent_invalidates_older_picker_focus_callback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    intent = PickerOpenIntent()
    first = ContextPicker(
        "First",
        _OPTIONS,
        selected="primary",
        open_intent=intent,
        id="first-picker",
    )
    newest = ContextPicker(
        "Newest",
        _OPTIONS,
        selected="primary",
        open_intent=intent,
        id="newest-picker",
    )
    async with _SharedPickerHost(first, newest).run_test() as pilot:
        await pilot.pause()
        first_callbacks: list[Callable[[], None]] = []
        newest_callbacks: list[Callable[[], None]] = []
        monkeypatch.setattr(first, "call_after_refresh", first_callbacks.append)
        monkeypatch.setattr(newest, "call_after_refresh", newest_callbacks.append)

        first.open()
        newest.open()
        newest_callbacks[0]()
        first_callbacks[0]()
        await wait_until(
            lambda: newest.is_open and pilot.app.focused is newest.query_one(OverlayOptionList),
            what="newest picker retained overlay focus",
        )
        # Deliver the older callback's queued effects before checking it stayed inert.
        await pilot.pause()

        assert newest.is_open
        assert pilot.app.focused is newest.query_one(OverlayOptionList)


@pytest.mark.asyncio
async def test_context_picker_live_refresh_error_propagates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    picker = _picker()
    async with PickerHost(picker).run_test() as pilot:
        await pilot.pause()
        value = picker.query_one(".context-picker-value", Static)

        def fail_update(_value: object) -> None:
            raise RuntimeError("live context trigger defect")

        monkeypatch.setattr(value, "update", fail_update)
        with pytest.raises(RuntimeError, match="live context trigger defect"):
            picker._refresh_trigger()  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_context_picker_refresh_is_safe_after_child_teardown() -> None:
    picker = _picker()
    async with PickerHost(picker).run_test() as pilot:
        await pilot.pause()
        value = picker.query_one(".context-picker-value", Static)
        await value.remove()

        picker._refresh_trigger()  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_context_picker_deduplicates_repeated_stable_values() -> None:
    picker = _picker()
    async with PickerHost(picker).run_test() as pilot:
        await pilot.pause()

        picker.set_options(
            (
                ContextOption("Primary", "primary"),
                ContextOption("Duplicate primary", "primary"),
                ContextOption("Analytics", "analytics"),
            ),
            selected="primary",
        )

        options = picker.query_one(OverlayOptionList).options
        assert [option.id for option in options] == ["primary", "analytics"]
        assert str(options[0].prompt) == "Primary"


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["tab", "shift+tab"], ids=("forward", "reverse"))
async def test_context_picker_focus_cycle_back_to_owner_closes_overlay(
    key: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    picker = _picker()

    async with _FocusCycleHost(picker).run_test() as pilot:
        picker.focus()
        focus_complete = _track_picker_focus(picker, monkeypatch)
        await pilot.press("enter")
        await _wait_for_picker_focus(focus_complete)

        assert pilot.app.focused is picker.query_one(OverlayOptionList)

        await pilot.press(key)
        await wait_until(
            lambda: (
                pilot.app.focused is picker
                and not picker.is_open
                and not picker.query_one(OverlayOptionList).display
            ),
            what="focus cycled to picker and closed its overlay",
        )

        assert pilot.app.focused is picker
        assert not picker.is_open
        assert not picker.query_one(OverlayOptionList).display


@pytest.mark.asyncio
async def test_context_picker_outside_non_focusable_click_closes_without_swallowing_click(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    picker = _picker()

    async with PickerHost(picker).run_test(size=(60, 16)) as pilot:
        await pilot.pause()
        outside = pilot.app.query_one("#outside-picker", _OutsideClickTarget)
        before = (picker.region, outside.region)

        focus_complete = _track_picker_focus(picker, monkeypatch)
        picker.open()
        await _wait_for_picker_focus(focus_complete)

        assert not outside.can_focus
        assert pilot.app.focused is picker.query_one(OverlayOptionList)

        assert await pilot.click(outside)
        await wait_until(
            lambda: (
                outside.clicks == 1
                and not picker.is_open
                and not picker.query_one(OverlayOptionList).display
            ),
            what="outside click delivered and picker overlay closed",
        )

        assert outside.clicks == 1
        assert not picker.is_open
        assert not picker.query_one(OverlayOptionList).display
        assert (picker.region, outside.region) == before


@pytest.mark.asyncio
async def test_context_picker_semantic_and_disabled_states_override_active_theme_accent() -> None:
    picker = _picker()

    async with _ThemedPickerHost(picker).run_test() as pilot:
        # Settle the initial mount before touching focus: `open()` defers
        # `_focus_options` through `call_after_refresh`, and that focus change
        # flips the `:focus` pseudo-class that decides `border_top` — the value
        # asserted below.
        await pilot.pause()
        picker.focus()
        picker.open()

        # `open()` defers `_focus_options` through `call_after_refresh`, and that
        # focus change flips the `:focus` pseudo-class deciding `border_top`.
        # Counting pauses assumes how many frames that takes; wait for the
        # painted value instead, which is what the assertion is really about.
        focused_border = ("heavy", Color.parse("#6fb8ff"))
        await wait_until(
            lambda: picker.styles.border_top == focused_border,
            what="open picker focused border applied",
        )

        assert picker.styles.border_top == focused_border

        picker.set_state(loading=True)
        await wait_until(
            lambda: (
                picker.has_focus
                and picker.has_class("-loading")
                and picker.styles.border_top == ("solid", Color.parse("#2a2d33"))
            ),
            what="loading picker focus and border projected",
        )

        assert picker.has_focus
        assert picker.has_class("-loading")
        assert picker.styles.border_top == ("solid", Color.parse("#2a2d33"))

        picker.set_state(disabled=True)
        await wait_until(
            lambda: (
                picker.has_class("-disabled")
                and picker.styles.border_top == ("solid", Color.parse("#2a2d33"))
            ),
            what="disabled picker border applied",
        )

        assert picker.has_class("-disabled")
        assert picker.styles.border_top == ("solid", Color.parse("#2a2d33"))

        picker.set_state(warning=True)
        picker.focus()
        await wait_until(
            lambda: picker.styles.border_top == ("solid", Color.parse("#f0c674")),
            what="warning picker border applied",
        )

        assert picker.styles.border_top == ("solid", Color.parse("#f0c674"))

        picker.set_state(error=True)
        await wait_until(
            lambda: picker.styles.border_top == ("solid", Color.parse("#ff6b7a")),
            what="error picker border applied",
        )

        assert picker.styles.border_top == ("solid", Color.parse("#ff6b7a"))


@pytest.mark.asyncio
async def test_context_picker_long_value_keeps_indicator_visible_when_narrow() -> None:
    label = "[bold]production-analytics-workgroup-with-a-long-name[/bold]"
    picker = ContextPicker(
        "Workgroup",
        (ContextOption(label, "production"), ContextOption("secondary", "secondary")),
        selected="production",
        id="long-workgroup-picker",
    )

    async with PickerHost(picker).run_test(size=(18, 10)) as pilot:
        await pilot.pause()
        trigger = picker.query_one(".context-picker-trigger", Horizontal)
        value = picker.query_one(".context-picker-value", Static)
        indicator = picker.query_one(".context-picker-indicator", Static)

        assert picker.outer_size.height == 3
        assert value.size.width < len(label)
        assert value.styles.text_overflow == "ellipsis"
        assert str(value.render()) == label
        assert indicator.size.width == 1
        assert indicator.region.right == trigger.content_region.right
        assert str(indicator.render()) == "▾"

        picker.open()
        await wait_until(
            lambda: (
                picker.is_open
                and str(indicator.render()) == "▴"
                and indicator.region.right == trigger.content_region.right
            ),
            what="narrow picker open indicator rendered",
        )

        assert picker.is_open
        assert indicator.size.width == 1
        assert indicator.region.right == trigger.content_region.right
        assert str(indicator.render()) == "▴"


@pytest.mark.asyncio
async def test_context_picker_whole_trigger_toggles_from_value_and_indicator() -> None:
    picker = _picker()

    async with PickerHost(picker).run_test() as pilot:
        await pilot.click(".context-picker-value")
        await wait_until(
            lambda: (
                picker.is_open
                and picker.query_one(OverlayOptionList).region.y
                > picker.query_one(".context-picker-indicator", Static).region.y
            ),
            what="clicked picker overlay laid out below trigger",
        )
        assert picker.is_open

        indicator = picker.query_one(".context-picker-indicator", Static)
        options = picker.query_one(OverlayOptionList)
        assert options.region.y > indicator.region.y

        await pilot.click(".context-picker-indicator")
        await wait_until(
            lambda: not picker.is_open,
            what="indicator click closed picker",
        )
        assert not picker.is_open


@pytest.mark.asyncio
async def test_context_picker_commits_keyboard_selection() -> None:
    picker = _picker()

    async with PickerHost(picker).run_test() as pilot:
        await focus_and_settle(picker)
        await pilot.press("enter", "down", "enter")

        assert picker.value == "analytics"
        assert picker.is_open is False
        assert pilot.app.changes == ["analytics"]


@pytest.mark.asyncio
async def test_context_picker_commits_upward_keyboard_selection() -> None:
    picker = _picker(selected="analytics")

    async with PickerHost(picker).run_test() as pilot:
        await focus_and_settle(picker)
        await pilot.press("enter", "up", "enter")

        assert picker.value == "primary"
        assert picker.is_open is False
        assert pilot.app.changes == ["primary"]


@pytest.mark.asyncio
async def test_context_picker_escape_restores_the_selected_option() -> None:
    picker = _picker()

    async with PickerHost(picker).run_test() as pilot:
        await focus_and_settle(picker)
        await pilot.press("enter", "down", "escape")
        await pilot.press("enter", "enter")

        assert picker.value == "primary"
        assert picker.is_open is False
        assert pilot.app.changes == ["primary"]


@pytest.mark.asyncio
async def test_context_picker_click_commits_an_inline_option() -> None:
    picker = _picker()

    async with PickerHost(picker).run_test() as pilot:
        picker.open()
        await pilot.pause()
        await pilot.click("#workgroup-picker-options", offset=(2, 2))

        assert picker.value == "analytics"
        assert picker.is_open is False
        assert pilot.app.changes == ["analytics"]


@pytest.mark.asyncio
async def test_context_picker_exposes_empty_and_transient_states() -> None:
    picker = _picker(selected=None)

    async with PickerHost(picker).run_test() as pilot:
        await pilot.pause()
        picker.set_options((), selected=None)
        picker.set_state(loading=True, tooltip="Loading workgroups")
        await pilot.pause()

        options = picker.query_one(OptionList)
        value = picker.query_one(".context-picker-value", Static)
        assert picker.has_class("-loading")
        assert picker.tooltip == "Loading workgroups"
        assert str(value.render()) == "Loading..."
        assert options.option_count == 1
        assert options.get_option_at_index(0).disabled is True

        picker.set_state(warning=True)
        assert picker.has_class("-warning")
        assert not picker.has_class("-loading")
        assert str(value.render()) == "(No options)"

        picker.set_state(error=True)
        assert picker.has_class("-error")
        assert not picker.has_class("-warning")
        assert str(value.render()) == "Unable to load options"


@pytest.mark.asyncio
async def test_context_picker_disables_opening_when_disabled() -> None:
    picker = _picker()

    async with PickerHost(picker).run_test() as pilot:
        await focus_and_settle(picker, require_focusable=True)
        picker.set_state(disabled=True)
        await pilot.press("enter")

        assert picker.disabled is True
        assert picker.is_open is False


@pytest.mark.asyncio
async def test_context_picker_closed_height_stays_stable_when_options_change() -> None:
    picker = _picker()

    async with PickerHost(picker).run_test() as pilot:
        await pilot.pause()
        closed_height = picker.size.height
        picker.set_options((*_OPTIONS, ContextOption("ad-hoc", "ad-hoc")), selected="primary")
        # Deliver option and layout messages before checking closed height stayed unchanged.
        await pilot.pause()

        assert picker.is_open is False
        assert picker.size.height == closed_height


@pytest.mark.asyncio
@pytest.mark.parametrize("projection", ["options", "state", "both"])
async def test_open_picker_preserves_pending_choice_across_background_projection(
    projection: str,
) -> None:
    picker = _picker()
    app = PickerHost(picker)
    async with app.run_test() as pilot:
        await focus_and_settle(picker)
        await pilot.press("enter", "down")
        options = picker.query_one(OptionList)
        assert picker.is_open
        assert picker.value == "primary"
        assert options.highlighted == 1
        if projection in {"options", "both"}:
            picker.set_options(_OPTIONS, selected="primary")
        if projection in {"state", "both"}:
            picker.set_state()
        await pilot.pause()
        assert options.highlighted == 1
        await pilot.press("enter")
        assert picker.value == "analytics"
        assert app.changes == ["analytics"]


@pytest.mark.asyncio
async def test_open_picker_error_projection_replaces_pending_choice_safely() -> None:
    picker = _picker()
    async with PickerHost(picker).run_test() as pilot:
        await focus_and_settle(picker)
        await pilot.press("enter", "down")
        picker.set_state(error=True)
        assert picker.query_one(OptionList).option_count == 1
        await pilot.press("enter")
        assert pilot.app.changes == []
        picker.set_state()
        await pilot.press("end", "enter")
        assert picker.value == "analytics"


@pytest.mark.asyncio
async def test_open_picker_tracks_pending_identity_when_options_are_reordered_or_removed() -> None:
    picker = _picker()
    async with PickerHost(picker).run_test() as pilot:
        await focus_and_settle(picker)
        await pilot.press("enter", "down")
        picker.set_options(tuple(reversed(_OPTIONS)), selected="primary")
        assert picker.query_one(OptionList).highlighted == 0
        picker.set_options((_OPTIONS[0],), selected="primary")
        assert picker.query_one(OptionList).highlighted == 0
        await pilot.press("enter")
        assert picker.value == "primary"
        assert pilot.app.changes == ["primary"]


_BRACKETED = ["[Draft] queries", "[_old]", "[$HOME]", "[WIP v2]", "C:\\data\\[raw]"]


@pytest.mark.parametrize(
    "text", ["denied [/x] by policy", "role [bold]admin[/bold]", "plain", *_BRACKETED]
)
def test_state_tooltip_renders_provider_text_literally(text: str) -> None:
    """Textual renders a string tooltip as markup, so an unescaped ``[/x]`` in
    provider error text raised MarkupError when the tooltip was shown."""
    from textual.content import Content

    picker = ContextPicker("Workgroup", _OPTIONS, selected=None, id="tooltip-picker")
    picker.set_state(error=True, tooltip=text)

    assert isinstance(picker.tooltip, str)
    assert Content.from_markup(picker.tooltip).plain == text


@pytest.mark.parametrize("label", ["role [bold]admin[/bold]", *_BRACKETED])
def test_option_labels_render_literally(label: str) -> None:
    """Textual reads a string option prompt as markup. ``rich.markup.escape`` escapes ``[``
    only before a lowercase letter, ``#``, ``/`` or ``@``, so ``[Draft]`` and ``[_old]``
    were read as tags and vanished from the list."""
    from textual.content import Content

    picker = ContextPicker(
        "Database",
        (ContextOption(label, "odd"), ContextOption("plain", "plain")),
        selected="plain",
        id="bracketed-picker",
    )

    prompts = [option.prompt for option in picker._build_options()]

    assert all(isinstance(prompt, str) for prompt in prompts)
    assert [Content.from_markup(str(prompt)).plain for prompt in prompts] == [label, "plain"]


# Glue NameString admits DEL and C1 controls, and Athena NameString and
# DatabaseString have no pattern, so a federated catalog can return ESC or a
# line feed in a name.
_CONTROL_OPTIONS = (
    ContextOption(DATA_CONTROL_SEQUENCES, "sequences"),
    ContextOption("lf\nFORGED", "line-feed"),
    ContextOption("plain", "plain"),
)


@pytest.mark.asyncio
async def test_closed_trigger_shows_control_characters_in_the_label_as_escapes() -> None:
    """The trigger showed the selected label as written, so ESC and an 8-bit CSI
    reached the terminal and a line feed drew a second row."""
    picker = ContextPicker("Database", _CONTROL_OPTIONS, selected="sequences", id="ctl-picker")
    async with PickerHost(picker).run_test(size=(120, 24)) as pilot:
        value = picker.query_one(".context-picker-value", Static)
        await wait_until(
            lambda: DATA_CONTROL_SEQUENCES_SHOWN in str(value.render()), what="escaped trigger"
        )
        assert_no_data_control_sequences(terminal_frame(pilot.app))

        picker.set_options(_CONTROL_OPTIONS, selected="line-feed")
        await wait_until(lambda: "FORGED" in str(value.render()), what="line-feed trigger")
        assert str(value.render()) == "lf\\nFORGED"


@pytest.mark.asyncio
async def test_open_dropdown_shows_control_characters_in_labels_as_escapes() -> None:
    """The dropdown showed each label as written, so ESC and an 8-bit CSI reached
    the terminal and a label with a line feed took two rows."""
    picker = ContextPicker("Database", _CONTROL_OPTIONS, selected="plain", id="ctl-picker")
    async with PickerHost(picker).run_test(size=(120, 24)) as pilot:
        await focus_and_settle(picker)
        await pilot.press("enter")
        option_list = picker.query_one(OptionList)
        await wait_until(lambda: picker.is_open and option_list.has_focus, what="dropdown open")
        frame = terminal_frame(pilot.app)

        assert_no_data_control_sequences(frame)
        assert DATA_CONTROL_SEQUENCES_SHOWN in frame
        assert "lf\\nFORGED" in frame, "the line-feed label took more than one row"
        assert option_list.virtual_size.height == len(_CONTROL_OPTIONS)
