"""ApplicationPicker — screen-overlaid application selector for the EMR page."""

from __future__ import annotations

from collections.abc import Iterable
from functools import partial
from typing import ClassVar

from reactivex.abc import DisposableBase
from rich.text import Text
from textual.app import ComposeResult
from textual.binding import BindingType
from textual.containers import Horizontal
from textual.events import Click
from textual.message import Message as TextualMessage
from textual.screen import Screen
from textual.widget import Widget
from textual.widgets import OptionList, Static
from textual.widgets.option_list import Option

from aws_tui.domain.emr_serverless import ApplicationState
from aws_tui.ui.control_chars import escape_controls
from aws_tui.ui.markup import escape_markup as _escape_markup
from aws_tui.ui.widgets._focus_guard import is_on_active_screen
from aws_tui.ui.widgets.option_ids import PLACEHOLDER_OPTION_ID
from aws_tui.ui.widgets.overlay_option_list import (
    OverlayOptionList,
    PickerFocusIntent,
    PickerOpenIntent,
)
from aws_tui.vm.emr_serverless.applications_vm import ApplicationsVM
from aws_tui.vm.file_manager.pane_vm import PaneState

#: Colored Rich-markup glyphs per application state. The glyph SHAPE
#: alone is distinguishable on monochrome terminals (●/◐/◑/◇/○/◌/✗
#: are all visually different); the colour is icing for the colour-
#: capable case. Option rows pair this compact marker with literal state
#: text; the selected trigger stays compact and exposes its state by tooltip.
_APP_STATE_MARKER: dict[ApplicationState, tuple[str, str]] = {
    ApplicationState.STARTED: ("green", "●"),
    ApplicationState.STARTING: ("yellow", "◐"),
    ApplicationState.STOPPING: ("yellow", "◑"),
    ApplicationState.CREATING: ("dim", "◌"),
    ApplicationState.CREATED: ("white", "◇"),
    ApplicationState.STOPPED: ("dim", "○"),
    ApplicationState.TERMINATED: ("red", "✗"),
}


def _state_marker(state: ApplicationState) -> str:
    style, glyph = _APP_STATE_MARKER.get(state, ("white", "?"))
    return f"[{style}]{glyph}[/{style}]"


def _state_option(state: ApplicationState, name: str) -> Text:
    """Render a styled row with a literal state for non-color access."""
    style, glyph = _APP_STATE_MARKER.get(state, ("white", "?"))
    prompt = Text(no_wrap=True, overflow="ellipsis")
    prompt.append(f"{name} · ")
    prompt.append(f"{glyph} {state.value}", style=style)
    return prompt


class ApplicationPicker(Widget, can_focus=True):
    """Top-strip application selector with a screen-overlaid option list."""

    DEFAULT_CSS: ClassVar[str] = """
    ApplicationPicker {
        width: 1fr;
        height: 3;
        min-height: 3;
        layout: vertical;
    }
    /* Keep the state marker and application name in separate cells.
       Rich's styled marker segment can otherwise consume the compact
       one-row render while leaving the following name clipped. */
    ApplicationPicker > .app-trigger {
        width: 100%;
        height: 3;
        padding: 0 1;
    }
    ApplicationPicker > .app-trigger > .app-marker {
        width: 1;
        min-width: 1;
        height: 1;
    }
    ApplicationPicker > .app-trigger > .app-value {
        width: 1fr;
        min-width: 0;
        height: 1;
        padding-left: 1;
        text-overflow: ellipsis;
        text-style: bold;
    }
    ApplicationPicker > OverlayOptionList {
        /* Fit names independently of the trigger and the page's fixed width. */
        width: auto !important;
        max-width: 100vw;
        height: auto;
        max-height: 16;
        display: none;
        overlay: screen;
        constrain: inside inside;
        text-wrap: nowrap;
        text-overflow: ellipsis;
    }
    ApplicationPicker.-open > OverlayOptionList {
        display: block;
    }
    """

    BINDINGS: ClassVar[list[BindingType]] = [
        ("escape", "close", "Close"),
        ("enter,space", "activate", "Open application selector"),
    ]

    class ApplicationCommitted(TextualMessage):
        """Posted when the user commits a selection (via Enter or
        click on a row). The parent ``EmrServerlessPage`` catches
        this and routes through ``page_vm.select_application()`` so
        the JobRuns and JobRunDetail panes refresh in lockstep —
        ``ApplicationsVM.select_by_id(id)`` alone only updates the picker's
        own ``_selected_id`` and the sibling VMs don't see it.
        """

        def __init__(self, app_id: str) -> None:
            super().__init__()
            self.app_id = app_id

    class OpenChanged(TextualMessage):
        """Posted whenever option-list visibility intent changes."""

        def __init__(
            self,
            picker: ApplicationPicker,
            is_open: bool,
        ) -> None:
            super().__init__()
            self.picker = picker
            self.is_open = is_open

        @property
        def control(self) -> ApplicationPicker:
            return self.picker

    def __init__(
        self,
        vm: ApplicationsVM,
        *,
        open_intent: PickerOpenIntent | None = None,
        id: str | None = None,
        classes: str | None = None,
    ) -> None:
        super().__init__(id=id, classes=classes)
        # The picker is a bordered peer of the source ContextPicker in the EMR
        # context row, and ContextPicker labels its own border the same way.
        self.border_title = "application"
        self._vm: ApplicationsVM = vm
        self._sub: DisposableBase | None = None
        self._focus_intent = PickerFocusIntent()
        self._open_intent = open_intent
        self._marker_widget: Static | None = None
        self._value_widget: Static | None = None
        self._option_list: OverlayOptionList | None = None
        self._layout_screen: Screen[object] | None = None
        self._pending_highlight: str | None = None
        self._pending_scroll = 0.0

    def compose(self) -> ComposeResult:
        marker, value = self._trigger_fragments()
        self._marker_widget = Static(marker, classes="app-marker")
        self._value_widget = Static(value, classes="app-value")
        self._option_list = OverlayOptionList(*self._build_options(), id="app-options")
        with Horizontal(classes="app-trigger"):
            yield self._marker_widget
            yield self._value_widget
        yield self._option_list

    def on_mount(self) -> None:
        # Round-3 directive §9.bis.11 / PR #103 retirement: subscribe
        # to the VM's per-instance Observable rather than the shared
        # hub. Eliminates the need for `sender_object` filtering —
        # this subscription only fires for THIS ApplicationsVM
        # instance.
        self._sub = self._vm.on_property_changed.subscribe(on_next=self._on_vm_property_changed)
        self._refresh_accessibility_text()
        self._layout_screen = self.screen
        self._layout_screen.screen_layout_refresh_signal.subscribe(
            self, self._refresh_overlay_bounds
        )
        self._refresh_overlay_bounds(self._layout_screen)

    def on_unmount(self) -> None:
        if self._layout_screen is not None:
            self._layout_screen.screen_layout_refresh_signal.unsubscribe(self)
            self._layout_screen = None
        was_open = self.is_open
        self._focus_intent.advance()
        self.remove_class("-open")
        self._pending_highlight = None
        self._pending_scroll = 0.0
        if was_open and self.parent is not None:
            if self._open_intent is not None:
                self._open_intent.observe(self, False)
            self.parent.post_message(self.OpenChanged(self, False))
        if self._sub is not None:
            self._sub.dispose()
            self._sub = None

    # ── Public API ──────────────────────────────────────────────────────────

    @property
    def open_intent(self) -> PickerOpenIntent | None:
        """The optional coordinator that already observes visibility synchronously."""

        return self._open_intent

    @property
    def is_open(self) -> bool:
        """Whether the application option list is currently visible."""

        return self.has_class("-open")

    def toggle_open(self) -> None:
        if self.is_open:
            self.close()
        else:
            self.open()

    def open(self) -> None:
        """Show and focus the application option list."""

        was_open = self.is_open
        epoch = self._focus_intent.advance()
        if not was_open and self._option_list is not None:
            self._option_list.highlighted = None
        self.add_class("-open")
        if self._open_intent is not None:
            self._open_intent.observe(self, True)
        if not was_open or self._open_intent is not None:
            self.post_message(self.OpenChanged(self, True))
        self.call_after_refresh(partial(self._prepare_open_dropdown, epoch))

    def action_close(self) -> None:
        self.close()

    def close(self, *, refocus: bool = True) -> None:
        """Collapse the list without stealing an in-progress focus transfer."""

        was_open = self.is_open
        epoch = self._focus_intent.advance()
        self.remove_class("-open")
        self._pending_highlight = None
        self._pending_scroll = 0.0
        if was_open:
            if self._open_intent is not None:
                self._open_intent.observe(self, False)
            self.post_message(self.OpenChanged(self, False))
        if was_open and refocus and self.is_attached:
            self.call_after_refresh(partial(self._refocus, epoch))

    def action_activate(self) -> None:
        if self.has_class("-open"):
            self.action_commit()
        else:
            self.toggle_open()

    def action_commit(self) -> None:
        opts = self._option_list
        if opts is None or not opts.is_attached:
            return
        if opts.highlighted is None:
            return
        opt = opts.get_option_at_index(opts.highlighted)
        if opt.disabled or opt.id == PLACEHOLDER_OPTION_ID:
            return
        self.close()
        if opt.id is not None:
            self._vm.select_by_id(opt.id)
            # Post up so the page widget can cascade through
            # ``page_vm.select_application(id)`` — see the
            # ``ApplicationCommitted`` docstring.
            self.post_message(self.ApplicationCommitted(opt.id))

    # ── Internal ────────────────────────────────────────────────────────────

    def _refresh_overlay_bounds(self, screen: Screen[object]) -> None:
        """Invalidate cached overlay layout when its fixed-width owner doesn't resize."""
        opts = self._option_list
        if opts is None or not opts.is_attached:
            return
        # Cell bounds change on terminal resize even if the trigger size stays
        # constant. Unchanged assignments don't schedule another layout pass.
        opts.styles.max_width = screen.size.width
        opts.styles.max_height = min(16, screen.size.height)

    def focus_on_click(self) -> bool:
        """Keep the option list focused while its owner trigger is clicked."""

        return not self.is_open

    def on_click(self, event: Click) -> None:
        # Click on the trigger row toggles open/closed. Click on a
        # row inside the dropdown is handled by Textual's OptionList
        # which posts ``OptionSelected`` — see the handler below.
        if isinstance(event.widget, OptionList):
            return
        self.toggle_open()

    def on_overlay_option_list_dismissed(self, event: OverlayOptionList.Dismissed) -> None:
        self.close(refocus=not event.lost_focus)

    @classmethod
    def close_open_for_outside_mouse_down(
        cls,
        pickers: Iterable[ApplicationPicker],
        target: Widget | None,
    ) -> None:
        """Close open pickers that don't own a mouse-down target."""

        for picker in pickers:
            if picker.is_open and (target is None or picker not in target.ancestors_with_self):
                picker.close(refocus=False)

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        # ``PLACEHOLDER_OPTION_ID`` is the synthetic disabled row used for
        # error / loading states (see ``_build_options``). Belt-and-
        # braces guard — Textual's OptionList already suppresses
        # selection on disabled rows, but a key-driven Enter while
        # the row is the only option could slip through.
        self.close()
        if event.option.id is not None and event.option.id != PLACEHOLDER_OPTION_ID:
            self._vm.select_by_id(event.option.id)
            self.post_message(self.ApplicationCommitted(event.option.id))

    def _on_vm_property_changed(self, prop: str) -> None:
        """Round-3 directive: per-VM Observable subscription. The
        Subject only fires for events on THIS VM instance, so no
        `sender_object` filter is needed (PR #103 retirement).

        Trigger label depends on the selected app's name + state
        glyph; refresh it on any of these property changes (cheap).
        The OptionList rebuild is heavier and only fires on
        list-or-state changes. Unchanged polls still emit loading and idle.
        """
        if prop in {"applications", "selected_id", "state"}:
            self.call_after_refresh(self._refresh_trigger)
        if prop in {"applications", "state"}:
            self.call_after_refresh(self._refresh_options)

    def _refresh_trigger(self) -> None:
        marker = self._marker_widget
        value = self._value_widget
        if marker is None or value is None or not marker.is_attached or not value.is_attached:
            return
        marker_text, value_text = self._trigger_fragments()
        marker.update(marker_text)
        value.update(value_text)
        self._refresh_accessibility_text(marker=marker, value=value)

    def _refresh_accessibility_text(
        self,
        *,
        marker: Static | None = None,
        value: Static | None = None,
    ) -> None:
        """Expose the selected application's full name and literal state."""

        selected = next(
            (app for app in self._vm.applications if app.id == self._vm.selected_id),
            None,
        )
        # Text keeps the AWS-controlled name literal: a str tooltip is read as markup.
        tooltip = None if selected is None else Text(f"{selected.name} · {selected.state.value}")
        self.tooltip = tooltip
        marker = marker or self._marker_widget
        value = value or self._value_widget
        if marker is not None and marker.is_attached:
            marker.tooltip = tooltip
        if value is not None and value.is_attached:
            value.tooltip = tooltip

    def _trigger_fragments(self) -> tuple[str, str]:
        """Split the selected-state marker from the trigger text."""
        if self._vm.state in {
            PaneState.LOADING,
            PaneState.UNREACHABLE,
            PaneState.AUTH_REQUIRED,
            PaneState.FORBIDDEN,
            PaneState.ERROR,
        }:
            return "", self._trigger_label()
        apps = self._vm.applications
        sid = self._vm.selected_id
        match = next((app for app in apps if app.id == sid), None)
        if match is None:
            return "", self._trigger_label()
        return _state_marker(match.state), _escape_markup(match.name)

    def _refresh_options(self) -> None:
        opts = self._option_list
        if opts is None or not opts.is_attached:
            return
        # State notifications include loading even when the application list
        # is unchanged. Preserve the user's pending identity across that gap.
        if self.is_open and opts.highlighted is not None:
            highlighted = opts.get_option_at_index(opts.highlighted)
            if not highlighted.disabled and highlighted.id != PLACEHOLDER_OPTION_ID:
                self._pending_highlight = highlighted.id
                self._pending_scroll = opts.scroll_y
        options = self._build_options()
        opts.set_options(options)
        if self.is_open and self._pending_highlight is not None:
            pending = next(
                (
                    option
                    for option in options
                    if option.id == self._pending_highlight and not option.disabled
                ),
                None,
            )
            if pending is not None and pending.id is not None:
                opts.highlighted = opts.get_option_index(pending.id)
                opts.scroll_to(y=self._pending_scroll, animate=False, immediate=True)
            elif self._vm.state is not PaneState.LOADING:
                self._pending_highlight = None
                self._pending_scroll = 0.0

    def _focus_dropdown(self, epoch: int) -> None:
        opts = self._option_list
        if (
            not self._focus_intent.is_current(epoch)
            or not self.is_open
            or not self.is_attached
            or opts is None
            or not opts.is_attached
            # ``App.set_focus`` writes into the TOP screen regardless of
            # which screen ``opts`` lives on, so a deferred focus that
            # lands after a modal push would wedge that modal. See
            # ``ui/widgets/_focus_guard``.
            or not is_on_active_screen(self)
        ):
            return
        self.app.set_focus(opts)

    def _prepare_open_dropdown(self, epoch: int) -> None:
        if not self._focus_intent.is_current(epoch) or not self.is_open:
            return
        self._refresh_options()
        self._focus_dropdown(epoch)

    def _refocus(self, epoch: int) -> None:
        if self._focus_intent.is_current(epoch) and not self.is_open and self.is_attached:
            self.focus()

    def _trigger_label(self) -> str:
        """Render the trigger row.

        Format: ``<colored-glyph>  <name>``. The colored glyph
        encodes the state visually (green ● = STARTED, yellow ◐ /
        ◑ = transitional, white ◇ = CREATED, dim ○ = STOPPED,
        dim ◌ = CREATING, red ✗ = terminated) so
        the textual STATE pill is no longer needed. User feedback
        (post-PR-#92): "the dropdown … shows the fire emoji at the
        beginning of every application name, followed by the name
        of the app, and then followed by the status of the app. I
        want this changed to just the status indicator, followed
        by the name. No need for the emoji"."""
        # Surface VM error states explicitly so the trigger reads
        # actionable copy instead of "(no application)" — which is
        # indistinguishable from a successful empty listing. Mirrors
        # the per-state branching JobRunsPane / JobRunDetailPane do
        # for the same PaneState machine.
        # Trigger Static is markup-enabled (line 133), so AWS
        # error_text containing ``[…]`` would crash the trigger
        # render. Escape via _escape_markup — same guard
        # _build_options already applies for the same content.
        # ``escape_controls`` too: an unexpected error can carry a
        # control character, which would reach the terminal.
        state = self._vm.state
        if state is PaneState.UNREACHABLE:
            msg = escape_controls(self._vm.error_text or "endpoint unreachable — press r to retry")
            return f"⚠ {_escape_markup(msg)}"
        if state is PaneState.AUTH_REQUIRED:
            return "⚠ auth required — aws sso login --profile <X>"
        if state is PaneState.FORBIDDEN:
            msg = escape_controls(self._vm.error_text or "permission denied — check IAM policy")
            return f"⚠ {_escape_markup(msg)}"
        if state is PaneState.ERROR:
            msg = escape_controls(self._vm.error_text or "error — press r to retry")
            return f"⚠ {_escape_markup(msg)}"
        if state is PaneState.LOADING:
            return "loading…"
        apps = self._vm.applications
        sid = self._vm.selected_id
        if not apps:
            return "(no application)"
        if sid is None:
            return "(select application)"
        match = next((a for a in apps if a.id == sid), None)
        if match is None:
            return "(select application)"
        marker = _state_marker(match.state)
        # Application name is AWS-controlled — escape any Rich
        # markup characters so a name like ``my-app [v2]`` doesn't
        # crash the parser. The leading marker is the only
        # intentional markup we ship in this string.
        return f"{marker}  {_escape_markup(match.name)}"

    def _build_options(self) -> list[Option]:
        """Build the dropdown options.

        Sort comes from :attr:`ApplicationsVM.sorted_applications` —
        the single source of truth shared with the Shift+A cycle so
        the order the user reads in the dropdown is the order they
        cycle through with the keybinding.

        Prompt: ``<name> · <colored-glyph> <STATE>`` — no fire emoji.
        Name-first ordering preserves useful names on narrow terminals; the
        marker and literal state keep status accessible without color.

        Error states (UNREACHABLE / AUTH_REQUIRED / FORBIDDEN /
        ERROR) and LOADING surface as a single non-selectable
        placeholder row carrying ``error_text`` — without this the
        dropdown either shows the stale apps from the prior poll
        (clickable but pointing at a meaningless app id once
        ``list_applications`` resumes) or an empty list with no
        actionable copy. Parity with the trigger label which
        round-13 already branches on the same five states."""
        state = self._vm.state
        if state is PaneState.LOADING:
            return [Option(prompt="loading…", id=PLACEHOLDER_OPTION_ID, disabled=True)]
        if state is PaneState.UNREACHABLE:
            msg = escape_controls(self._vm.error_text or "endpoint unreachable — press r to retry")
            return [
                Option(prompt=f"⚠ {_escape_markup(msg)}", id=PLACEHOLDER_OPTION_ID, disabled=True)
            ]
        if state is PaneState.AUTH_REQUIRED:
            return [
                Option(
                    prompt="⚠ auth required — aws sso login --profile <X>",
                    id=PLACEHOLDER_OPTION_ID,
                    disabled=True,
                )
            ]
        if state is PaneState.FORBIDDEN:
            msg = escape_controls(self._vm.error_text or "permission denied — check IAM policy")
            return [
                Option(prompt=f"⚠ {_escape_markup(msg)}", id=PLACEHOLDER_OPTION_ID, disabled=True)
            ]
        if state is PaneState.ERROR:
            msg = escape_controls(self._vm.error_text or "error — press r to retry")
            return [
                Option(prompt=f"⚠ {_escape_markup(msg)}", id=PLACEHOLDER_OPTION_ID, disabled=True)
            ]
        return [
            Option(
                # Rich Text keeps AWS-controlled names literal, including brackets.
                prompt=_state_option(a.state, a.name),
                id=a.id,
            )
            for a in self._vm.sorted_applications
        ]


__all__ = ["ApplicationPicker"]
