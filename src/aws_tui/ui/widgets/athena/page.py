from __future__ import annotations

from collections.abc import Awaitable, Callable
from functools import partial
from typing import ClassVar, cast

from reactivex.abc import DisposableBase
from textual import events
from textual.app import ComposeResult
from textual.containers import Container, Horizontal, VerticalScroll
from textual.css.query import NoMatches
from textual.widget import Widget
from textual.widgets import Button, DataTable, OptionList, TextArea
from vmx import Message, MessageHub

from aws_tui.domain.query import QueryContext
from aws_tui.infra.keymap_store import KeymapStore
from aws_tui.ui.widgets._focus_guard import focus_rests_within, is_on_active_screen
from aws_tui.ui.widgets._worker import DeferredWorkerMixin
from aws_tui.ui.widgets.athena.authoring_dialogs import ask_sql_confirmation
from aws_tui.ui.widgets.athena.drafts_modal import AthenaDraftsModal, DraftModalResult
from aws_tui.ui.widgets.athena.history_view import AthenaHistoryView
from aws_tui.ui.widgets.athena.load_more_button import AthenaLoadMoreButton
from aws_tui.ui.widgets.athena.query_view import AthenaQueryView
from aws_tui.ui.widgets.athena.results_view import AthenaResultsView
from aws_tui.ui.widgets.athena.saved_view import AthenaSavedView
from aws_tui.ui.widgets.context_picker import ContextOption, ContextPicker
from aws_tui.ui.widgets.glue.detail_rows import DetailRows, ResourceListPane
from aws_tui.ui.widgets.overlay_option_list import PickerOpenIntent
from aws_tui.ui.widgets.service_source_header import ServiceSourceHeader
from aws_tui.ui.widgets.service_tab_strip import ServiceTabStrip
from aws_tui.vm.athena.page_vm import AthenaPageVM, AthenaView
from aws_tui.vm.chrome.focus_coordinator_vm import FocusCoordinatorVM, FocusSlot
from aws_tui.vm.file_manager.pane_vm import PaneState
from aws_tui.vm.service_source_vm import ServiceSourceContext

_VIEW_ORDER: tuple[AthenaView, ...] = ("query", "history", "results", "saved")
# The page VM properties that refresh the page.
_PAGE_PROPERTIES = frozenset(
    (
        "active_view",
        "selected_table_ref",
        "context",
        "workgroups",
        "catalogs",
        "databases",
        "workgroups_state",
        "catalogs_state",
        "databases_state",
        "workgroups_error_text",
        "catalogs_error_text",
        "databases_error_text",
        "workgroup_detail",
        "workgroup_detail_state",
        "workgroup_detail_error_text",
        "is_loading_more_workgroups",
        "is_loading_more_catalogs",
        "is_loading_more_databases",
    )
)
# A restored focus target is retried on a short timer, for about one second, before falling back.
_DRAFTS_FOCUS_ATTEMPTS = 50
_DRAFTS_FOCUS_RETRY_SECONDS = 0.02
_ATHENA_FOCUS_ORDER = (
    FocusSlot.ATHENA_SOURCE,
    FocusSlot.ATHENA_WORKGROUP,
    FocusSlot.ATHENA_WORKGROUP_MORE,
    FocusSlot.ATHENA_CATALOG,
    FocusSlot.ATHENA_CATALOG_MORE,
    FocusSlot.ATHENA_DATABASE,
    FocusSlot.ATHENA_DATABASE_MORE,
    FocusSlot.ATHENA_TABLE,
    FocusSlot.ATHENA_TABLE_MORE,
    FocusSlot.ATHENA_TABS,
    FocusSlot.ATHENA_PRIMARY,
    FocusSlot.ATHENA_SAVED_NAMED_MORE,
    FocusSlot.ATHENA_HISTORY_MORE,
    FocusSlot.ATHENA_SECONDARY,
    FocusSlot.ATHENA_CANCEL,
    FocusSlot.ATHENA_DRAFTS,
    FocusSlot.ATHENA_AUTHORING,
    FocusSlot.ATHENA_QUERY_OPTIONS,
    FocusSlot.ATHENA_EXPORT,
    FocusSlot.ATHENA_STATUS,
    FocusSlot.ATHENA_SAVED_PREPARED_MORE,
    FocusSlot.ATHENA_DETAIL,
    FocusSlot.ATHENA_SAVED_OPEN_EDITOR,
    FocusSlot.NAV_MENU,
)
_ContextControls = tuple[
    tuple[ContextPicker, ContextPicker, ContextPicker],
    tuple[AthenaLoadMoreButton, AthenaLoadMoreButton, AthenaLoadMoreButton],
]


class AthenaPage(DeferredWorkerMixin, Widget):
    DEFAULT_CSS: ClassVar[str] = """
    AthenaPage {
        height: 1fr;
        layout: vertical;
    }
    AthenaPage > #athena-context-row {
        width: 1fr;
        height: auto;
        min-height: 3;
        layout: horizontal;
        border: none;
    }
    AthenaPage #athena-source-header {
        width: 29;
        min-width: 29;
        height: auto;
        min-height: 3;
    }
    AthenaPage #athena-context-row > ContextPicker {
        width: 1fr;
        min-width: 16;
        height: auto;
        min-height: 3;
        border: solid $primary;
    }
    AthenaPage #athena-context-row > #athena-catalog {
        width: 1fr;
        min-width: 19;
    }
    AthenaPage #athena-context-row > #athena-database {
        min-width: 12;
    }
    AthenaPage #athena-context-row > AthenaLoadMoreButton {
        width: 3;
        min-width: 3;
    }
    AthenaPage > #athena-view-host,
    AthenaPage .athena-service-view {
        width: 1fr;
        height: 1fr;
    }
    AthenaPage > #athena-table-row {
        height: 3;
        width: 1fr;
    }
    AthenaPage #athena-table {
        width: 1fr;
        border: solid $primary;
    }
    AthenaPage #athena-more-tables {
        width: 3;
        min-width: 3;
    }
    AthenaPage.-narrow-context #athena-source-header {
        width: 20;
        min-width: 20;
    }
    AthenaPage.-narrow-context #athena-context-row > ContextPicker {
        width: 1fr;
        min-width: 0;
    }
    AthenaPage.-narrow-context #athena-context-row > #athena-catalog,
    AthenaPage.-narrow-context #athena-context-row > #athena-database {
        min-width: 0;
    }
    AthenaPage ResourceListPane,
    AthenaPage DetailRows {
        height: 1fr;
        border: solid transparent;
    }
    AthenaPage .glue-list-footer,
    AthenaPage .glue-detail-placeholder {
        height: 1;
    }
    AthenaPage .glue-detail-row {
        height: auto;
    }
    """

    def __init__(
        self,
        vm: AthenaPageVM,
        *,
        hub: MessageHub[Message],
        keymap: KeymapStore | None = None,
        source_candidates: tuple[ServiceSourceContext, ...] = (),
        focus_coordinator: FocusCoordinatorVM | None = None,
        id: str | None = None,
        classes: str | None = None,
    ) -> None:
        super().__init__(id=id, classes=classes)
        self._vm = vm
        self._hub = hub
        self._keymap = keymap or KeymapStore()
        self._source_candidates = source_candidates
        self._focus_coordinator = focus_coordinator
        self._syncing_context = False
        self._focus_subscriptions: list[DisposableBase] = []
        self._picker_open_intent = PickerOpenIntent()
        self._table_request_context: tuple[QueryContext, int] | None = None

    @property
    def vm(self) -> AthenaPageVM:
        return self._vm

    def refresh_from_vm(self) -> None:
        """Project the current page and query state into mounted controls."""
        self._refresh_page()

    def compose(self) -> ComposeResult:
        with Horizontal(id="athena-context-row"):
            yield ServiceSourceHeader(
                self._vm.source,
                candidates=self._source_candidates,
                open_intent=self._picker_open_intent,
                id="athena-source-header",
            )
            yield ContextPicker(
                "Workgroup",
                (),
                selected=None,
                open_intent=self._picker_open_intent,
                id="athena-workgroup",
            )
            yield AthenaLoadMoreButton(
                id="athena-more-workgroups",
                tooltip="Load more workgroups",
            )
            yield ContextPicker(
                "Catalog",
                (),
                selected=None,
                open_intent=self._picker_open_intent,
                id="athena-catalog",
            )
            yield AthenaLoadMoreButton(
                id="athena-more-catalogs",
                tooltip="Load more data catalogs",
            )
            yield ContextPicker(
                "Database",
                (),
                selected=None,
                open_intent=self._picker_open_intent,
                id="athena-database",
            )
            yield AthenaLoadMoreButton(
                id="athena-more-databases",
                tooltip="Load more databases",
            )
        with Horizontal(id="athena-table-row"):
            yield ContextPicker(
                "Table",
                (),
                selected=None,
                open_intent=self._picker_open_intent,
                id="athena-table",
            )
            yield AthenaLoadMoreButton(id="athena-more-tables", tooltip="Load more tables")
        yield ServiceTabStrip(
            tuple(
                (
                    view,
                    f"{keys[0] if keys else ''} {view}".strip(),
                )
                for view in _VIEW_ORDER
                for keys in (self._keymap.resolve(f"athena.{view}"),)
            ),
            active=self._vm.active_view,
            id="athena-view-tabs",
            tab_id_prefix="athena-tab",
        )
        with Container(id="athena-view-host"):
            views: tuple[tuple[AthenaView, Widget], ...] = (
                ("query", AthenaQueryView(self._vm, hub=self._hub, id="athena-query-view")),
                ("history", AthenaHistoryView(self._vm, id="athena-history-view")),
                ("results", AthenaResultsView(self._vm, id="athena-results-view")),
                (
                    "saved",
                    AthenaSavedView(self._vm, confirm=self._confirm_sql, id="athena-saved-view"),
                ),
            )
            for view, child in views:
                child.display = view == self._vm.active_view
                yield child

    def on_resize(self, event: events.Resize) -> None:
        self._sync_context_width(event.size.width)

    def watch_virtual_size(self) -> None:
        # Textual can send this page no Resize for a new size: a layout map rebuilt
        # between a resize and the next layout pass already holds the page at its new
        # size, so that pass finds nothing resized. The virtual size still changes, so
        # decide here as well, once the layout pass has finished (#812).
        self.call_later(self._sync_context_width_from_layout)

    def _sync_context_width_from_layout(self) -> None:
        width = self.size.width
        if width:
            self._sync_context_width(width)

    def _sync_context_width(self, width: int) -> None:
        # Preserve the roomy selector minima whenever they fit, including
        # the three-column pagination buttons only while they are displayed.
        buttons = self.query("#athena-context-row > AthenaLoadMoreButton")
        required = 29 + 16 + 19 + 12 + 3 * sum(button.display for button in buttons)
        self.set_class(width < required, "-narrow-context")

    def on_mount(self) -> None:
        # Bind to the page VM's own Observable, not to the shared hub.
        self._focus_subscriptions.append(
            self._vm.on_property_changed.subscribe(on_next=self._on_page_vm_changed)
        )
        for child_vm, sensitive_slots in (
            (
                self._vm.query,
                frozenset((FocusSlot.ATHENA_SECONDARY, FocusSlot.ATHENA_CANCEL)),
            ),
            (
                self._vm.history,
                frozenset((FocusSlot.ATHENA_HISTORY_MORE, FocusSlot.ATHENA_SECONDARY)),
            ),
            (self._vm.results, frozenset((FocusSlot.ATHENA_SECONDARY,))),
            (
                self._vm.saved,
                frozenset(
                    (
                        FocusSlot.ATHENA_SAVED_NAMED_MORE,
                        FocusSlot.ATHENA_SAVED_PREPARED_MORE,
                        FocusSlot.ATHENA_SAVED_OPEN_EDITOR,
                    )
                ),
            ),
        ):
            self._focus_subscriptions.append(
                child_vm.on_property_changed.subscribe(
                    on_next=partial(
                        self._on_focus_availability_changed,
                        sensitive_slots,
                    )
                )
            )
        if self._vm.drafts is not None:
            self._focus_subscriptions.append(
                self._vm.drafts.on_property_changed.subscribe(self._on_page_changed)
            )
        self._focus_subscriptions.append(
            self._vm.tables.on_property_changed.subscribe(self._on_page_changed)
        )
        self._focus_subscriptions.append(
            self._vm.query.on_property_changed.subscribe(self._on_query_availability_changed)
        )
        self.call_after_refresh(self._refresh_page)
        self.call_after_refresh(self._request_table_refresh)
        self.call_after_refresh(self._maybe_focus_active)

    def close_input_for_shutdown(self) -> None:
        """Stop editor input before the drafts flush.

        A ``TextArea.Changed`` message can still be queued when quit starts, and the
        flush would then save the text from before the last keystrokes. Carry the
        editor's current text into the view model first, then refuse later input.
        """
        editor = self.query_one("#athena-editor", TextArea)
        if editor.text != self._vm.query.sql:
            self._vm.query.set_sql(editor.text)
        editor.read_only = True
        self.disabled = True
        self._vm.close_input_admission()

    def on_unmount(self) -> None:
        self._picker_open_intent.cancel()
        for subscription in self._focus_subscriptions:
            subscription.dispose()
        self._focus_subscriptions.clear()

    def on_service_tab_strip_changed(self, event: ServiceTabStrip.Changed) -> None:
        self._run_lifecycle_worker(
            partial(self.action_select_view, event.value), group="service-view"
        )

    def on_descendant_focus(self, event: events.DescendantFocus) -> None:
        if event.widget is self.app.focused:
            self._sync_focused_widget(event.widget)

    def on_context_picker_changed(self, event: ContextPicker.Changed) -> None:
        if self._syncing_context:
            return
        value = event.value
        if event.control.id == "athena-table":
            # Choosing the table already selected is a no-op. Replacing it would clear an
            # opened file's path and text without the dirty-edit prompt.
            selected = self._vm.selected_table_ref
            if selected is None or value != selected.table_name:
                self._run_lifecycle_worker(
                    partial(self._select_table_from_picker, value),
                    group="athena-context",
                )
        elif event.control.id == "athena-workgroup" and value != self._vm.context.workgroup:
            self._run_lifecycle_worker(
                partial(self._select_context_from_picker, self._vm.select_workgroup, value),
                group="athena-context",
            )
        elif event.control.id == "athena-catalog" and value != self._vm.context.catalog:
            self._run_lifecycle_worker(
                partial(self._select_context_from_picker, self._vm.select_catalog, value),
                group="athena-context",
            )
        elif event.control.id == "athena-database" and value != self._vm.context.database:
            self._run_lifecycle_worker(
                partial(self._select_context_from_picker, self._vm.select_database, value),
                group="athena-context",
            )

    def on_context_picker_open_changed(self, event: ContextPicker.OpenChanged) -> None:
        event.stop()
        if not self._picker_coordination_available():
            return
        if event.picker.open_intent is None:
            self._picker_open_intent.observe(event.picker, event.is_open)

    def _picker_coordination_available(self) -> bool:
        return self.is_running and self.is_attached and self.display

    def on_athena_query_view_open_drafts(self, event: AthenaQueryView.OpenDrafts) -> None:
        event.stop()
        if self._vm.drafts is None or not self._vm.drafts.enabled:
            return
        modal = AthenaDraftsModal(
            self._vm,
            hub=self._hub,
            focus_coordinator=self._focus_coordinator,
        )

        self.app.push_screen(modal, self._restore_focus_after_drafts)

    def _restore_focus_after_drafts(self, result: DraftModalResult | None) -> None:
        """Return focus to the editor (restored) or the drafts control (closed).

        A single attempt parked focus on the drafts control whenever the target was not yet
        focusable or another screen was still settling, and nothing retried. The restore now
        retries on a short timer until the target is focusable, and falls back to the default
        slot only after the attempts run out (about one second).
        """
        if not self.is_mounted:
            return
        selector = "#athena-editor" if result == "restored" else "#athena-drafts"

        def apply_focus(remaining: int) -> None:
            if not self.is_mounted:
                return
            if self.screen is self.app.screen:
                try:
                    target = self.query_one(selector, Widget)
                except NoMatches:
                    target = None
                if target is not None and self._is_focus_target(target):
                    target.focus()
                    return
                if remaining == 0:
                    self.focus_default()
                    return
            elif remaining == 0:
                return
            self.set_timer(_DRAFTS_FOCUS_RETRY_SECONDS, partial(apply_focus, remaining - 1))

        # Only the editor can become focusable a moment later; the drafts control falls back at once.
        attempts = _DRAFTS_FOCUS_ATTEMPTS if selector == "#athena-editor" else 0
        self.call_after_refresh(apply_focus, attempts)

    async def _confirm_sql(self, message: str) -> bool:
        return await ask_sql_confirmation(
            self, hub=self._hub, dispatcher=self._vm.dispatcher, message=message
        )

    async def _select_context_from_picker(
        self, selector: Callable[..., Awaitable[None]], value: str
    ) -> None:
        try:
            await selector(value, confirm=self._confirm_sql)
        finally:
            if self.is_mounted and self.is_attached and self.is_running:
                self.call_after_refresh(self._refresh_page)

    async def _select_table_from_picker(self, value: str) -> None:
        try:
            await self._vm.select_table(value, confirm=self._confirm_sql)
        finally:
            # A picker commits visually before the async replacement decision.
            # Refusal/stale confirmation must project the actual committed VM
            # selection again, without selecting the refused table in the VM.
            if self.is_mounted and self.is_attached and self.is_running:
                self.call_after_refresh(self._refresh_page)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        loaders = {
            "athena-more-workgroups": self._vm.load_more_workgroups,
            "athena-more-catalogs": self._vm.load_more_catalogs,
            "athena-more-databases": self._vm.load_more_databases,
            "athena-more-tables": self._vm.tables.load_more,
        }
        loader = loaders.get(event.button.id or "")
        if loader is not None:
            self._run_lifecycle_worker(
                loader,
                group=f"{event.button.id}-load",
            )

    async def action_select_view(self, view: str) -> None:
        selected = cast(AthenaView, view)
        if selected not in _VIEW_ORDER:
            return
        await self._vm.select_view(selected)
        self._sync_view()
        self.call_after_refresh(self._maybe_focus_active)

    async def action_execute(self) -> None:
        # Dispatch rather than await: this runs inside the App's message
        # handler, so awaiting the AWS round trip here froze the whole UI.
        self.query_one(AthenaQueryView).dispatch_execute()

    async def action_cancel(self) -> None:
        self.query_one(AthenaQueryView).dispatch_cancel()

    async def insert_table_reference(self, identifier: str) -> bool:
        if not identifier:
            return False
        if self._vm.active_view != "query":
            await self.action_select_view("query")
        return self.query_one(AthenaQueryView).insert_table_reference(identifier)

    async def action_load_more(self) -> None:
        focused_ids = self._focused_ids()
        if focused_ids & {"athena-workgroup", "athena-more-workgroups"}:
            await self._vm.load_more_workgroups()
        elif focused_ids & {"athena-catalog", "athena-more-catalogs"}:
            await self._vm.load_more_catalogs()
        elif focused_ids & {"athena-database", "athena-more-databases"}:
            await self._vm.load_more_databases()
        elif focused_ids & {"athena-table", "athena-more-tables"}:
            await self._vm.tables.load_more()
        elif self._vm.active_view == "history":
            await self._vm.history.load_more()
        elif self._vm.active_view == "results":
            self.query_one(AthenaResultsView).dispatch_load_more()
        elif self._vm.active_view == "saved":
            if focused_ids & {
                "athena-prepared-pane-options",
                "athena-more-prepared",
            }:
                await self._vm.saved.load_more_prepared_statements()
            else:
                await self._vm.saved.load_more_named_queries()
        elif self._vm.active_view == "query":
            if self._vm.has_more_databases:
                await self._vm.load_more_databases()
            elif self._vm.has_more_catalogs:
                await self._vm.load_more_catalogs()
            elif self._vm.has_more_workgroups:
                await self._vm.load_more_workgroups()

    def can_load_more(self, *, focused_ids: frozenset[str] | None = None) -> bool:
        if focused_ids is None:
            focused_ids = frozenset(self._focused_ids())
        if focused_ids & {"athena-workgroup", "athena-more-workgroups"}:
            return self._vm.has_more_workgroups and not self._vm.is_loading_more_workgroups
        if focused_ids & {"athena-catalog", "athena-more-catalogs"}:
            return self._vm.has_more_catalogs and not self._vm.is_loading_more_catalogs
        if focused_ids & {"athena-database", "athena-more-databases"}:
            return self._vm.has_more_databases and not self._vm.is_loading_more_databases
        if focused_ids & {"athena-table", "athena-more-tables"}:
            return self._vm.tables.has_more and not self._vm.tables.is_loading_more
        if self._vm.active_view == "history":
            return self._vm.history.has_more and not self._vm.history.is_loading_more
        if self._vm.active_view == "results":
            return self._vm.results.has_more and not self._vm.results.is_loading_more
        if self._vm.active_view == "saved":
            if focused_ids & {
                "athena-prepared-pane-options",
                "athena-more-prepared",
            }:
                return (
                    self._vm.saved.has_more_prepared_statements
                    and not self._vm.saved.is_loading_more_prepared_statements
                )
            return (
                self._vm.saved.has_more_named_queries
                and not self._vm.saved.is_loading_more_named_queries
            )
        return any(
            (
                self._vm.has_more_databases and not self._vm.is_loading_more_databases,
                self._vm.has_more_catalogs and not self._vm.is_loading_more_catalogs,
                self._vm.has_more_workgroups and not self._vm.is_loading_more_workgroups,
            )
        )

    async def action_refresh_active(self) -> None:
        # Dispatch, matching `GluePage.action_refresh_active`. Every branch below
        # issues AWS calls, and this runs inside the App's message handler.
        self._run_lifecycle_worker(self._refresh_active, group="athena-refresh-active")

    async def _refresh_active(self) -> None:
        active = self._vm.active_view
        if active == "query":
            await self._vm.refresh_query_context()
        elif active == "history":
            await self._vm.history.refresh()
        elif active == "results":
            if self._vm.results.execution_id is not None:
                await self._vm.results.load(
                    self._vm.results.execution_id,
                    from_history=self._vm.results.from_history,
                )
        else:
            await self._vm.saved.setup()

    def action_choose_workgroup(self) -> None:
        self._focus_and_open_picker(
            FocusSlot.ATHENA_WORKGROUP,
            "#athena-workgroup",
        )

    def action_choose_catalog(self) -> None:
        self._focus_and_open_picker(
            FocusSlot.ATHENA_CATALOG,
            "#athena-catalog",
        )

    def action_choose_database(self) -> None:
        self._focus_and_open_picker(
            FocusSlot.ATHENA_DATABASE,
            "#athena-database",
        )

    def cycle_focus(self, *, reverse: bool) -> None:
        if self._focus_coordinator is None:
            return
        focused = self.app.focused
        if focused is not None:
            self._sync_focused_widget(focused)
        targets = self._focus_targets()
        slot = self._focus_coordinator.cycle_focus_ring(
            tuple(slot for slot, _widget in targets),
            reverse=reverse,
        )
        self._close_departed_picker(focused)
        self._project_focus_slot(slot, targets=targets)

    @staticmethod
    def _close_departed_picker(focused: Widget | None) -> None:
        if focused is None:
            return
        picker = next(
            (
                widget
                for widget in focused.ancestors_with_self
                if isinstance(widget, ContextPicker) and widget.is_open
            ),
            None,
        )
        if picker is not None:
            picker.close(refocus=False)

    def focus_default(self) -> None:
        """Focus the active view's primary operational target."""
        self._project_focus_slot(FocusSlot.ATHENA_PRIMARY)

    def project_focus_slot(self, slot: FocusSlot) -> None:
        """Project an app-coordinated focus slot onto this page.

        The app calls this from a deferred focus restore. Leaving the service removes
        this page's children one at a time, so a control can be gone while the page is
        still attached; then there is nothing to focus.
        """
        try:
            targets = self._focus_targets()
        except NoMatches:
            return
        self._project_focus_slot(slot, targets=targets)

    def _focus_targets(self) -> tuple[tuple[FocusSlot, Widget], ...]:
        targets: list[tuple[FocusSlot, Widget]] = [
            (FocusSlot.ATHENA_SOURCE, self.query_one("#athena-source-header", Widget)),
        ]
        for slot, selector, more_slot, more_selector in (
            (
                FocusSlot.ATHENA_WORKGROUP,
                "#athena-workgroup",
                FocusSlot.ATHENA_WORKGROUP_MORE,
                "#athena-more-workgroups",
            ),
            (
                FocusSlot.ATHENA_CATALOG,
                "#athena-catalog",
                FocusSlot.ATHENA_CATALOG_MORE,
                "#athena-more-catalogs",
            ),
            (
                FocusSlot.ATHENA_DATABASE,
                "#athena-database",
                FocusSlot.ATHENA_DATABASE_MORE,
                "#athena-more-databases",
            ),
        ):
            widget = self.query_one(selector, ContextPicker)
            if self._is_focus_target(widget):
                targets.append((slot, widget))
            load_more = self.query_one(more_selector, AthenaLoadMoreButton)
            if self._is_focus_target(load_more):
                targets.append((more_slot, load_more))
        for slot, selector in (
            (FocusSlot.ATHENA_TABLE, "#athena-table"),
            (FocusSlot.ATHENA_TABLE_MORE, "#athena-more-tables"),
        ):
            table_widget = self.query_one(selector, Widget)
            if self._vm.active_view == "query" and self._is_focus_target(table_widget):
                targets.append((slot, table_widget))
        targets.append(
            (
                FocusSlot.ATHENA_TABS,
                self.query_one("#athena-view-tabs", ServiceTabStrip),
            )
        )
        targets.extend(self._active_surface_focus_targets())
        try:
            nav = self.screen.query_one("#nav-menu", Widget)
        except NoMatches:
            pass
        else:
            targets.append((FocusSlot.NAV_MENU, nav))
        return tuple(targets)

    def _active_surface_focus_targets(self) -> tuple[tuple[FocusSlot, Widget], ...]:
        candidates: tuple[tuple[FocusSlot, Widget], ...]
        if self._vm.active_view == "query":
            candidates = (
                (FocusSlot.ATHENA_PRIMARY, self.query_one("#athena-editor", TextArea)),
                (FocusSlot.ATHENA_SECONDARY, self.query_one("#athena-execute", Button)),
                (FocusSlot.ATHENA_CANCEL, self.query_one("#athena-cancel", Button)),
                (FocusSlot.ATHENA_DRAFTS, self.query_one("#athena-drafts", Button)),
                (FocusSlot.ATHENA_AUTHORING, self.query_one("#athena-authoring", Button)),
                (FocusSlot.ATHENA_QUERY_OPTIONS, self.query_one("#athena-query-options", Button)),
                (FocusSlot.ATHENA_STATUS, self.query_one("#athena-query-status", Widget)),
                (
                    FocusSlot.ATHENA_DETAIL,
                    self.query_one("#athena-query-detail", VerticalScroll),
                ),
            )
        elif self._vm.active_view == "history":
            candidates = (
                (
                    FocusSlot.ATHENA_PRIMARY,
                    self.query_one("#athena-history-pane", ResourceListPane).option_list,
                ),
                (
                    FocusSlot.ATHENA_HISTORY_MORE,
                    self.query_one("#athena-more-history", AthenaLoadMoreButton),
                ),
                (
                    FocusSlot.ATHENA_SECONDARY,
                    self.query_one("#athena-history-results", Button),
                ),
                (
                    FocusSlot.ATHENA_DETAIL,
                    self.query_one("#athena-history-detail", DetailRows).query_one(VerticalScroll),
                ),
            )
        elif self._vm.active_view == "results":
            candidates = (
                (
                    FocusSlot.ATHENA_PRIMARY,
                    self.query_one("#athena-results-table", DataTable),
                ),
                (
                    FocusSlot.ATHENA_SECONDARY,
                    self.query_one("#athena-more-results", Button),
                ),
                (FocusSlot.ATHENA_EXPORT, self.query_one("#athena-export-results", Button)),
            )
        else:
            candidates = (
                (
                    FocusSlot.ATHENA_PRIMARY,
                    self.query_one("#athena-named-pane", ResourceListPane).option_list,
                ),
                (
                    FocusSlot.ATHENA_SAVED_NAMED_MORE,
                    self.query_one("#athena-more-named", AthenaLoadMoreButton),
                ),
                (
                    FocusSlot.ATHENA_SECONDARY,
                    self.query_one("#athena-prepared-pane", ResourceListPane).option_list,
                ),
                (
                    FocusSlot.ATHENA_SAVED_PREPARED_MORE,
                    self.query_one("#athena-more-prepared", AthenaLoadMoreButton),
                ),
                (
                    FocusSlot.ATHENA_DETAIL,
                    self.query_one("#athena-saved-detail", DetailRows).query_one(VerticalScroll),
                ),
                (
                    FocusSlot.ATHENA_SAVED_OPEN_EDITOR,
                    self.query_one("#athena-open-editor", Button),
                ),
            )
        return tuple((slot, widget) for slot, widget in candidates if self._is_focus_target(widget))

    @staticmethod
    def _is_focus_target(widget: Widget) -> bool:
        return widget.display and not widget.disabled and widget.can_focus

    def _project_focus_slot(
        self,
        slot: FocusSlot,
        *,
        targets: tuple[tuple[FocusSlot, Widget], ...] | None = None,
    ) -> None:
        target = dict(targets or self._focus_targets()).get(slot)
        if target is None:
            return
        # ``App.set_focus`` writes into ``App.screen`` — the TOP screen —
        # without checking that ``target`` belongs to it. A deferred
        # projection that lands after a modal push would therefore park a
        # base-screen widget in the modal's ``focused`` and the modal could
        # never be escaped. See ``ui/widgets/_focus_guard``.
        if not is_on_active_screen(self):
            return
        if self._focus_coordinator is not None:
            self._focus_coordinator.project_focused_slot(slot)
        # A slot whose target already contains the focus is satisfied. Focusing
        # the target anyway would blur an open descendant -- and a picker's
        # overlay reads its own blur as a dismissal, so the projection would
        # close the picker. See ``ui/widgets/_focus_guard`` and #235.
        #
        # ``self.screen.focused``, NOT ``self.app.focused``: the latter returns
        # None when the focused widget is ``loading``
        # (textual/app.py:1299-1302), and a None here opens the guard and fires
        # the very ``set_focus`` this branch exists to suppress.
        # ``is_on_active_screen`` above has already established that this page's
        # screen is the active one, so the two agree except for that
        # short-circuit.
        if focus_rests_within(target, self.screen.focused):
            return
        self.app.set_focus(target)

    def _sync_focused_widget(self, focused: Widget) -> None:
        if self._focus_coordinator is None:
            return
        for slot, target in self._focus_targets():
            if focus_rests_within(target, focused):
                self._focus_coordinator.project_focused_slot(slot)
                return

    def _focus_and_open_picker(self, slot: FocusSlot, selector: str) -> None:
        if not self._picker_coordination_available():
            return
        picker = self.query_one(selector, ContextPicker)
        self._project_focus_slot(slot)
        picker.open()

    def move_focused(self, delta: int) -> None:
        focused = self.app.focused
        if not self._contains_focus(focused):
            return
        if isinstance(focused, TextArea | DataTable | OptionList):
            if delta < 0:
                focused.action_cursor_up()
            else:
                focused.action_cursor_down()
        elif isinstance(focused, ContextPicker):
            focused.open()
        elif isinstance(focused, VerticalScroll):
            if delta < 0:
                focused.action_scroll_up()
            else:
                focused.action_scroll_down()

    def can_activate_focused(self, focused: Widget | None) -> bool:
        """Check Enter readiness without treating editor or inert detail as actions."""
        if focused is None or focused.disabled or not self._contains_focus(focused):
            return False
        if isinstance(focused, OptionList):
            return (
                focused.highlighted is not None
                and not focused.get_option_at_index(focused.highlighted).disabled
            )
        if isinstance(focused, DataTable):
            return focused.row_count > 0
        return isinstance(focused, (ServiceTabStrip, ServiceSourceHeader, ContextPicker, Button))

    def activate_focused(self) -> bool:
        focused = self.app.focused
        if not self._contains_focus(focused):
            return False
        if isinstance(focused, TextArea):
            # Replace the selection, as Enter does in any editor and in dialogs
            # (``AwsTuiApp`` Enter routing); a read-only editor stays unchanged.
            if not focused.read_only:
                focused.replace("\n", *focused.selection, maintain_selection_offset=False)
        elif isinstance(focused, ServiceTabStrip):
            focused.action_select()
        elif isinstance(focused, ServiceSourceHeader | ContextPicker):
            focused.open()
        elif isinstance(focused, OptionList):
            focused.action_select()
        elif isinstance(focused, DataTable):
            focused.action_select_cursor()
        elif isinstance(focused, Button):
            focused.press()
        return True

    def delete_focused(self) -> bool:
        focused = self.app.focused
        if not self._contains_focus(focused):
            return False
        if isinstance(focused, TextArea):
            focused.action_delete_left()
            return True
        return False

    def _contains_focus(self, focused: Widget | None) -> bool:
        return focus_rests_within(self, focused)

    def _focused_ids(self) -> set[str]:
        focused = self.app.focused
        if focused is None:
            return set()
        return {widget.id for widget in focused.ancestors_with_self if widget.id}

    def _on_page_changed(self, _property_name: str) -> None:
        self.call_after_refresh(self._refresh_page)

    def _on_page_vm_changed(self, property_name: str) -> None:
        if property_name in _PAGE_PROPERTIES:
            self._on_page_changed(property_name)

    def _on_query_availability_changed(self, property_name: str) -> None:
        if property_name in {"context", "is_executing", "is_submitting", "is_context_resolving"}:
            self._on_page_changed(property_name)

    def _request_table_refresh(self) -> None:
        if (
            not self._picker_coordination_available()
            or self._vm.active_view != "query"
            or self._vm.query.is_context_resolving
            or self._vm.context_tables_managed
        ):
            return
        context = self._vm.context
        request = (context, self._vm.tables.context_revision)
        if not all(context.cache_key) or request == self._table_request_context:
            return
        self._table_request_context = request
        self._run_lifecycle_worker(self._refresh_tables_for_view, group="athena-tables")

    async def _refresh_tables_for_view(self) -> None:
        # A queued startup request may run after an explicit parent choice has
        # taken ownership of the listing. Recheck when the worker actually runs.
        if not self._vm.context_tables_managed:
            await self._vm.tables.refresh()

    def _on_focus_availability_changed(
        self,
        sensitive_slots: frozenset[FocusSlot],
        _property_name: str,
    ) -> None:
        if (
            self._focus_coordinator is None
            or self._focus_coordinator.focused_slot not in sensitive_slots
        ):
            return
        reference = self._focus_coordinator.focused_slot
        self.call_after_refresh(partial(self._maybe_focus_active, reference))

    def _refresh_page(self) -> None:
        if not self.is_running or not self.is_attached or not self.display:
            return
        reference = (
            self._focus_coordinator.focused_slot if self._focus_coordinator is not None else None
        )
        context_controls = self._context_controls()
        view_controls = self._view_controls()
        if context_controls is None or view_controls is None:
            return
        self._sync_context(context_controls)
        self._sync_tables()
        self._sync_view(view_controls)
        # Context metadata must not overwrite editor changes still queued by Textual.
        cast(AthenaQueryView, view_controls[0][0]).refresh_metadata_from_vm()
        self._request_table_refresh()
        focus_targets = dict(self._focus_targets())
        if reference is not None and reference not in focus_targets:
            self.call_after_refresh(partial(self._maybe_focus_active, reference))

    def _sync_tables(self) -> None:
        row = self.query_one("#athena-table-row", Widget)
        row.display = self._vm.active_view == "query"
        tables = self._vm.tables
        picker = self.query_one("#athena-table", ContextPicker)
        ref = self._vm.selected_table_ref
        selected = (
            ref.table_name
            if ref is not None
            and (ref.connection_name, ref.region, ref.catalog_name, ref.database_name)
            == (
                self._vm.context.connection_name,
                self._vm.context.region,
                self._vm.context.catalog,
                self._vm.context.database,
            )
            else None
        )
        options = tuple(
            ContextOption(item.ref.table_name, item.ref.table_name) for item in tables.items
        )
        if selected is not None and not any(option.value == selected for option in options):
            options = (ContextOption(selected, selected), *options)
        picker.set_options(options, selected=selected)
        picker.set_state(
            loading=tables.state is PaneState.LOADING,
            disabled=(
                tables.state is not PaneState.IDLE
                or not tables.items
                or self._vm.query.is_executing
                or self._vm.query.is_submitting
                or self._vm.query.is_context_resolving
            ),
            warning=tables.state is PaneState.FORBIDDEN,
            error=tables.state is PaneState.ERROR,
            tooltip=tables.error_text,
        )
        self.query_one("#athena-more-tables", AthenaLoadMoreButton).sync(
            has_more=tables.has_more,
            busy=tables.is_loading_more,
            state=tables.state,
            error_text=tables.error_text,
            limit_reached=tables.limit_reached,
        )

    def _context_controls(self) -> _ContextControls | None:
        if not self.is_mounted:
            return None
        try:
            controls = (
                (
                    self.query_one("#athena-workgroup", ContextPicker),
                    self.query_one("#athena-catalog", ContextPicker),
                    self.query_one("#athena-database", ContextPicker),
                ),
                (
                    self.query_one("#athena-more-workgroups", AthenaLoadMoreButton),
                    self.query_one("#athena-more-catalogs", AthenaLoadMoreButton),
                    self.query_one("#athena-more-databases", AthenaLoadMoreButton),
                ),
            )
        except NoMatches:
            return None
        if not all(control.is_mounted for group in controls for control in group):
            return None
        return controls

    def _sync_context(
        self,
        controls: _ContextControls | None = None,
    ) -> None:
        controls = controls or self._context_controls()
        if controls is None:
            return
        selects, load_more = controls
        workgroup, catalog, database = selects
        self._syncing_context = True
        try:
            self._sync_picker(
                workgroup,
                tuple(row.name for row in self._vm.workgroups),
                self._vm.context.workgroup,
                self._vm.workgroups_state,
                self._vm.workgroups_error_text,
            )
            self._sync_picker(
                catalog,
                tuple(row.name for row in self._vm.catalogs),
                self._vm.context.catalog,
                self._vm.catalogs_state,
                self._vm.catalogs_error_text,
            )
            self._sync_picker(
                database,
                tuple(row.ref.database_name for row in self._vm.databases),
                self._vm.context.database,
                self._vm.databases_state,
                self._vm.databases_error_text,
            )
            self._sync_context_load_more(load_more)
            self._sync_context_width(self.size.width)
        finally:
            self._syncing_context = False

    def _sync_context_load_more(
        self,
        buttons: tuple[AthenaLoadMoreButton, ...],
    ) -> None:
        for button, (has_more, busy, state, error_text, limit_reached) in zip(
            buttons,
            (
                (
                    self._vm.has_more_workgroups,
                    self._vm.is_loading_more_workgroups,
                    self._vm.workgroups_state,
                    self._vm.workgroups_error_text,
                    self._vm.workgroup_limit_reached,
                ),
                (
                    self._vm.has_more_catalogs,
                    self._vm.is_loading_more_catalogs,
                    self._vm.catalogs_state,
                    self._vm.catalogs_error_text,
                    self._vm.catalog_limit_reached,
                ),
                (
                    self._vm.has_more_databases,
                    self._vm.is_loading_more_databases,
                    self._vm.databases_state,
                    self._vm.databases_error_text,
                    self._vm.database_limit_reached,
                ),
            ),
            strict=True,
        ):
            button.sync(
                has_more=has_more,
                busy=busy,
                state=state,
                error_text=error_text,
                limit_reached=limit_reached,
            )

    def _view_controls(self) -> tuple[tuple[Widget, ...], ServiceTabStrip] | None:
        if not self.is_mounted:
            return None
        try:
            controls = (
                tuple(self.query_one(f"#athena-{view}-view", Widget) for view in _VIEW_ORDER),
                self.query_one("#athena-view-tabs", ServiceTabStrip),
            )
        except NoMatches:
            return None
        if not all(control.is_mounted for control in (*controls[0], controls[1])):
            return None
        return controls

    def _sync_view(
        self,
        controls: tuple[tuple[Widget, ...], ServiceTabStrip] | None = None,
    ) -> None:
        controls = controls or self._view_controls()
        if controls is None:
            return
        active = self._vm.active_view
        views, tabs = controls
        for view, child in zip(_VIEW_ORDER, views, strict=True):
            child.display = view == active
        tabs.set_active(active)

    def _sync_picker(
        self,
        picker: ContextPicker,
        values: tuple[str, ...],
        selected: str,
        state: PaneState,
        error_text: str | None,
    ) -> None:
        picker.set_options(
            tuple(ContextOption(value, value) for value in values),
            selected=selected,
        )
        picker.set_state(
            loading=state is PaneState.LOADING,
            disabled=state is not PaneState.IDLE or not values,
            warning=state is PaneState.FORBIDDEN,
            error=state is PaneState.ERROR,
            tooltip=error_text,
        )

    def _maybe_focus_active(self, reference: FocusSlot | None = None) -> None:
        if not is_on_active_screen(self):
            return
        focused = self.screen.focused
        if (
            self._focus_coordinator is not None
            and focused is not None
            and not self.has_focus_within
            and self._focus_coordinator.focused_slot is FocusSlot.NAV_MENU
        ):
            return
        if focused is not None and not self.has_focus_within:
            return
        try:
            targets = self._focus_targets()
        except NoMatches:
            return
        # Mount reconciliation may run before DescendantFocus updates the
        # coordinator. Keep a valid live focus target (including its overlay
        # or a loading widget) instead of projecting the stale VM-owned slot.
        # Explicit references and standalone pages without a coordinator keep
        # their existing fallback/default focus behavior.
        if reference is None and self._focus_coordinator is not None:
            for slot, target in targets:
                if focus_rests_within(target, focused):
                    self._focus_coordinator.project_focused_slot(slot)
                    return
        current_slot = (
            reference or self._focus_coordinator.focused_slot
            if self._focus_coordinator is not None
            else FocusSlot.ATHENA_PRIMARY
        )
        if current_slot is FocusSlot.ATHENA_SAVED_OPEN_EDITOR and self._vm.active_view == "query":
            # Open in editor leaves Saved for the editor it filled. The nearest
            # slot in the page order is the navigation rail.
            current_slot = FocusSlot.ATHENA_PRIMARY
        if current_slot not in dict(targets):
            if self._focus_coordinator is None:
                current_slot = FocusSlot.ATHENA_PRIMARY
            else:
                current_slot = self._focus_coordinator.select_nearest_focus_slot(
                    tuple(slot for slot, _widget in targets),
                    order=_ATHENA_FOCUS_ORDER,
                    reference=current_slot,
                )
        self._project_focus_slot(current_slot, targets=targets)


__all__ = ["AthenaPage"]
