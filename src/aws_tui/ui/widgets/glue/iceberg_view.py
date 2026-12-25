from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from functools import partial
from inspect import isawaitable
from typing import ClassVar, Literal, TypeAlias, cast

from reactivex.abc import DisposableBase
from rich.cells import cell_len
from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Horizontal
from textual.errors import NoWidget
from textual.events import Click
from textual.message import Message as TextualMessage
from textual.widget import Widget
from textual.widgets import Button, DataTable, Static
from textual.worker import Worker

from aws_tui.domain.iceberg import (
    IcebergDataFile,
    IcebergHistoryEntry,
    IcebergManifest,
    IcebergPartition,
    IcebergQueryPlan,
    IcebergReference,
    IcebergSnapshot,
)
from aws_tui.domain.iceberg_interpretation import content_label
from aws_tui.ui.actions import ActionDispatcher
from aws_tui.ui.control_chars import escape_controls
from aws_tui.ui.widgets._deferred_refresh import requeue_pending_refresh_on_screen_change
from aws_tui.ui.widgets._worker import DeferredWorkerMixin
from aws_tui.ui.widgets.glue.detail_rows import display_time, display_value, state_placeholder
from aws_tui.ui.widgets.glue.iceberg_info import (
    IcebergInfoModal,
    comparison_text,
    observation_text,
    reference_text,
    snapshot_text,
)
from aws_tui.vm.file_manager.pane_vm import PaneState
from aws_tui.vm.glue.iceberg_vm import GlueIcebergVM, IcebergRow, IcebergView

# The pane's own display selector. ``GlueIcebergVM.active_view`` only knows
# about the six metadata panes -- "preview" is a widget-local display mode
# layered on top, since the Peek pane binds to a wholly separate child VM
# (``IcebergPreviewVM``) that the metadata VM has no notion of selecting.
_TabView: TypeAlias = IcebergView | Literal["preview"]

# Every preview scan runs in this one group on this one node. Textual's
# ``exclusive=True`` only cancels within the same node AND group, so a second
# owner elsewhere -- GluePage.action_load_more used to be one -- would not be
# serialized against it: two scans would race the port's single connection and
# each bump the row limit.
_PREVIEW_WORKER_GROUP = "glue-iceberg-preview"

_PLAN_REFUSED_TOOLTIP = (
    "Nothing was read: the Athena plan was not visible in full. "
    "Make the window larger or close what covers this pane, then press Retry."
)

# ``_VIEW_ORDER[0]`` typed narrowly, for the "Peek became unavailable" fallback
# in ``_refresh`` -- ``select_view`` only accepts ``IcebergView``, not the
# wider ``_TabView`` indexing ``_VIEW_ORDER`` would otherwise produce.
_FIRST_METADATA_VIEW: IcebergView = "snapshots"

_VIEW_ORDER: tuple[_TabView, ...] = (
    "snapshots",
    "history",
    "manifests",
    "files",
    "partitions",
    "refs",
    "preview",
)
_VIEW_LABELS: dict[_TabView, str] = {
    "snapshots": "Snaps",
    "history": "Hist",
    "manifests": "Mnfst",
    "files": "Files",
    "partitions": "Parts",
    "refs": "Refs",
    "preview": "Peek",
}


class _IcebergTab(Static, can_focus=True):
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("enter,space", "select", "Select", show=False),
    ]

    class Selected(TextualMessage):
        def __init__(self, view: _TabView) -> None:
            super().__init__()
            self.view = view

    def __init__(self, view: _TabView) -> None:
        super().__init__(
            _VIEW_LABELS[view],
            id=f"glue-iceberg-tab-{view}",
            classes="glue-iceberg-tab",
            markup=False,
        )
        self.view = view
        self.tooltip = (
            "Peek at table rows via DuckDB" if view == "preview" else f"Show Iceberg {view}"
        )

    def on_click(self, _event: Click) -> None:
        self.focus()
        self.action_select()

    def action_select(self) -> None:
        self.post_message(self.Selected(self.view))


class GlueIcebergView(DeferredWorkerMixin, Widget):
    DEFAULT_CSS: ClassVar[str] = """
    GlueIcebergView {
        width: 1fr;
        height: 3fr;
        min-height: 8;
        layout: grid;
        grid-size: 1 5;
        grid-rows: 1 1 1fr 3 3;
        grid-columns: 1fr;
        border-title-align: left;
    }
    GlueIcebergView > #glue-iceberg-tabs {
        width: 1fr;
        height: 1;
        layout: horizontal;
    }
    GlueIcebergView .glue-iceberg-tab {
        width: 1fr;
        height: 1;
        content-align: center middle;
        text-overflow: ellipsis;
    }
    GlueIcebergView > #glue-iceberg-status {
        width: 1fr;
        height: 1;
        padding: 0 1;
        text-overflow: ellipsis;
    }
    GlueIcebergView > #glue-iceberg-table {
        width: 1fr;
        height: 1fr;
        scrollbar-size: 1 1;
    }
    GlueIcebergView > #glue-iceberg-controls {
        width: 1fr;
        height: 3;
        layout: horizontal;
        align-horizontal: right;
    }
    GlueIcebergView #glue-iceberg-footer {
        width: 1fr;
        height: 3;
        padding: 0 1;
        text-align: left;
        text-overflow: ellipsis;
    }
    GlueIcebergView #glue-iceberg-more,
    GlueIcebergView #glue-iceberg-retry,
    GlueIcebergView #glue-iceberg-time-travel {
        width: 5;
        min-width: 5;
        height: 3;
        margin: 0 0 0 1;
    }
    GlueIcebergView #glue-iceberg-info {
        width: 8;
        min-width: 8;
        height: 3;
        margin: 0 0 0 1;
    }
    """

    def __init__(self, vm: GlueIcebergVM, *, id: str | None = None) -> None:
        super().__init__(id=id, classes="glue-pane glue-iceberg-view")
        self._vm = vm
        self._sub: DisposableBase | None = None
        self._preview_sub: DisposableBase | None = None
        # Widget-local display selector -- see the ``_TabView`` comment above.
        self._preview_active = False
        self._suppress_highlight = False
        self._refresh_pending = False
        self._table_snapshot: object | None = None
        self._release_plan_presenter: Callable[[], None] | None = None
        self._plan_paints: set[asyncio.Future[bool]] = set()
        self._plan_presentation_lock = asyncio.Lock()
        self._shown_plan: IcebergQueryPlan | None = None
        self._info_modal: IcebergInfoModal | None = None
        self._info_context: object | None = None

    def compose(self) -> ComposeResult:
        with Horizontal(id="glue-iceberg-tabs"):
            # Composed unconditionally, like its six siblings: ``compose()``
            # runs once at mount, but ``preview.available`` can become True
            # *after* mount (the common case -- landing on a Hive table
            # first, then navigating to an Iceberg one). A tab only created
            # when ``available`` happens to be true at mount time is a
            # feature some users could never reach. Visibility is instead
            # driven live, in ``_refresh``, exactly like ``self.display =
            # self._vm.available`` already drives the whole widget.
            for view in _VIEW_ORDER:
                yield _IcebergTab(view)
        yield Static("", id="glue-iceberg-status", markup=False)
        yield DataTable(
            id="glue-iceberg-table",
            cursor_type="row",
            zebra_stripes=True,
            header_height=1,
        )
        yield Static("", id="glue-iceberg-footer", markup=False)
        with Horizontal(id="glue-iceberg-controls"):
            yield Button(
                "Info",
                id="glue-iceberg-info",
                compact=True,
                flat=True,
                tooltip="Explain loaded metadata or compare snapshots",
            )
            yield Button(
                "↓",
                id="glue-iceberg-more",
                compact=True,
                flat=True,
                tooltip="Load more Iceberg metadata",
            )
            yield Button(
                "↻",
                id="glue-iceberg-retry",
                compact=True,
                flat=True,
                tooltip="Retry Iceberg metadata",
            )
            yield Button(
                "↗",
                id="glue-iceberg-time-travel",
                compact=True,
                flat=True,
                tooltip="Open selected snapshot in Athena",
            )

    def on_mount(self) -> None:
        self.border_title = "Iceberg metadata"
        self._release_plan_presenter = self._vm.set_plan_presenter(self._present_metadata_plan)
        self._refresh()
        self._sub = self._vm.on_property_changed.subscribe(on_next=self._on_vm_changed)
        # The Peek pane binds directly to its own child VM's Observable --
        # never filtered from the shared hub, never pushed in by the parent.
        self._preview_sub = self._vm.preview.on_property_changed.subscribe(
            on_next=self._on_preview_changed
        )
        requeue_pending_refresh_on_screen_change(
            self, lambda: self._refresh_pending, self._flush_refresh
        )

    def on_unmount(self) -> None:
        if self._info_modal is not None:
            self._info_modal.invalidate()
        if self._release_plan_presenter is not None:
            self._release_plan_presenter()
            self._release_plan_presenter = None
        for pending in self._plan_paints:
            if not pending.done():
                pending.set_result(False)
        self._plan_paints.clear()
        self._shown_plan = None
        if self._sub is not None:
            self._sub.dispose()
            self._sub = None
        if self._preview_sub is not None:
            self._preview_sub.dispose()
            self._preview_sub = None

    def _plan_can_be_seen(self, plan: IcebergQueryPlan) -> bool:
        return (
            self.is_attached
            and self._vm.available
            and self._vm.table_ref == plan.table_ref
            and self.app.screen is self.screen
            and all(
                node.display and node.visible
                for node in self.ancestors_with_self
                if isinstance(node, Widget)
            )
        )

    async def _present_metadata_plan(self, plan: IcebergQueryPlan) -> bool:
        # Serialize presentation frames, not provider reads. Every admitted
        # read must have its own visible plan before it can reach Athena.
        async with self._plan_presentation_lock:
            if not self.is_attached:
                return False
            self._shown_plan = plan
            self._refresh()
            if not self._plan_can_be_seen(plan):
                self._shown_plan = None
                return False
            pending: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
            self._plan_paints.add(pending)
            try:
                if not self.call_after_refresh(self._acknowledge_plan_paint, plan, pending):
                    return False
                return await pending
            finally:
                self._plan_paints.discard(pending)
                if self._shown_plan is plan:
                    self._shown_plan = None
                if self.is_attached:
                    self._schedule_refresh()

    def _acknowledge_plan_paint(
        self,
        plan: IcebergQueryPlan,
        pending: asyncio.Future[bool],
    ) -> None:
        if pending.done():
            return
        footer = self.query_one("#glue-iceberg-footer", Static)
        accepted = self._shown_plan is plan and self._plan_can_be_seen(plan)
        if accepted:
            try:
                geometry = self.screen.find_widget(footer)
                content = footer.content_region
                lines = str(footer.render()).splitlines()
                accepted = (
                    geometry.visible_region.intersection(self.screen.region).contains_region(
                        content
                    )
                    and content.height >= len(lines)
                    and content.width >= max(map(cell_len, lines))
                    and all(
                        self.screen.get_widget_at(content.x + x, content.y + y)[0] is footer
                        for y, line in enumerate(lines)
                        for x in range(cell_len(line))
                    )
                )
            except NoWidget:
                accepted = False
        pending.set_result(accepted)

    def focus_targets(self) -> tuple[Widget, ...]:
        """Return the complete enabled Iceberg interaction surface."""
        if not self.display:
            return ()
        candidates = (
            *self.query(_IcebergTab),
            self.query_one("#glue-iceberg-table", DataTable),
            self.query_one("#glue-iceberg-info", Button),
            self.query_one("#glue-iceberg-more", Button),
            self.query_one("#glue-iceberg-retry", Button),
            self.query_one("#glue-iceberg-time-travel", Button),
        )
        return tuple(
            widget
            for widget in candidates
            if widget.display and not widget.disabled and widget.can_focus
        )

    def _activation_target(self, focused: Widget) -> Widget | None:
        ancestors = set(focused.ancestors_with_self)
        return next(
            (
                candidate
                for candidate in self.focus_targets()
                if candidate in ancestors and isinstance(candidate, (_IcebergTab, Button))
            ),
            None,
        )

    def can_activate_focused(self, focused: Widget) -> bool:
        """Rows are focusable for inspection; only tabs and buttons activate."""
        return self._activation_target(focused) is not None

    def activate_focused(self, focused: Widget) -> bool:
        """Activate a supported focused control through its public action."""
        target = self._activation_target(focused)
        if isinstance(target, _IcebergTab):
            target.action_select()
            return True
        if isinstance(target, Button):
            target.press()
            return True
        return False

    def on__iceberg_tab_selected(self, event: _IcebergTab.Selected) -> None:
        view = event.view
        if view == "preview":
            self._preview_active = True
            # Cache the current binding/snapshot request. Changing the Snaps
            # selection needs a new scan; unchanged failed attempts use Retry.
            self._request_preview_load()
            self._schedule_refresh()
            return
        self._preview_active = False
        self._run_lifecycle_worker(
            partial(self._vm.select_view, view),
            group="glue-iceberg-select-view",
        )
        self._schedule_refresh()

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        if (
            self._suppress_highlight
            or self._preview_active
            or event.cursor_row != event.data_table.cursor_row
            or self._vm.active_view != "snapshots"
            or event.cursor_row >= len(self._vm.snapshots)
        ):
            return
        self._vm.select_snapshot(self._vm.snapshots[event.cursor_row].snapshot_id)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "glue-iceberg-info":
            self.show_info()
        elif event.button.id == "glue-iceberg-more":
            if self._preview_active:
                # The Peek pane's honest load-more: a real second DuckDB
                # scan at the next row-limit step, unlike the sibling panes'
                # local-window widen.
                self.request_preview_load_more()
            else:
                self._run_lifecycle_worker(
                    self._vm.load_more,
                    group="glue-iceberg-load-more",
                )
        elif event.button.id == "glue-iceberg-retry":
            if self._preview_active:
                self._run_lifecycle_worker(
                    partial(self._vm.preview.load, self._vm.selected_snapshot_id),
                    group=_PREVIEW_WORKER_GROUP,
                )
            else:
                self._run_lifecycle_worker(
                    self._vm.retry,
                    group="glue-iceberg-retry",
                )
        elif event.button.id == "glue-iceberg-time-travel":
            self._time_travel_selected()

    def _on_vm_changed(self, _property_name: str) -> None:
        if self._info_modal is not None and self._info_context != self._interpretation_context():
            self._info_modal.invalidate()
        self._schedule_refresh()

    def _interpretation_context(self) -> object:
        return (
            self._vm.table_ref,
            self._vm.available,
            self._vm.active_view,
            self._vm.state,
            self._vm.selected_snapshot_id,
            self._vm.observed_at_for(self._vm.active_view),
        )

    @property
    def info_available(self) -> bool:
        if not self._vm.available or self._preview_active:
            return False
        if self._vm.state not in {PaneState.IDLE, PaneState.EMPTY}:
            return False
        if self._vm.active_view == "snapshots":
            return self._vm.selected_snapshot_detail is not None
        if self._vm.active_view in {"files", "partitions"}:
            return self._vm.observed_at_for(self._vm.active_view) is not None
        return self._vm.active_view == "refs" and bool(self._vm.items)

    def show_info(self) -> None:
        """Open explanations of already fetched rows; never start a read."""
        ref = self._vm.table_ref
        if not self.info_available or ref is None or self._info_modal is not None:
            return
        view = self._vm.active_view
        choices: tuple[tuple[str, Callable[[], str]], ...]
        if view == "snapshots":

            def detail() -> str:
                snapshot = self._vm.selected_snapshot_detail
                return snapshot_text(snapshot) if snapshot is not None else "Snapshot unknown"

            def pin() -> str:
                if self._vm.pin_comparison_snapshot():
                    return f"Pinned historical snapshot A: {self._vm.comparison_snapshot_id}\nClose, select another snapshot, then choose Compare A with selected B."
                return "Snapshot is no longer available"

            def compare() -> str:
                comparison = self._vm.snapshot_comparison
                return (
                    comparison_text(comparison)
                    if comparison is not None
                    else "Pin snapshot A first; then select snapshot B."
                )

            choices = (
                ("Snapshot details", detail),
                ("Pin selected snapshot as A", pin),
                ("Compare A with selected B", compare),
            )
        elif view in {"files", "partitions"}:
            summary = self._vm.observation_for(view)
            if summary is None:
                return
            text = observation_text(summary, pinned_snapshot=self._vm.comparison_snapshot_id)
            if view == "files":
                text += "\n\nRaw content codes in fetched rows: " + ", ".join(
                    content_label(code) for code in self._vm.observed_file_content_codes
                )
            choices = (("Current observation summary", lambda: text),)
        else:
            index = self.query_one("#glue-iceberg-table", DataTable).cursor_row
            if not 0 <= index < len(self._vm.items):
                return
            text = reference_text(cast(IcebergReference, self._vm.items[index]))
            choices = (("Selected reference retention", lambda: text),)
        coverage = self._vm.coverage_for(view)
        # A provider name can hold ESC, a C1 control or a line feed.
        connection, region, catalog, database, table_name = (
            escape_controls(part)
            for part in (
                ref.connection_name,
                ref.region,
                ref.catalog_name,
                ref.database_name,
                ref.table_name,
            )
        )
        identity = (
            f"{connection} · {region}\n{catalog}.{database}.{table_name}\n"
            f"{view} · coverage {coverage.status if coverage else 'unknown'} · "
            f"row cap {coverage.row_limit if coverage else 'unknown'} · "
            f"observed {display_time(self._vm.observed_at_for(view))}"
        )
        self._info_context = self._interpretation_context()
        self._info_modal = IcebergInfoModal(identity, choices)
        self.app.push_screen(self._info_modal, self._info_closed)

    def _info_closed(self, _result: None) -> None:
        self._info_modal = None
        self._info_context = None

    def _on_preview_changed(self, _property_name: str) -> None:
        self._schedule_refresh()

    def request_preview_load_more(self) -> None:
        """Start a preview load-more in this widget's single worker group.

        Public because ``GluePage.action_load_more`` must route here rather than
        start its own worker -- see ``_PREVIEW_WORKER_GROUP``.
        """
        if not self._preview_active:
            return
        self._run_lifecycle_worker(
            partial(self._vm.preview.load_more, self._vm.selected_snapshot_id),
            group=_PREVIEW_WORKER_GROUP,
        )

    def _request_preview_load(self) -> None:
        """Start the first scan for the current binding/snapshot request.

        ``ensure_loaded`` is idempotent per request, so this is safe to call
        from ``_refresh``; the guard here only avoids spawning a worker that
        would immediately return.
        """
        if not self._vm.preview.needs_load_for(self._vm.selected_snapshot_id):
            return
        self._run_lifecycle_worker(
            partial(self._vm.preview.ensure_loaded, self._vm.selected_snapshot_id),
            group=_PREVIEW_WORKER_GROUP,
        )

    def _schedule_refresh(self) -> None:
        if self._refresh_pending:
            return
        self._refresh_pending = True
        self.call_after_refresh(self._flush_refresh)

    def _flush_refresh(self) -> None:
        self._refresh_pending = False
        self._refresh()

    def _refresh(self) -> None:
        try:
            table = self.query_one("#glue-iceberg-table", DataTable)
            status = self.query_one("#glue-iceberg-status", Static)
            footer = self.query_one("#glue-iceberg-footer", Static)
            more = self.query_one("#glue-iceberg-more", Button)
            retry = self.query_one("#glue-iceberg-retry", Button)
            time_travel = self.query_one("#glue-iceberg-time-travel", Button)
            info = self.query_one("#glue-iceberg-info", Button)
        except Exception:
            return
        self.display = self._vm.available
        if not self._vm.available:
            return
        if self._preview_active and not self._vm.preview.available:
            # Peek was active and just stopped being available (e.g. the
            # user navigated to a different Iceberg table with no usable S3
            # location). Never leave the pane sitting on a tab that is about
            # to be hidden -- fall back to the first tab, exactly like the
            # widget would show on first mount.
            self._preview_active = False
            self._run_lifecycle_worker(
                partial(self._vm.select_view, _FIRST_METADATA_VIEW),
                group="glue-iceberg-select-view",
            )
        active = self._current_view()
        for tab in self.query(_IcebergTab):
            tab.set_class(tab.view == active, "-active")
            if tab.view == "preview":
                tab.display = self._vm.preview.available
        selected_snapshot_id = self._vm.selected_snapshot_id
        self._suppress_highlight = True
        try:
            if active == "preview":
                preview = self._vm.preview
                # Navigating to another Iceberg table rebinds the preview while
                # Peek stays active; no tab selection re-fires, so without this
                # the pane showed an empty table for a table it never read.
                self._request_preview_load()
                table_snapshot: object = ("preview", preview.columns, preview.rows)
                if table_snapshot != self._table_snapshot:
                    self._table_snapshot = table_snapshot
                    table.clear(columns=True)
                    for index, column in enumerate(preview.columns):
                        table.add_column(
                            Text(escape_controls(column)),
                            key=f"glue-iceberg-preview-column-{index}",
                        )
                    for index, preview_row in enumerate(preview.rows):
                        table.add_row(
                            *(
                                Text(
                                    "NULL"
                                    if value is None
                                    else escape_controls(value, keep_newlines=True),
                                    style="dim italic" if value is None else "",
                                    no_wrap=True,
                                )
                                for value in preview_row
                            ),
                            key=f"iceberg-preview-row-{index}",
                        )
            else:
                items = self._vm.items
                table_snapshot = (active, items)
                if table_snapshot != self._table_snapshot:
                    shown = self._table_snapshot
                    self._table_snapshot = table_snapshot
                    start = 0
                    if (
                        isinstance(shown, tuple)
                        and len(shown) == 2
                        and shown[0] == active
                        and len(items) > len(shown[1])
                        and items[: len(shown[1])] == shown[1]
                    ):
                        # Load more only adds rows: append them, so the cursor
                        # and the scroll position stay where the user left them.
                        start = len(shown[1])
                    else:
                        table.clear(columns=True)
                        columns = _columns(active)
                        for index, column in enumerate(columns):
                            table.add_column(Text(column), key=f"glue-iceberg-column-{index}")
                    for index, row in enumerate(items[start:], start):
                        row_key = (
                            f"iceberg-snapshot-{cast(IcebergSnapshot, row).snapshot_id}"
                            if active == "snapshots"
                            else f"iceberg-row-{index}"
                        )
                        table.add_row(
                            *(
                                Text(escape_controls(cell, keep_newlines=True), no_wrap=True)
                                for cell in _cells(active, row)
                            ),
                            key=row_key,
                        )
                if active == "snapshots" and self._vm.snapshots:
                    selected_index = next(
                        (
                            index
                            for index, row in enumerate(self._vm.snapshots)
                            if row.snapshot_id == selected_snapshot_id
                        ),
                        0,
                    )
                    selected_snapshot_id = self._vm.snapshots[selected_index].snapshot_id
                    table.move_cursor(row=selected_index)
                    self._vm.select_snapshot(selected_snapshot_id)
        finally:
            self.call_after_refresh(self._enable_highlight)
        if active == "preview":
            preview = self._vm.preview
            placeholder = state_placeholder(
                preview.state,
                error_text=preview.error_text,
                empty_text="No preview rows",
            )
            status.update(
                placeholder[0]
                if placeholder is not None and preview.state is not PaneState.IDLE
                else ""
            )
            status.tooltip = Text(preview.error_text) if preview.error_text else None
            status.set_class(preview.state is PaneState.FORBIDDEN, "-warning")
            status.set_class(preview.state is PaneState.ERROR, "-error")
            snapshot_suffix = (
                f" · snapshot {preview.snapshot_id}" if preview.snapshot_id is not None else ""
            )
            footer.update(
                Text(f"{preview.error_text}{snapshot_suffix}")
                if preview.state is PaneState.ERROR and preview.error_text
                else f"{len(preview.rows)} rows · limit {preview.limit}{snapshot_suffix}"
            )
            more.disabled = not preview.has_more or preview.state is PaneState.LOADING
            retry.display = preview.snapshot_id != selected_snapshot_id or preview.state in {
                PaneState.AUTH_REQUIRED,
                PaneState.FORBIDDEN,
                PaneState.ERROR,
                # A scan cancelled before it returned rows rests on EMPTY.
                # Without retry here the pane offers the user no way back.
                PaneState.EMPTY,
            }
            retry.disabled = preview.state is PaneState.LOADING
        else:
            placeholder = state_placeholder(
                self._vm.state,
                error_text=self._vm.error_text,
                empty_text=f"No Iceberg {active}",
            )
            refused = self._vm.plan_refused_text
            status.update(
                refused
                if refused is not None
                else placeholder[0]
                if placeholder is not None and self._vm.state is not PaneState.IDLE
                else ""
            )
            status.tooltip = (
                Text(_PLAN_REFUSED_TOOLTIP)
                if refused is not None
                else Text(self._vm.error_text)
                if self._vm.error_text
                else None
            )
            status.set_class(
                self._vm.state is PaneState.FORBIDDEN or refused is not None, "-warning"
            )
            status.set_class(self._vm.state is PaneState.ERROR, "-error")
            suffix = " · more available" if self._vm.has_more else ""
            visible = len(self._vm.items) if self._vm.state is PaneState.IDLE else 0
            coverage = self._vm.coverage
            evidence = (
                f"\n{coverage.status} {coverage.collection}\nmetadata row limit {coverage.row_limit}"
                if coverage is not None
                else "\ncoverage unknown"
            )
            footer.update(f"{visible} visible · {self._vm.fetched_count} fetched{suffix}{evidence}")
            more.disabled = not self._vm.has_more or self._vm.state is PaneState.LOADING
            retry.display = refused is not None or self._vm.state in {
                PaneState.AUTH_REQUIRED,
                PaneState.FORBIDDEN,
                PaneState.UNREACHABLE,
                PaneState.ERROR,
            }
            retry.disabled = self._vm.state is PaneState.LOADING
        plan = self._shown_plan
        if plan is not None:
            if self._vm.state_for(cast(IcebergView, plan.collection)) is PaneState.LOADING:
                coverage = self._vm.coverage_for(cast(IcebergView, plan.collection))
                # The footer has 3 lines of 29 cells at 80 columns, and a plan
                # that does not fit is refused, so keep each line within that.
                footer.update(
                    f"Athena {plan.collection} LIMIT {plan.request_limit}\n"
                    f"Keep {plan.row_limit}, coverage {coverage.status if coverage is not None else 'unknown'}\n"
                    "Row cap ≠ scan bytes or cost"
                )
                ref = plan.table_ref
                # The plan SQL is one line, so its only line feed is a name's.
                connection, region, catalog, database, table_name, sql = (
                    escape_controls(part)
                    for part in (
                        ref.connection_name,
                        ref.region,
                        ref.catalog_name,
                        ref.database_name,
                        ref.table_name,
                        plan.sql,
                    )
                )
                footer.tooltip = Text(
                    f"{connection} · {region}\n{catalog}.{database}.{table_name}\n{sql}"
                )
            else:
                self._shown_plan = None
                footer.tooltip = None
        else:
            footer.tooltip = None
        time_travel.disabled = not self._vm.can_time_travel_in_athena
        info.disabled = not self.info_available

    def _current_view(self) -> _TabView:
        return "preview" if self._preview_active else self._vm.active_view

    @property
    def preview_active(self) -> bool:
        """True when Peek is the active tab.

        Public so the page-level ``l`` / palette load-more router
        (``GluePage._load_more_target``) can tell the Peek pane's honest
        second query apart from the six metadata panes' local-window pager
        -- both are reached through the same ``#glue-iceberg-table``, so the
        distinction cannot be read off a focused widget id alone.
        """
        return self._preview_active

    def _enable_highlight(self) -> None:
        self._suppress_highlight = False

    def _time_travel_selected(self) -> None:
        self._run_dispatch_worker(
            lambda: cast(ActionDispatcher, self.app).action_dispatch("glue.time_travel_in_athena"),
            group="glue-iceberg-time-travel",
        )

    def _run_dispatch_worker(
        self,
        dispatch: Callable[[], Awaitable[None] | None],
        *,
        group: str,
    ) -> Worker[None]:
        async def deferred() -> None:
            result = dispatch()
            if isawaitable(result):
                await result

        return self.run_worker(deferred, exclusive=True, group=group)


def _columns(view: IcebergView) -> tuple[str, ...]:
    return {
        "snapshots": ("Committed", "Snapshot", "Parent", "Operation"),
        "history": ("Current at", "Snapshot", "Parent", "Ancestor"),
        "manifests": ("Path", "Bytes", "Spec", "Snapshot", "Added", "Existing", "Deleted"),
        "files": ("Path", "Format", "Spec", "Records", "Bytes", "Content"),
        "partitions": ("Partition", "Records", "Files", "Bytes", "Snapshot"),
        "refs": ("Name", "Type", "Snapshot", "Ref age", "Keep", "Snapshot age"),
    }[view]


def _cells(view: IcebergView, item: IcebergRow) -> tuple[str, ...]:
    if view == "snapshots":
        snapshot = cast(IcebergSnapshot, item)
        return (
            display_time(snapshot.committed_at),
            str(snapshot.snapshot_id),
            display_value(snapshot.parent_id),
            snapshot.operation,
        )
    if view == "history":
        history = cast(IcebergHistoryEntry, item)
        return (
            display_time(history.made_current_at),
            str(history.snapshot_id),
            display_value(history.parent_id),
            display_value(history.is_current_ancestor),
        )
    if view == "manifests":
        manifest = cast(IcebergManifest, item)
        return (
            manifest.path,
            str(manifest.length),
            str(manifest.partition_spec_id),
            str(manifest.added_snapshot_id),
            str(manifest.added_data_files_count),
            str(manifest.existing_data_files_count),
            str(manifest.deleted_data_files_count),
        )
    if view == "files":
        data_file = cast(IcebergDataFile, item)
        return (
            data_file.file_path,
            data_file.file_format,
            str(data_file.spec_id),
            str(data_file.record_count),
            str(data_file.file_size_in_bytes),
            str(data_file.content),
        )
    if view == "partitions":
        partition = cast(IcebergPartition, item)
        values = " / ".join(f"{name}={display_value(value)}" for name, value in partition.values)
        return (
            values,
            str(partition.record_count),
            str(partition.file_count),
            str(partition.total_data_file_size_in_bytes),
            display_value(partition.last_updated_snapshot_id),
        )
    reference = cast(IcebergReference, item)
    return (
        reference.name,
        reference.ref_type,
        str(reference.snapshot_id),
        display_value(reference.max_reference_age_in_ms),
        display_value(reference.min_snapshots_to_keep),
        display_value(reference.max_snapshot_age_in_ms),
    )


__all__ = ["GlueIcebergView"]
