"""SettingsView — main-area content for the Settings nav destination.

VS Code-style scrollable page of Collapsible sections. The
Connections section is populated by ``S3ConnectionsPanel`` for
sub-project A. Themes and Keymap are visible-but-disabled
placeholders that go live in sub-projects B and C.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from textual import events
from textual.app import ComposeResult
from textual.containers import VerticalScroll
from textual.widget import Widget
from textual.widgets import Button, Collapsible, Static
from vmx import Message, MessageHub

from aws_tui.ui.widgets.modal_button import ModalButton
from aws_tui.ui.widgets.settings.athena_drafts_panel import AthenaDraftsPanel
from aws_tui.ui.widgets.settings.connection_protection_panel import ConnectionProtectionPanel
from aws_tui.ui.widgets.settings.s3_connections_panel import S3ConnectionsPanel
from aws_tui.vm.chrome.focus_coordinator_vm import FocusSlot
from aws_tui.vm.settings.settings_vm import SettingsVM

if TYPE_CHECKING:
    from aws_tui.vm.chrome.focus_coordinator_vm import FocusCoordinatorVM


class SettingsView(Widget):
    """Top-level Settings page."""

    DEFAULT_CSS = """
    SettingsView {
        height: 1fr;
        width: 1fr;
    }
    SettingsView > #settings-title {
        padding: 0 2 1 2;
        text-style: bold;
    }
    SettingsView > VerticalScroll {
        height: 1fr;
        padding: 0 2;
    }
    SettingsView Collapsible {
        margin-bottom: 1;
    }
    """

    def __init__(
        self,
        *,
        vm: SettingsVM,
        hub: MessageHub[Message],
        focus_coordinator: FocusCoordinatorVM | None = None,
    ) -> None:
        super().__init__()
        self._vm: SettingsVM = vm
        self._hub: MessageHub[Message] = hub
        self._focus_coordinator: FocusCoordinatorVM | None = focus_coordinator

    @property
    def vm(self) -> SettingsVM:
        return self._vm

    def compose(self) -> ComposeResult:
        yield Static("Settings", id="settings-title")
        with VerticalScroll(id="settings-scroll"):
            with Collapsible(
                title="S3-Compatible Connections",
                collapsed=False,
                id="section-connections",
            ):
                yield S3ConnectionsPanel(vm=self._vm.s3, hub=self._hub)
            if self._vm.protection is not None:
                with Collapsible(
                    title="Connection protection",
                    collapsed=False,
                    id="section-connection-protection",
                ):
                    yield ConnectionProtectionPanel(vm=self._vm.protection)
            if self._vm.athena_drafts is not None:
                with Collapsible(
                    title="Athena SQL drafts", collapsed=False, id="section-athena-drafts"
                ):
                    yield AthenaDraftsPanel(vm=self._vm.athena_drafts, hub=self._hub)
            with Collapsible(
                title="Themes (not available yet)",
                collapsed=True,
                disabled=True,
                id="section-themes",
            ):
                yield Static("This section is not available yet.")
            with Collapsible(
                title="Keymap (not available yet)",
                collapsed=True,
                disabled=True,
                id="section-keymap",
            ):
                yield Static("This section is not available yet.")

    def on_mount(self) -> None:
        # Land focus on the first (non-disabled) Collapsible's
        # ``CollapsibleTitle`` so the per-theme
        # ``Collapsible:focus-within { border: $accent }`` rule
        # paints the section as the active pane on entry. The user
        # explicitly wants the first section to "come selected with
        # the current theme's accent" — matching how the file-pane
        # row already paints its cursor row on launch.
        #
        # ``Collapsible`` itself has ``can_focus = False`` (it's a
        # container), so calling ``Collapsible.focus()`` is a no-op
        # — the previous PR-#68 attempt at
        # ``call_after_refresh(first.focus)`` looked plausible but
        # never actually moved focus. The user reported it: "I had
        # to toggle its collapse or expansion once so it's correctly
        # rendered as selected". The focusable child is the
        # first focusable child (the toggle button at the top of the
        # section in Textual 8.2.x); focusing it does propagate
        # ``:focus-within`` back up to the Collapsible.
        title = self._section_focus_target()
        if title is None:
            return
        # ``call_after_refresh`` so the focus call lands AFTER the
        # widget tree finishes its initial focus pass; otherwise
        # Textual's own first-focus walk overwrites this. EXCEPT: if
        # another widget (typically NavMenu mid-arrow-walk) already
        # owns focus when the deferred call fires, do not steal it.
        # User feedback (post-PR-#98): the same focus-steal that bit
        # EMR also bites Settings — arrow-keying NavMenu down to the
        # Settings row should keep focus on the rail.
        self.call_after_refresh(lambda: self._maybe_focus(title))

    def focus_default_target(self) -> Widget | None:
        """The control :meth:`focus_default` focuses, also after a dialog closes."""
        return self._section_focus_target()

    def _section_focus_target(self) -> Widget | None:
        try:
            first = self.query_one("#section-connections", Collapsible)
        except Exception:
            return None
        for node in first.walk_children(Widget):
            if node.can_focus:
                return node
        return None

    def _maybe_focus(self, title: Widget) -> None:
        """Supply initial title focus without replacing a newer control selection.

        Round-3 §9.bis.11 / PR #99(a) closure: when a
        :class:`FocusCoordinatorVM` is wired, the rail-walk gate
        cross-references `focused_slot == NAV_MENU` with Textual's
        current focus owner. The coordinator's VM-owned slot is the
        single source of truth; the Textual check stays as a
        belt-and-braces guard."""
        textual_focused = self.app.focused
        if (
            self._focus_coordinator is not None
            and textual_focused is not None
            and not self.has_focus_within
            and self._focus_coordinator.focused_slot is FocusSlot.NAV_MENU
        ):
            return
        # A later Settings selection owns focus just as the navigation rail
        # does; mount's deferred default must not redirect its next key press.
        # Textual's initial focus pass may land on our scroll container first.
        if (
            textual_focused is None
            or textual_focused is title
            or (
                isinstance(textual_focused, VerticalScroll)
                and textual_focused.parent is self
                and textual_focused.id == "settings-scroll"
            )
        ):
            title.focus()

    def focus_default(self) -> None:
        """Move Textual focus to the first focusable section
        (``S3-Compatible Connections``'s :class:`CollapsibleTitle`).
        Called by the App when NavMenu commits ENTER on the Settings
        row — the user's explicit intent to "enter" the Settings
        screen. Unlike :meth:`_maybe_focus`, this version does NOT
        gate on whether NavMenu already owns focus — the user just
        asked to leave NavMenu, so we always land the focus."""
        title = self._section_focus_target()
        if title is None:
            return
        title.focus()

    def _focus_controls(self) -> tuple[Widget, ...]:
        controls: list[Widget] = []
        for widget in self.walk_children(Widget):
            is_title = callable(getattr(widget, "action_toggle_collapsible", None))
            if not (is_title or isinstance(widget, Button)):
                continue
            # ``focusable`` also excludes a control under a disabled section; its
            # title is not disabled itself, so the per-widget check let it through.
            if not widget.focusable:
                continue
            if all(node.display for node in widget.ancestors_with_self):
                controls.append(widget)
        return tuple(controls)

    def focus_boundary(self, *, reverse: bool) -> None:
        """Focus the first or last visible Settings control."""
        controls = self._focus_controls()
        if controls:
            if self._focus_coordinator is not None:
                self._focus_coordinator.project_focused_slot(FocusSlot.SETTINGS)
            controls[-1 if reverse else 0].focus()

    def cycle_focus(self, *, reverse: bool) -> bool:
        """Move within Settings, returning false at the nav-rail boundary."""
        controls = self._focus_controls()
        focused = self.app.focused
        if focused not in controls:
            return False
        index = controls.index(focused)
        next_index = index + (-1 if reverse else 1)
        if next_index < 0 or next_index >= len(controls):
            return False
        controls[next_index].focus()
        return True

    def on_descendant_focus(self, event: events.DescendantFocus) -> None:
        if self._focus_coordinator is not None:
            self._focus_coordinator.project_focused_slot(FocusSlot.SETTINGS)

    def activate_focused(self) -> bool:
        """Activate the focused Settings control despite App priority keys."""
        focused = self.app.focused
        if focused is None or self not in focused.ancestors_with_self:
            return False
        if isinstance(focused, (Button, ModalButton)):
            focused.press()
            return True
        toggle = getattr(focused, "action_toggle_collapsible", None)
        if callable(toggle):
            toggle()
            return True
        return False


__all__ = ["SettingsView"]
