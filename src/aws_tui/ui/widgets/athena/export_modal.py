"""Reviewed local result exports; this dialog never initiates SQL."""

from __future__ import annotations

from contextlib import suppress
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar, cast

from reactivex.abc import DisposableBase
from textual.app import ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.css.query import NoMatches
from textual.dom import DOMNode
from textual.events import Click
from textual.widgets import Input, OptionList, Select, Static, Switch

from aws_tui.ui import notifications
from aws_tui.ui.control_chars import escape_controls
from aws_tui.ui.widgets._worker import DeferredWorkerMixin
from aws_tui.ui.widgets.athena.authoring_dialogs import _PrivateSqlInput, _SqlPrompt
from aws_tui.ui.widgets.modal_button import ModalButton
from aws_tui.vm.athena.export_vm import ExportFormat, ExportReview, ExportScope

if TYPE_CHECKING:
    from aws_tui.vm.athena.page_vm import AthenaPageVM


class AthenaExportModal(DeferredWorkerMixin, _SqlPrompt):
    BINDINGS: ClassVar[list[BindingType]] = [Binding("escape", "cancel", "Cancel / close")]
    DEFAULT_CSS: ClassVar[str] = """
    AthenaExportModal { align: center middle; }
    AthenaExportModal > Vertical { width: 76; max-width: 96%; height: 90%; max-height: 34; padding: 1 2; }
    AthenaExportModal VerticalScroll { height: 1fr; min-height: 0; }
    AthenaExportModal Static { height: auto; }
    AthenaExportModal #athena-export-form { height: auto; }
    AthenaExportModal Select, AthenaExportModal Input { height: 3; }
    AthenaExportModal Horizontal { height: 3; align-horizontal: right; }
    AthenaExportModal ModalButton { height: 3; min-width: 10; margin: 0 0 0 1; }
    AthenaExportModal #athena-export-status { color: $text-muted; }
    """

    def __init__(self, page: AthenaPageVM) -> None:
        super().__init__()
        self._page = page
        self._vm = page.exports
        self._review: ExportReview | None = None
        self._working = False
        self._sub: DisposableBase | None = None
        self._export_sub: DisposableBase | None = None

    def compose(self) -> ComposeResult:
        with Vertical(classes="modal-frame"):
            yield Static("Export Athena results", classes="modal-title")
            with VerticalScroll():
                with Vertical(id="athena-export-form"):
                    yield Static("Scope", markup=False)
                    yield Select(
                        [
                            ("Loaded view (filtered and sorted)", "loaded"),
                            ("Complete execution", "complete"),
                        ],
                        value="loaded",
                        allow_blank=False,
                        id="athena-export-scope",
                    )
                    yield Static("Format", markup=False)
                    yield Select(
                        [
                            ("CSV (normalized)", "csv"),
                            ("JSON (positional)", "json"),
                            ("Original AWS CSV (complete only)", "original"),
                        ],
                        value="csv",
                        allow_blank=False,
                        id="athena-export-format",
                    )
                    yield Static("Local destination (parent directory must exist)", markup=False)
                    yield _PrivateSqlInput(id="athena-export-path", max_length=4096)
                yield Static(
                    "Review the scope and destination before writing.",
                    id="athena-export-summary",
                    markup=False,
                )
                yield Static(
                    "Replace the exact existing file shown in the review",
                    id="athena-export-replace-label",
                    markup=False,
                )
                yield Switch(False, id="athena-export-replace")
                yield Static("", id="athena-export-status", markup=False)
            with Horizontal(classes="modal-footer"):
                for label, key in (("Close", "cancel"), ("Review", "review"), ("Export", "write")):
                    button = ModalButton(
                        label, button_id=key, classes="-primary" if key == "write" else ""
                    )
                    button.id = f"athena-export-{key}"
                    yield button

    def on_mount(self) -> None:
        # The export VM outlives this dialog; its last status is about an earlier one.
        self._vm.clear_status()
        self._sub = self._page.on_property_changed.subscribe(self._on_page_changed)
        self._export_sub = self._vm.on_property_changed.subscribe(self._on_page_changed)
        # Not _refresh: Textual reports the dialog as mounted only after on_mount
        # returns, so _refresh would skip the initial state. The children exist here.
        self._refresh_controls()
        self.query_one("#athena-export-path", Input).focus()

    def _on_page_changed(self, _name: str) -> None:
        self.call_after_refresh(self._refresh)

    def on_unmount(self) -> None:
        self._vm.cancel()
        if self._export_sub is not None:
            self._export_sub.dispose()
            self._export_sub = None
        if self._sub is not None:
            self._sub.dispose()
            self._sub = None

    def _refresh(self) -> None:
        if not self.is_mounted:
            return
        try:
            self._refresh_controls()
        except NoMatches:
            # Leaving the page removes this dialog's children one at a time, so a
            # refresh queued before can find the dialog mounted with a control gone.
            return

    def _refresh_controls(self) -> None:
        busy = self._working or self._vm.busy
        reviewed = self._review is not None
        self.query_one("#athena-export-form").display = not reviewed
        for key in ("scope", "format", "path"):
            self.query_one(f"#athena-export-{key}").disabled = busy or reviewed
        existing = self._review is not None and self._review.destination.version is not None
        self.query_one("#athena-export-replace-label").display = existing
        replacement = self.query_one("#athena-export-replace", Switch)
        replacement.display = existing
        replacement.disabled = busy
        review_button = self.query_one("#athena-export-review", ModalButton)
        review_button.disabled = busy
        review_button.update("Edit" if reviewed else "Review")
        write = self.query_one("#athena-export-write", ModalButton)
        write.disabled = busy or not reviewed or (existing and not replacement.value)
        self.query_one("#athena-export-status", Static).update(self._vm.status_message)

    def on_switch_changed(self, event: Switch.Changed) -> None:
        if event.switch.id == "athena-export-replace":
            self._refresh()

    def on_click(self, event: Click) -> None:
        node: DOMNode | None = event.widget
        while node is not None:
            if isinstance(node, ModalButton):
                event.stop()
                if node.disabled:
                    return
                if node.button_id == "cancel":
                    self.action_cancel()
                elif not self._working and not self._invalidated:
                    if node.button_id == "review" and self._review is not None:
                        self._review = None
                        self.query_one("#athena-export-replace", Switch).value = False
                        self.query_one("#athena-export-summary", Static).update(
                            "Review the scope and destination before writing."
                        )
                        self._refresh()
                    elif node.button_id in {"review", "write"}:
                        self._working = True
                        self._refresh()
                        self._run_lifecycle_worker(
                            partial(self._perform, node.button_id),
                            group="athena-export",
                            exclusive=False,
                        )
                return
            node = node.parent

    async def _perform(self, action: str) -> None:
        try:
            if action == "review":
                self.query_one("#athena-export-replace", Switch).value = False
                scope = self.query_one("#athena-export-scope", Select).value
                format = self.query_one("#athena-export-format", Select).value
                path = self.query_one("#athena-export-path", Input).value
                if not path:
                    self.query_one("#athena-export-summary", Static).update(
                        "Enter a local destination path."
                    )
                    return
                self._review = await self._vm.prepare(
                    scope=cast(ExportScope, scope),
                    format=cast(ExportFormat, format),
                    path=Path(path),
                )
                self.query_one("#athena-export-replace", Switch).value = False
                if self._review is not None and not self._invalidated:
                    review = self._review
                    # A provider name or a local name can hold ESC, a C1 control or a
                    # line feed.
                    connection, region, workgroup, execution, catalog, database, destination = (
                        escape_controls(part)
                        for part in (
                            review.context.connection_name,
                            review.context.region,
                            review.context.workgroup,
                            review.execution_id,
                            review.context.catalog,
                            review.context.database,
                            str(review.destination.path),
                        )
                    )
                    count = (
                        str(review.row_count)
                        if review.row_count is not None
                        else "Unknown (complete execution)"
                    )
                    self.query_one("#athena-export-summary", Static).update(
                        f"{'Loaded view (filtered/sorted)' if review.scope == 'loaded' else 'Complete execution (ignores filters)'}\n"
                        f"Source: {connection} / {region}\n"
                        f"Workgroup: {workgroup} · Execution: {execution}\n"
                        f"Catalog / database: {catalog} / {database}\n"
                        f"Rows: {count} · Format: {review.format}\n"
                        f"Destination: {destination}\n"
                        f"{'Existing file: explicit replacement required' if review.destination.version is not None else 'New file: competing files will not be replaced'}"
                    )
            elif self._review is not None:
                replacement = self.query_one("#athena-export-replace", Switch)
                overwrite = replacement.value
                replacement.value = False
                receipt = await self._vm.run(self._review, overwrite=overwrite)
                self._review = None
                self.query_one("#athena-export-summary", Static).update(
                    "Review a new export before writing again."
                )
                # Toasts use the shared helpers; a host without an app context has no stack.
                if receipt is not None and hasattr(self.app, "app_ctx"):
                    notifications.success(
                        self.app.app_ctx.root_vm.chrome.toast_stack,
                        subject="Transfer",
                        message=f"Athena export completed ({receipt.bytes_written} bytes)",
                    )
        finally:
            self._working = False
            if self.is_mounted:
                if self._invalidated:
                    self.dismiss(None)
                else:
                    self._refresh()
                    if action == "review" and self._review is None:
                        # The check disabled the form, which took the focus away.
                        # A refused review keeps the form open: focus the path again.
                        with suppress(NoMatches):
                            self.query_one("#athena-export-path", Input).focus()
                    elif action == "review":
                        # A ready review hides the form: focus the next step,
                        # Replace for an existing file and Edit otherwise. Never
                        # Export, so that Enter twice cannot write an unread review.
                        existing = self._review is not None and (
                            self._review.destination.version is not None
                        )
                        with suppress(NoMatches):
                            self.query_one(
                                "#athena-export-replace" if existing else "#athena-export-review"
                            ).focus()

    def invalidate(self) -> None:
        self._invalidated = True
        self._vm.cancel()
        if not self._working:
            super().invalidate()

    def _expanded_select(self) -> Select[str] | None:
        return next((select for select in self.query(Select) if select.expanded), None)

    # The app's priority Up, Down and Enter bindings reach a modal only through
    # these hooks, so without them the Scope and Format lists cannot be used
    # from the keyboard.
    def action_move_up(self) -> None:
        expanded = self._expanded_select()
        if expanded is not None:
            expanded.query_one(OptionList).action_cursor_up()

    def action_move_down(self) -> None:
        expanded = self._expanded_select()
        if expanded is not None:
            expanded.query_one(OptionList).action_cursor_down()

    def action_commit_focused(self) -> None:
        expanded = self._expanded_select()
        focused = self.focused
        if expanded is not None:
            expanded.query_one(OptionList).action_select()
        elif isinstance(focused, Select):
            focused.action_show_overlay()
        elif isinstance(focused, Switch):
            focused.toggle()
        elif isinstance(focused, Input):
            # Enter in the path field does what a click on Review does.
            self.query_one("#athena-export-review", ModalButton).press()

    def action_cancel(self) -> None:
        self._vm.cancel()
        if not self._working:
            self.dismiss(None)
