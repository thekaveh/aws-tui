"""Pane widget — single Norton-Commander column bound to :class:`PaneVM`.

MVVM with one explicit exception: column widths are computed in the
view layer because they depend on the actual rendered Pane width
(an intrinsically view-side measurement). The VM still owns every
user-visible string — the view just decides how much horizontal space
to give each column at the current Pane size.

Flicker discipline: cursor moves do NOT re-mount the entry list. Each
:class:`EntryRow` BINDS to its own :class:`EntryVM`'s per-instance
Observable and repaints itself; the Pane never reaches into a row to
push state down. That binding is also what keeps the hub's observer
count constant instead of growing by two per entry: the row listens to
one subject scoped to one entry rather than filtering a shared stream
carrying every message in the app. The Pane only re-renders the body
when ``entries`` or ``state`` change.

The Pane binds the same way, to :attr:`PaneVM.on_property_changed`. No
widget in this module subscribes to the ``MessageHub`` any more: the hub
send stays on the VM side because app-level subscribers read it across
every pane at once, which is the one job a shared stream is actually
right for.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from reactivex.abc import DisposableBase
from rich.cells import cell_len, set_cell_size
from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Horizontal, VerticalScroll
from textual.css.query import NoMatches
from textual.events import Click, Resize
from textual.widget import Widget
from textual.widgets import Static
from vmx import Message, MessageHub

from aws_tui.ui.control_chars import escape_controls
from aws_tui.ui.markup import escape_markup as _markup_escape
from aws_tui.ui.widgets._deferred_refresh import requeue_pending_refresh_on_screen_change
from aws_tui.ui.widgets._row_window import row_window
from aws_tui.ui.widgets.modal_button import ModalButton
from aws_tui.vm.file_manager.entry_vm import EntryVM
from aws_tui.vm.file_manager.pane_vm import PaneVM

if TYPE_CHECKING:
    from aws_tui.vm.file_manager.dual_pane_vm import DualPaneVM


def _truncate(text: str, max_width: int) -> str:
    """Trim names to terminal cells without splitting wide or combining glyphs."""
    if cell_len(text) <= max_width:
        return text
    if max_width <= 1:
        return set_cell_size(text, max_width)
    return set_cell_size(text, max_width - 1) + "…"


# Fixed-width columns. NAME is adaptive (fills remaining space); these
# two stay constant because their content (formatted size string, ISO
# timestamp) has a known maximum.
_SIZE_COL_WIDTH = 10
_MODIFIED_COL_WIDTH = 16

# Non-name pixels per row: cursor(1) + mark(1) + sep(1) + sep(1) + 2
# extra spaces between size and modified = 6, plus size(10) + modified(16)
# = 32 total fixed cost. NAME gets whatever's left.
_FIXED_ROW_COST = 6 + _SIZE_COL_WIDTH + _MODIFIED_COL_WIDTH  # 32

# Width subtracted from Pane.size.width to account for the surrounding
# border (1 char each side) and the VerticalScroll's scrollbar gutter.
_PANE_CHROME_PADDING = 3

# Soft bounds on the NAME column so very narrow / very wide panes still
# look reasonable.
_MIN_NAME_WIDTH = 12
_MAX_NAME_WIDTH = 64

# Initial value before the first Resize event fires — covers a typical
# two-pane split on a ~120-col terminal.
_DEFAULT_NAME_WIDTH = 24

# Rows bound above and below the viewport, so a short scroll shows rows that
# are already bound.
_OVERSCAN_ROWS = 8


def _name_width_for(pane_width: int) -> int:
    """Compute the NAME column width that, together with the two fixed
    columns, fills the usable pane content area."""
    usable = max(0, pane_width - _PANE_CHROME_PADDING)
    raw = usable - _FIXED_ROW_COST
    return max(_MIN_NAME_WIDTH, min(_MAX_NAME_WIDTH, raw))


def _column_header_for(name_width: int) -> str:
    """Header text mirroring the row layout for the given NAME width."""
    name = f"{'NAME':<{name_width}}"
    size = f"{'SIZE':>{_SIZE_COL_WIDTH}}"
    modified = f"{'MODIFIED':<{_MODIFIED_COL_WIDTH}}"
    return f"   {name} {size}  {modified}"


class EntryRow(Widget):
    """One entry row in a pane — bound to one :class:`EntryVM` at a time.

    The row subscribes to :attr:`EntryVM.on_property_changed`, the entry's
    own per-instance Observable, and repaints *this* row in place instead of
    triggering a body re-mount on the parent pane. Nothing pushes state into
    it: the owning :class:`Pane` binds it to an entry and scrolls it, and
    that is all.

    The pane keeps a fixed pool of rows and rebinds them as the view scrolls
    (see :func:`row_window`). :meth:`bind` drops the old entry's subscription
    before it takes the new one, so a change on an entry that scrolled away
    never repaints the row that showed it.

    Deliberately NOT a hub subscriber. A listing mounts one row per entry and
    ``MessageHub`` has no sender-keyed routing, so filtering it per row made
    the observer count ``6 + 2N`` and turned every message in the app into
    O(N) observer callbacks. Binding to the per-VM subject is the round-3
    §9.bis.11 / PR #103 retirement path and costs one observer on a stream
    that only ever carries this entry's own changes.

    Column widths are read from the parent Pane (which tracks its actual
    rendered size via :meth:`Pane.on_resize`), so NAME expands on wide
    panes and contracts on narrow ones while SIZE/MODIFIED stay visible.
    """

    DEFAULT_CSS = """
    EntryRow {
        height: 1;
    }
    """

    def __init__(
        self,
        entry_vm: EntryVM,
        *,
        index: int | None = None,
        id: str | None = None,
        classes: str | None = None,
    ) -> None:
        stripe = "-alt" if index is not None and index % 2 else None
        merged = " ".join(c for c in (classes, "entry-row", stripe) if c)
        super().__init__(id=id, classes=merged)
        self._entry_vm = entry_vm
        self._index = index
        self._tooltip_text: str | None = None
        self._sub: DisposableBase | None = None

    @property
    def entry_vm(self) -> EntryVM:
        return self._entry_vm

    @property
    def index(self) -> int | None:
        """The bound entry's position in the pane's filtered listing."""
        return self._index

    def bind(self, entry_vm: EntryVM, index: int) -> None:
        """Show ``entry_vm`` at listing position ``index``.

        ``-alt`` is the zebra stripe, and it follows the global index, so a
        stripe stays on its entry while the pool scrolls under it. It is an
        explicit class rather than ``:odd``/``:even``: those pseudo-classes
        would follow the pool position, and they were catastrophically slow on
        long listings (3,000 rows measured at 0.956 s -> 18.303 s).
        """
        if entry_vm is self._entry_vm and index == self._index:
            return
        self.unbind()
        self._entry_vm = entry_vm
        self._index = index
        self.set_class(bool(index % 2), "-alt")
        if self.is_attached:
            self._subscribe()
            self._sync_tooltip_from_vm()
            self.refresh()

    def unbind(self) -> None:
        """Release the subscription to the bound entry."""
        if self._sub is not None:
            self._sub.dispose()
            self._sub = None

    def _subscribe(self) -> None:
        self._apply_state_classes()
        # Bind to this entry's own observable. Only the old and new cursor
        # rows receive child is_current changes.
        self._sub = self._entry_vm.on_property_changed.subscribe(
            on_next=self._on_vm_property_changed
        )

    def _sync_tooltip(self, full_name: str | None, hint: str | None) -> None:
        """Attach the untruncated name, with the advice the pane VM supplies.

        A copy affordance *inside* the tooltip is not achievable: Textual's
        ``Tooltip`` is a ``Static`` and cannot host an interactive child, and
        ``Screen._maybe_clear_tooltip`` dismisses it as soon as the widget
        under the pointer stops being this row -- so moving the mouse toward a
        button drawn in it would destroy it first. Naming the keybinding is the
        honest alternative to drawing a control that cannot be clicked, and
        which keystroke that is, and how it reads, is
        :attr:`PaneVM.entry_tooltip_hint`'s decision, not this widget's.

        ``hint`` is ``None`` only when this row is mounted outside a
        :class:`Pane` and there is therefore no pane view model to ask; the
        tooltip is then the bare name rather than a sentence invented here.
        """
        if full_name is None:
            text = None
        elif hint is None:
            text = full_name
        else:
            text = f"{full_name}\n\n{hint}"
        if text == self._tooltip_text:
            return
        self._tooltip_text = text
        self.tooltip = Text(text) if text is not None else None

    def _sync_tooltip_from_vm(self) -> tuple[str, int]:
        """Refresh the tooltip from the bound entry; return its shown name and width."""
        vm = self._entry_vm
        host = self._find_pane()
        name_width = host.name_column_width if host is not None else _DEFAULT_NAME_WIDTH
        # Escape first: a raw control character would reach the terminal, and it
        # counts as zero cells, so the truncation would measure the wrong width.
        name = escape_controls(vm.display_name)
        shown = _truncate(name, name_width)
        # Only offer a tooltip when the column actually hid something; a
        # tooltip repeating a fully visible name is noise on every row.
        self._sync_tooltip(
            name if shown != name else None,
            host.vm.entry_tooltip_hint if host is not None else None,
        )
        return shown, name_width

    def render(self) -> Text:
        vm = self._entry_vm
        # No inline style on the cursor bar: the row's CSS class
        # (``-selected``) drives the color so theme swaps take effect
        # everywhere — including the bar — without re-rendering Python.
        shown, name_width = self._sync_tooltip_from_vm()
        name_str = set_cell_size(shown, name_width)
        size_str = f"{vm.size_display:>{_SIZE_COL_WIDTH}}"
        modified_str = f"{vm.modified_display:<{_MODIFIED_COL_WIDTH}}"
        text = Text()
        text.append(vm.cursor_glyph)
        text.append(f"{vm.mark_glyph} {name_str} {size_str}  {modified_str}")
        return text

    def on_mount(self) -> None:
        self.unbind()
        self._subscribe()

    def on_unmount(self) -> None:
        self.unbind()

    def _on_vm_property_changed(self, prop: str) -> None:
        """Repaint this row from its own view model.

        The ``refresh()`` is NOT optional. :meth:`render` draws the VM's
        ``cursor_glyph`` and ``mark_glyph``, and Textual does not repaint
        content when a class changes — so a class flip alone would leave the
        cursor bar and the ``*`` painted on the wrong row.

        Never touches ``-alt``: the zebra stripe follows the entry's position
        in the listing and is assigned only by :meth:`bind`.
        """
        if prop in ("is_current", "is_marked"):
            self._apply_state_classes()
            self.refresh()

    async def on_click(self, event: Click) -> None:
        """Click handling:

        - **Shift+click**: toggle the row's marked flag (multi-select).
          Cursor is also moved to the row so subsequent shift+clicks
          extend from a known anchor.
        - First click without shift: switch pane focus + move cursor.
        - Click on the current row of the focused pane: delegates to
          :meth:`PaneVM.activate`.
        """
        host = self._find_pane()
        if host is None:
            return

        dual_vm = host._dual_pane_vm()
        focused_before = dual_vm.focused if dual_vm is not None else None
        await host.on_click(event)
        # A click that moved the focus to this pane is the "first click": it
        # never activates the row, even when the cursor is already on it.
        switched_focus = dual_vm is not None and dual_vm.focused is not focused_before

        filtered = host.vm.filtered_entries
        try:
            target_index = filtered.index(self._entry_vm)
        except ValueError:
            return

        # Modifier-click → multi-select toggle. We accept Shift, Meta
        # (Alt, or Option on macOS) or Ctrl, the three modifier bits of an
        # xterm mouse report, because many terminals keep Shift+Click for
        # their own text selection. A report has no Command bit, so
        # Cmd+Click never arrives here; a click counts only when the
        # terminal forwards its modifier. The ".." parent link is not
        # markable.
        modifier_pressed = bool(
            getattr(event, "shift", False)
            or getattr(event, "meta", False)
            or getattr(event, "ctrl", False)
        )
        if modifier_pressed and not self._entry_vm.is_parent_link:
            host.vm.move_cursor_to(target_index)
            host.vm.toggle_mark_at(target_index)
            return

        if not self._entry_vm.is_current:
            host.vm.move_cursor_to(target_index)
            return

        if switched_focus:
            return

        await host.vm.activate(target_index)

    def _apply_state_classes(self) -> None:
        """Sync CSS classes with the entry's cursor and mark state.

        :meth:`on_mount` and :meth:`bind` run it for a new entry; every later
        change arrives through the binding in :meth:`_on_vm_property_changed`.
        It must never touch ``-alt``.
        """
        if self._entry_vm.is_current:
            self.add_class("-selected")
        else:
            self.remove_class("-selected")
        if self._entry_vm.shows_mark:
            self.add_class("-marked")
        else:
            self.remove_class("-marked")
        if self._entry_vm.is_directory:
            self.add_class("-dir")
        else:
            self.remove_class("-dir")

    def _find_pane(self) -> Pane | None:
        node: object | None = self
        while node is not None:
            if isinstance(node, Pane):
                return node
            node = getattr(node, "parent", None)
        return None


class _RowSpacer(Widget):
    """Blank rows that stand in for the entries outside the bound window.

    With one spacer above the pool and one below, the body is as tall as the
    whole listing, so the scrollbar and the scroll offsets stay those of the
    full listing.
    """

    def __init__(self) -> None:
        super().__init__()
        self.styles.height = 0

    def set_rows(self, rows: int) -> None:
        if self.styles.height is None or self.styles.height.value != rows:
            self.styles.height = rows


class _PaneBody(VerticalScroll):
    """The scrolling body of a pane; it reports scrolls and resizes to the pane."""

    # One cell, as _PANE_CHROME_PADDING budgets: Textual's two-cell default
    # cut the time off the MODIFIED column of every row once the listing scrolled.
    DEFAULT_CSS = """
    _PaneBody { scrollbar-size-vertical: 1; }
    """

    def __init__(self, on_view_change: Callable[[], None], *, id: str | None = None) -> None:
        super().__init__(id=id)
        self._on_view_change = on_view_change

    def watch_scroll_y(self, old_value: float, new_value: float) -> None:
        super().watch_scroll_y(old_value, new_value)
        if round(old_value) != round(new_value):
            self._on_view_change()

    def on_resize(self, _event: Resize) -> None:
        self._on_view_change()


# Property names on PaneVM that warrant a full body re-mount (entry-list
# identity changed or placeholder swap). Cursor moves and viewmodel-only
# updates are handled by per-row subscriptions + chrome updates.
# ``filter_text`` belongs here, not in the chrome set: ``_render_body`` mounts
# ``vm.filtered_entries``, so a chrome-only refresh left non-matching rows
# mounted and clickable while the VM's cursor indices addressed the filtered
# list — the user saw one listing and the VM addressed another.
# ``_refresh_all`` updates chrome as well, so nothing is lost by promoting it.
_BODY_REFRESH_PROPS: frozenset[str] = frozenset(
    {"entries", "state", "path", "filter_text", "filtered_entries"}
)

# Property names that only require updating the breadcrumb / header /
# footer Static widgets — cheap, no re-mount.
_CHROME_REFRESH_PROPS: frozenset[str] = frozenset({"viewmodel"})

# Property names that just need the cursor to be scrolled into view (no
# re-mount, no Static update). The per-row bindings handle the actual
# selected/unselected redraw — we only need to keep the row on-screen.
_SCROLL_TRACK_PROPS: frozenset[str] = frozenset({"cursor_index"})


class Pane(Widget):
    """Single file-manager pane.

    Binds to :attr:`PaneVM.on_property_changed`, not to the shared hub. The
    hub carries every message in the app and has no sender-keyed routing, so
    a hub filter here woke this widget for the other pane's listing, for each
    of its own entries, and for every unrelated view model -- and it could
    only tell them apart after the message had already been fanned out. The
    per-VM subject carries this pane's changes and nothing else.
    """

    # Theme tokens ($text-dim etc) live in the theme .tcss files, not in
    # DEFAULT_CSS — the latter parses before the theme overlay loads.
    DEFAULT_CSS = """
    Pane {
        layout: vertical;
        height: 1fr;
        border-title-align: left;
    }
    Pane .pane-filter-bar { height: auto; display: none; }
    Pane .pane-filter-status { height: auto; width: 1fr; }
    Pane .pane-clear-filter { min-width: 7; width: 7; height: 1; margin: 0; padding: 0; border: none; }
    Pane .pane-sort-status { height: auto; display: none; }
    """

    def __init__(
        self,
        vm: PaneVM,
        *,
        hub: MessageHub[Message],
        id: str | None = None,
        classes: str | None = None,
    ) -> None:
        super().__init__(id=id, classes=classes)
        self._vm: PaneVM = vm
        # Retained, not subscribed to: the pane binds to the VM's own
        # Observable (see the class docstring). The hub stays on the
        # construction signature because it is the transport the VM layer
        # publishes on and every call site already threads it through.
        self._hub: MessageHub[Message] = hub
        self._vm_sub: DisposableBase | None = None
        # Recomputed on every Resize. EntryRow.render reads this directly
        # so wider terminals get wider NAME columns automatically.
        self._name_column_width: int = _DEFAULT_NAME_WIDTH
        self._path_tooltip_text: str | None = None
        # The row pool, in display order. Row ``i`` shows filtered entry
        # ``self._window[i]``. A handle list for targeting only -- scrolling,
        # rebinding and column reflow -- never a mirror of view-model state:
        # each row owns its own appearance through its own binding.
        self._rows: list[EntryRow] = []
        self._window: range = range(0)
        self._window_total: int = 0
        # False while a placeholder replaces the rows.
        self._rows_shown: bool = False
        # Notice and placeholder Statics, which sit above the rows.
        self._body_statics: list[Static] = []
        self._top_spacer = _RowSpacer()
        self._bottom_spacer = _RowSpacer()
        self._body_refresh_pending: bool = False

    @property
    def vm(self) -> PaneVM:
        return self._vm

    @property
    def name_column_width(self) -> int:
        return self._name_column_width

    def compose(self) -> ComposeResult:
        vm = self._vm.viewmodel
        # The inline ``.breadcrumb`` Static is intentionally absent — the
        # same path is rendered in the pane's top border title and
        # showing it twice was redundant.
        yield Static(_column_header_for(self._name_column_width), classes="column-header")
        # VerticalScroll instead of Vertical so long listings scroll on
        # mousewheel / trackpad without extra wiring. The body holds the
        # row pool between two spacers that stand in for the unbound rows.
        with Horizontal(classes="pane-filter-bar"):
            yield Static(vm.filter_status_text, classes="pane-filter-status", markup=False)
            clear = ModalButton("Clear", button_id="clear-filter", classes="pane-clear-filter")
            # Theme button defaults are three rows high; pane chrome is compact.
            clear.styles.height = 1
            clear.styles.width = 7
            clear.styles.min_width = 7
            clear.styles.padding = 0
            clear.styles.margin = 0
            clear.styles.border = ("none", "transparent")
            yield clear
        yield Static(vm.sort_status_text, classes="pane-sort-status", markup=False)
        with _PaneBody(self._sync_window, id="pane-body"):
            yield self._top_spacer
            yield self._bottom_spacer
        yield Static(vm.summary, classes="pane-footer")

    def on_mount(self) -> None:
        self._apply_border_title()
        # ``_render_body`` calls ``body.mount(...)`` on the ``#pane-body``
        # VerticalScroll yielded by ``compose``. Textual mounts children
        # asynchronously AFTER the parent's ``on_mount`` returns, so
        # calling ``body.mount`` synchronously here raises
        # ``MountError: Can't mount widget(s) before
        # VerticalScroll(id='pane-body') is mounted`` whenever the Pane
        # is mounted dynamically (e.g. via ``host.mount(DualPane(...))``
        # from ``AwsTuiApp._mount_initial_service_view``) AND the pane
        # lands in a non-IDLE state at boot (any placeholder branch in
        # ``_render_body`` has something to mount — UNREACHABLE,
        # FORBIDDEN, AUTH_REQUIRED, EMPTY, LOADING, ERROR).
        #
        # The user-visible trigger: an S3-compatible connection whose
        # endpoint is offline at app start (MinIO not running, etc.).
        #
        # Deferring to the next refresh tick lets Textual finish
        # mounting ``pane-body`` first. Reconcile chrome as well as the
        # body after subscribing: a fast setup can update the VM after
        # ``compose`` captures its initial values but before this mount
        # callback installs the subscription.
        #
        # This matches the pattern every other
        # ``_render_body`` caller in this class uses
        # (``_on_vm_property_changed`` always goes through
        # ``call_after_refresh``).
        # Round-3 §9.bis.11 / PR #103 retirement: bind to this pane's own
        # Observable rather than filtering the shared hub. The property
        # names that used to be the hub filter's argument are now the
        # ``_on_vm_property_changed`` routing table -- the subject carries
        # only this VM's changes, so membership is the only test left.
        self._vm_sub = self._vm.on_property_changed.subscribe(on_next=self._on_vm_property_changed)
        self.call_after_refresh(self._refresh_all)
        requeue_pending_refresh_on_screen_change(
            self, lambda: self._body_refresh_pending, self._refresh_all
        )

    def on_unmount(self) -> None:
        # The binding must be released here and nowhere else: Textual gives a
        # widget no other teardown hook, and a pane left subscribed to a live
        # view model keeps re-rendering a body that is no longer in the DOM.
        if self._vm_sub is not None:
            self._vm_sub.dispose()
            self._vm_sub = None

    def on_resize(self, event: Resize) -> None:
        """Recompute NAME column width on resize and reflow the visible
        rows + header to fill the new pane width."""
        self._sync_name_width(event.size.width)

    def watch_virtual_size(self) -> None:
        # Textual can send this pane no Resize for a new size: a layout map rebuilt
        # between the mount (or a resize) and the next layout pass already holds the
        # pane at its new size, so that pass finds nothing new or resized. The size
        # still changes, and with it the virtual size, so decide here as well, once
        # the layout pass has finished (the EMR runs list had the same trap, #812).
        self.call_later(self._sync_name_width_from_layout)

    def _sync_name_width_from_layout(self) -> None:
        width = self.outer_size.width
        if width:
            self._sync_name_width(width)

    def _sync_name_width(self, pane_width: int) -> None:
        new_width = _name_width_for(pane_width)
        if new_width == self._name_column_width:
            return
        self._name_column_width = new_width
        # Update the header Static; existing EntryRow widgets pick up
        # the new width on their next refresh, which we trigger here.
        self.call_after_refresh(self._reflow_columns)

    def _reflow_columns(self) -> None:
        try:
            header = self.query_one(".column-header", Static)
        except Exception:
            return
        header.update(_column_header_for(self._name_column_width))
        # ``self._rows`` rather than a query: same O(N) walk without the DOM
        # traversal, and it cannot pick up rows that are pending removal.
        for row in self._rows:
            row.refresh()

    def set_focused(self, value: bool) -> None:
        if value:
            self.add_class("-focused")
        else:
            self.remove_class("-focused")

    def _hand_to_app(self, value: str, label: str) -> None:
        """Hand ``value`` to the app's clipboard writer, if the host has one.

        The app owns the only honest clipboard report: it has the port that
        can tell a real write from an unacknowledged OSC 52, and it has the
        toast stack. A ``Pane`` has neither -- ``DualPane.compose`` gives it
        a view model and the hub and nothing else -- so it hands the value
        up and says nothing itself.

        Duck-typed on purpose, the existing idiom in this file (see
        ``on_click``'s ``type(node).__name__ == "DualPane"``): the pane is
        mounted under a bare ``App`` in several tests, and ``ui/`` may not
        import the composition root regardless.

        It passes the value rather than calling ``action_copy_path``,
        which resolves the *focused* pane. ``on_click``'s border branch
        returns before the focus-switch fall-through, so routing through the
        action would copy the other pane's path on a border click.
        """
        handler = getattr(self.app, "copy_value", None)
        if handler is not None:
            handler(value, label)

    def copy_current_path(self) -> None:
        """Copy this pane's location. Bound to the border affordance and a key."""
        self._hand_to_app(self._vm.viewmodel.copy_path, "path")

    def on_mouse_move(self, event: object) -> None:
        """Offer the full path while the pointer is on the top border row.

        The border is chrome rather than a child widget, so it cannot carry its
        own tooltip. Textual does report pointer position relative to this
        widget over the border, so the tooltip is attached and withdrawn as the
        pointer enters and leaves row 0 -- otherwise it would appear anywhere
        over the pane, which is worse than not having it.

        Which row counts as the border is a view-side measurement, so it is
        decided here; the sentence attached to it is
        :attr:`PaneVM.path_tooltip_hint` and is decided there, alongside the
        keystroke names the pane's placeholder text already owns.
        """
        offset = getattr(event, "offset", None)
        on_border = offset is not None and offset.y == 0
        vm = self._vm.viewmodel
        path = escape_controls(vm.copy_path)
        text = f"{path}\n\n{self._vm.path_tooltip_hint}" if on_border else None
        if text != self._path_tooltip_text:
            self._path_tooltip_text = text
            self.tooltip = Text(text) if text is not None else None

    def on_leave(self, _event: object) -> None:
        """Withdraw the path tooltip when the pointer leaves the pane.

        ``on_mouse_move`` cannot do this alone: moving from the border straight
        into the body puts the pointer over an ``EntryRow``, which consumes the
        event, so the pane never sees the departure. Textual shows the hovered
        widget's own tooltip rather than this one, so a stale value is not
        visible -- but leaving it set is untidy and would surface if the pointer
        later rested on the pane's own chrome.
        """
        if self._path_tooltip_text is not None:
            self._path_tooltip_text = None
            self.tooltip = None

    async def on_click(self, event: Click) -> None:
        """Clicking anywhere in a pane switches focus to it (when applicable).

        A click on the top border row is the path-copy affordance. EntryRow
        delegates its own click here with a ROW-relative offset, where ``y`` is
        also 0, so a genuine border hit is identified by the event's own widget
        rather than by offset alone.
        """
        if isinstance(event.widget, ModalButton) and event.widget.button_id == "clear-filter":
            self._vm.set_filter_command.execute("")
            event.stop()
            return
        offset = getattr(event, "offset", None)
        if getattr(event, "widget", None) is self and offset is not None and offset.y == 0:
            self.copy_current_path()
            return
        dual_vm = self._dual_pane_vm()
        if dual_vm is None:
            return
        from aws_tui.vm.file_manager.dual_pane_vm import FocusedPane

        want = FocusedPane.LEFT if self._vm is dual_vm.left else FocusedPane.RIGHT
        if dual_vm.focused is not want:
            dual_vm.switch_focus_command.execute()
            # A click on the header or border does not move Textual focus, so it
            # stayed in the other pane's body, and the pane keys acted there.
            body = self._body()
            if body is not None and body.focusable:
                body.focus(scroll_visible=False)
            else:
                self.app.set_focus(None)

    def _dual_pane_vm(self) -> DualPaneVM | None:
        """The view model of the enclosing ``DualPane``, or ``None`` outside one."""
        node: object | None = self
        while node is not None:
            if type(node).__name__ == "DualPane":
                return getattr(node, "vm", None)
            node = getattr(node, "parent", None)
        return None

    # ── Internal ────────────────────────────────────────────────────────────

    def _apply_border_title(self) -> None:
        """Reflect the VM's live path + identity into the pane border.

        - ``border_title`` (top): the path, updates on every navigation.
        - ``border_subtitle`` (bottom): the connection identity (S3 only).

        Textual's ``_BorderTitle`` descriptor unconditionally runs the
        value through ``Content.from_markup``; there is NO per-widget
        knob to disable that. A path or S3 key containing ``[…]``
        (``/Users/me/[draft]``, ``releases[2025]/``, an
        ``s3-compatible`` connection named ``prod[us-east]``) would
        crash the render with ``MarkupError`` — escape the values
        before assignment so brackets render as literal text.
        """
        vm = self._vm.viewmodel
        # No glyph marks the path as copyable. The border title is the one
        # piece of chrome that truncates to the pane width, and a trailing
        # U+1F4CB CLIPBOARD spent two cells of it restating what the hover
        # tooltip, the footer, the help overlay and the command palette all
        # say in words -- while advertising a mouse-only affordance as if it
        # were the whole story.
        #
        # If a marker is ever wanted back here it must be an SMP
        # single-codepoint emoji such as U+1F4CB, which measures 2 cells. Do
        # NOT reach for a BMP symbol (U+2398, U+29C9) instead: those
        # measure 1, and this project already paid for that lesson through
        # PR #76 -> #77 -> #79, where BMP symbols with VS-16 came out as
        # 1-cell text outlines and broke the surrounding width maths.
        self.border_title = _markup_escape(escape_controls(vm.border_title))
        if vm.border_subtitle is not None:
            self.border_subtitle = _markup_escape(escape_controls(vm.border_subtitle))

    def _on_vm_property_changed(self, property_name: str) -> None:
        if property_name in _BODY_REFRESH_PROPS:
            # Coalesce: one ``navigate_to`` emits ``path``, ``state`` (LOADING),
            # ``entries`` and ``state`` (IDLE), and each of those used to
            # schedule its own full teardown + remount of every row. The flag
            # collapses the burst into a single callback, which then observes
            # the FINAL VM state instead of four callbacks each observing an
            # intermediate one. ``_refresh_all`` clears it first thing, so a
            # notify arriving after the render begins still schedules a fresh
            # pass.
            if self._body_refresh_pending:
                return
            self._body_refresh_pending = True
            self.call_after_refresh(self._refresh_all)
        elif property_name in _CHROME_REFRESH_PROPS:
            self.call_after_refresh(self._refresh_chrome)
        elif property_name in _SCROLL_TRACK_PROPS:
            self.call_after_refresh(self._apply_cursor)

    def _apply_cursor(self) -> None:
        """Scroll the cursor row into view. The ONE genuine view concern here.

        The two affected rows repaint from the ``is_current`` notifications
        forwarded by their own ``EntryVM`` instances.

        Scrolling is not something a row can do for itself — it is a property
        of the container — which is why it stays the Pane's job. The row may
        be outside the bound window, so the target comes from the row's
        offset, not from a widget. Like ``scroll_to_widget``, it scrolls only
        when the row leaves the viewport, and only as far as needed. The
        window then follows the scroll.
        """
        body = self._body()
        index = self._vm.cursor_index
        if (
            body is None
            or not self._rows_shown
            or not (0 <= index < len(self._vm.filtered_entries))
        ):
            return
        viewport = body.scrollable_content_region.height
        if viewport <= 0:
            return
        row_y = self._rows_origin() + index
        top = round(body.scroll_y)
        if row_y < top:
            target = row_y
        elif row_y >= top + viewport:
            target = row_y - viewport + 1
        else:
            return
        body.scroll_to(y=target, animate=False, immediate=True)

    def _refresh_chrome(self) -> None:
        """Update header / footer Statics in place — no remount."""
        try:
            header = self.query_one(".column-header", Static)
            footer = self.query_one(".pane-footer", Static)
        except NoMatches:
            return
        vm = self._vm.viewmodel
        # Header always uses the adaptive width — VM's column_header_text
        # field stays as a fallback for non-Pane consumers.
        header.update(_column_header_for(self._name_column_width))
        footer.update(vm.summary)
        self.query_one(".pane-filter-status", Static).update(vm.filter_status_text)
        self.query_one(".pane-filter-bar").display = bool(vm.filter_status_text)
        sort = self.query_one(".pane-sort-status", Static)
        sort.update(vm.sort_status_text)
        sort.display = bool(vm.sort_status_text)
        self._apply_border_title()

    def _refresh_all(self) -> None:
        # FIRST statement, deliberately: everything below reads the VM, so a
        # notify that lands mid-render must be able to queue another pass.
        self._body_refresh_pending = False
        # The screen can retain a refresh callback after this pane unmounts.
        # Releasing the subscription stops new work, not already queued work.
        if not self.is_attached:
            return
        self._refresh_chrome()
        self._render_body()

    @property
    def bound_window(self) -> range:
        """Listing indexes the row pool shows: the viewport plus the overscan."""
        return self._window

    def row_for(self, entry_vm: EntryVM) -> EntryRow | None:
        """The row that shows ``entry_vm``, or ``None`` while it is outside the window."""
        return next((row for row in self._rows if row.entry_vm is entry_vm), None)

    def _body(self) -> _PaneBody | None:
        try:
            return self.query_one("#pane-body", _PaneBody)
        except NoMatches:
            return None

    def _rows_origin(self) -> int:
        """Body offset of the first listing row: the height of the Statics above it."""
        return self._top_spacer.virtual_region.y if self._top_spacer.is_attached else 0

    def _render_body(self) -> None:
        body = self._body()
        if body is None:
            return
        for static in self._body_statics:
            static.remove()
        self._body_statics = []

        vm = self._vm.viewmodel
        statics: list[Static] = []
        if vm.listing_notice is not None:
            # Not a row: the zebra stripe and the cursor index count only rows.
            # ``markup=False``: prefixes come from the provider and may contain brackets.
            statics.append(
                Static(vm.listing_notice, classes="pane-placeholder -warning", markup=False)
            )
        if vm.placeholder_text is not None:
            placeholder_class = "pane-placeholder"
            if vm.placeholder_severity:
                placeholder_class = f"{placeholder_class} -{vm.placeholder_severity}"
            # ``markup=False``: vm.placeholder_text appends
            # ``_error_text = str(exc)`` for non-IDLE states.
            # FileNotFoundError stringifies as "[Errno 2] No such
            # file or directory: ..." — the leading "[" triggers
            # Rich's markup parser and crashes the pane render.
            # Same guard JobRunDetailPane / JobRunLogsPane already
            # apply for the same PaneState machine; the
            # file-manager pane was missed in the R24 sweep.
            placeholder = escape_controls(vm.placeholder_text, keep_newlines=True)
            statics.append(Static(placeholder, classes=placeholder_class, markup=False))
        if statics:
            body.mount(*statics, before=self._top_spacer)
        self._body_statics = statics

        self._rows_shown = vm.placeholder_text is None
        # Rebind every row: a refresh can replace the entries behind an
        # unchanged window.
        self._window = range(0)
        self._sync_window()
        self.call_after_refresh(self._apply_cursor)

    def _viewport_rows(self, body: _PaneBody) -> int:
        """Rows the body shows; the screen height until the body is laid out."""
        rows = body.scrollable_content_region.height
        return rows if rows > 0 else self.app.size.height

    def _sync_window(self) -> None:
        """Bind the row pool to the rows around the viewport.

        Runs on a listing change, a scroll and a resize. The pool grows or
        shrinks only when the window size changes: a resize, or a listing
        shorter than the window. Otherwise the same rows are rebound, which is
        what keeps every restyle and layout independent of the listing size.
        """
        body = self._body()
        if body is None or not self.is_attached:
            return
        # The live listing, not a copy taken at render time: a scroll that
        # lands before a coalesced re-render must not bind a replaced entry.
        entries = self._vm.filtered_entries if self._rows_shown else ()
        total = len(entries)
        window = row_window(
            total,
            self._viewport_rows(body),
            round(body.scroll_y) - self._rows_origin(),
            _OVERSCAN_ROWS,
        )
        if (window, total) == (self._window, self._window_total) and len(self._rows) == len(window):
            return
        size = len(window)
        extra = self._rows[size:]
        del self._rows[size:]
        for row in extra:
            row.unbind()
            row.remove()
        for slot, row in enumerate(self._rows):
            index = window.start + slot
            row.bind(entries[index], index)
        if len(self._rows) < size:
            # ONE batched mount, not one call per row: ``Widget.mount``
            # schedules a ``update_styles`` callback over the parent's children
            # on every call, so a per-row loop is O(N^2) in scheduled callbacks.
            new_rows = [
                EntryRow(entries[index], index=index)
                for index in range(window.start + len(self._rows), window.stop)
            ]
            body.mount(*new_rows, before=self._bottom_spacer)
            self._rows.extend(new_rows)
        self._top_spacer.set_rows(window.start)
        self._bottom_spacer.set_rows(total - window.stop)
        self._window = window
        self._window_total = total


__all__ = ["EntryRow", "Pane"]
