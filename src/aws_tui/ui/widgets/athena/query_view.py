from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import ClassVar

from reactivex.abc import DisposableBase
from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Horizontal, VerticalScroll
from textual.css.query import NoMatches
from textual.message import Message
from textual.screen import Screen
from textual.widget import Widget
from textual.widgets import Button, Static, TextArea
from textual.widgets.text_area import Document, Edit, EditResult, Selection
from vmx import Message as HubMessage
from vmx import MessageHub

from aws_tui.domain.query import QueryContext, QueryState
from aws_tui.ui.control_chars import escape_controls
from aws_tui.ui.formatters import humanize_bytes
from aws_tui.ui.widgets._worker import DeferredWorkerMixin
from aws_tui.ui.widgets.athena.authoring_dialogs import (
    SqlChoiceModal,
    SqlValueModal,
    ask_sql_confirmation,
)
from aws_tui.ui.widgets.athena.query_options_modal import QueryOptionsModal
from aws_tui.ui.widgets.glue.detail_rows import display_value
from aws_tui.vm.athena.page_vm import AthenaPageVM

DRAFT_LABELS = {
    "pending": "Draft pending",
    "saved": "Draft saved",
    "error": "Draft not saved",
    "context_required": "Draft pending",
    "empty": "No saved draft",
}

SQL_COMMANDS = (
    ("complete", "Complete at cursor"),
    ("format", "Format SQL layout"),
    ("open", "Open local .sql file"),
    ("save", "Save SQL file"),
    ("save_as", "Save SQL file as…"),
    ("insert_snippet", "Insert local snippet…"),
    ("save_snippet", "Save local snippet…"),
)


@dataclass(frozen=True, slots=True)
class _EditorCapture:
    text: str = field(repr=False)
    selection: Selection
    editor_revision: int
    document_revision: int
    context: QueryContext = field(repr=False)
    context_revision: int


class _SqlEditor(TextArea):
    # Native edits can return to the same text before Changed messages drain.
    # Keep an input epoch independent of the VM's asynchronously synced SQL.
    _input_revision = 0

    @property
    def input_revision(self) -> int:
        return self._input_revision

    def edit(self, edit: Edit) -> EditResult:
        self._input_revision += 1
        return super().edit(edit)

    def load_text(self, text: str) -> None:
        self._input_revision += 1
        super().load_text(text)

    def undo(self) -> None:
        # Textual8.2.8 refreshes scrollbars before restoring the edit's old
        # selection. A multiline-to-single-line undo otherwise uses a now
        # out-of-range cursor during that refresh. Native history still owns
        # the edit and restores its exact original selection afterward.
        if self.history.undo_stack:
            self._input_revision += 1
            self.move_cursor((0, 0))
        super().undo()

    def redo(self) -> None:
        if self.history.redo_stack:
            self._input_revision += 1
        super().redo()


class AthenaQueryView(DeferredWorkerMixin, Widget):
    class OpenDrafts(Message):
        """Request the metadata-only local draft manager."""

    @property
    def native_input_revision(self) -> int:
        return self.query_one("#athena-editor", _SqlEditor).input_revision

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("tab", "focus_next", show=False),
        Binding("shift+tab", "focus_previous", show=False),
    ]

    DEFAULT_CSS: ClassVar[str] = """
    AthenaQueryView {
        height: 1fr;
        layout: grid;
        grid-size: 1 3;
        grid-rows: 5 1fr 7;
        grid-columns: 1fr;
    }
    AthenaQueryView > TextArea {
        width: 1fr;
        height: 1fr;
        scrollbar-size: 1 1;
    }
    AthenaQueryView > #athena-query-controls {
        width: 1fr;
        height: 5;
        layout: horizontal;
        padding: 0 1;
        border-title-align: left;
    }
    AthenaQueryView #athena-execute,
    AthenaQueryView #athena-cancel {
        width: 5;
        min-width: 5;
        max-width: 5;
        height: 3;
        min-height: 3;
        max-height: 3;
        margin: 0 1 0 0;
    }
    AthenaQueryView #athena-drafts { width: 8; min-width: 8; height: 3; padding: 0; margin: 0 1 0 0; }
    AthenaQueryView #athena-authoring { width: 7; min-width: 7; height: 3; padding: 0; margin: 0 1 0 0; }
    AthenaQueryView #athena-query-options { width: 7; min-width: 7; height: 3; padding: 0; margin: 0 1 0 0; }
    AthenaQueryView #athena-query-status {
        width: 1fr;
        height: 3;
        content-align: left middle;
        text-overflow: ellipsis;
    }
    AthenaQueryView > #athena-query-detail {
        width: 1fr;
        height: 7;
        padding: 0 1;
        scrollbar-size: 1 1;
        border-title-align: left;
    }
    AthenaQueryView #athena-query-detail-text {
        width: 1fr;
        height: auto;
    }
    AthenaQueryView.-compact {
        grid-rows: 3 1fr 3;
    }
    AthenaQueryView.-compact > #athena-query-controls,
    AthenaQueryView.-compact > #athena-query-detail {
        height: 3;
    }
    """

    def __init__(
        self, vm: AthenaPageVM, *, hub: MessageHub[HubMessage], id: str | None = None
    ) -> None:
        super().__init__(id=id, classes="athena-service-view")
        self._page_vm = vm
        self._hub = hub
        self._vm = vm.query
        self._sub: DisposableBase | None = None
        self._drafts_sub: DisposableBase | None = None
        self._page_sub: DisposableBase | None = None
        self._collaborator_subs: list[DisposableBase] = []
        self._replacement_revision = -1
        self._editor_vm_revision = -1
        self._authoring_pending = False
        self._options_pending = False
        self._syncing_editor = False
        self._layout_screen: Screen[object] | None = None

    def compose(self) -> ComposeResult:
        with Horizontal(id="athena-query-controls"):
            yield Button(
                "▶",
                id="athena-execute",
                classes="-primary",
                compact=True,
                flat=True,
                tooltip="Run the valid read-only query",
            )
            yield Button(
                "■",
                id="athena-cancel",
                classes="-danger",
                compact=True,
                flat=True,
                tooltip="Stop query submission or the active query",
            )
            button = Button("Drafts", id="athena-drafts", compact=True, flat=True)
            # Textual 8.2.8 rejects CSS line-pad: 0; the public style property accepts it.
            button.styles.line_pad = 0
            button.display = self._page_vm.drafts is not None and self._page_vm.drafts.enabled
            yield button
            yield Button(
                "SQL",
                id="athena-authoring",
                compact=True,
                flat=True,
                tooltip="SQL completion, formatting, files and local snippets",
            )
            button = Button(
                "Reuse",
                id="athena-query-options",
                compact=True,
                flat=True,
                tooltip="Configure per-query result reuse",
            )
            # Textual 8.2.8 rejects CSS line-pad: 0; the public style property accepts it.
            button.styles.line_pad = 0
            yield button
            status = Static("", id="athena-query-status", markup=False)
            status.can_focus = True
            yield status
        yield _SqlEditor(
            self._vm.sql,
            language="sql",
            soft_wrap=True,
            tab_behavior="focus",
            show_line_numbers=True,
            placeholder="Enter a read-only query",
            id="athena-editor",
        )
        with VerticalScroll(id="athena-query-detail"):
            yield Static("", id="athena-query-detail-text", markup=False)

    def on_resize(self, event: events.Resize) -> None:
        self._sync_compact_height(event.size.height)

    def _on_screen_layout(self, _screen: Screen[object]) -> None:
        self._sync_compact_height(self.size.height)

    def _sync_compact_height(self, height: int) -> None:
        if height > 0:
            self.set_class(height < 15, "-compact")

    def on_mount(self) -> None:
        # An early geometry read can consume Textual's size change before it
        # emits Resize. Reconcile after layouts too, with deferred delivery so
        # the screen has finished clearing its pending-layout flag.
        self._layout_screen = self.screen
        self._layout_screen.screen_layout_refresh_signal.subscribe(self, self._on_screen_layout)
        self.query_one("#athena-editor", TextArea).border_title = "query editor"
        self.query_one("#athena-query-controls").border_title = "query controls"
        self.query_one("#athena-query-detail").border_title = "execution detail"
        self._refresh()
        self._sub = self._vm.on_property_changed.subscribe(on_next=self._on_vm_changed)
        self._page_sub = self._page_vm.on_property_changed.subscribe(self._on_page_changed)
        # SQL documents and completion publish on their own streams, not the page's.
        self._collaborator_subs = [
            self._page_vm.authoring.on_property_changed.subscribe(self._on_page_changed),
            self._page_vm.completion.on_property_changed.subscribe(self._on_page_changed),
            # The VM publishes ``is_executing`` before the Run command clears its own
            # in-flight flag. A refresh between the two left Run disabled, because
            # only the command announces that later change.
            self._vm.execute_command.can_execute_changed.subscribe(self._on_command_changed),
            self._vm.cancel_command.can_execute_changed.subscribe(self._on_command_changed),
        ]
        if self._page_vm.drafts is not None:
            self._drafts_sub = self._page_vm.drafts.on_property_changed.subscribe(
                self._on_vm_changed
            )

    def on_unmount(self) -> None:
        if self._page_sub is not None:
            self._page_sub.dispose()
            self._page_sub = None
        if self._layout_screen is not None:
            self._layout_screen.screen_layout_refresh_signal.unsubscribe(self)
            self._layout_screen = None
        if self._sub is not None:
            self._sub.dispose()
            self._sub = None

        if self._drafts_sub is not None:
            self._drafts_sub.dispose()
            self._drafts_sub = None
        for subscription in self._collaborator_subs:
            subscription.dispose()
        self._collaborator_subs = []

    def on_text_area_changed(self, event: TextArea.Changed) -> None:
        if event.text_area.id != "athena-editor" or self._syncing_editor:
            return
        sql = event.text_area.text
        expected_revision = self._vm.editor_revision + int(sql != self._vm.sql)
        self._vm.set_sql(sql)
        # SQL observers run synchronously and may install a newer document.
        # Acknowledge only this native edit, so that later VM SQL still projects.
        if self._vm.sql == sql and self._vm.editor_revision == expected_revision:
            self._editor_vm_revision = expected_revision

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "athena-execute":
            self.dispatch_execute()
        elif event.button.id == "athena-cancel":
            self.dispatch_cancel()
        elif event.button.id == "athena-drafts":
            self.post_message(self.OpenDrafts())
        elif event.button.id == "athena-authoring":
            self.dispatch_authoring("menu")
        elif event.button.id == "athena-query-options":
            if self._options_pending or not self.authoring_available():
                return
            self._options_pending = True
            context = self._vm.context
            revision = self._page_vm.context_choice_revision

            async def show_options() -> None:
                modal = QueryOptionsModal(
                    self._vm,
                    current=lambda: (
                        self.is_mounted
                        and self._page_vm._is_alive()
                        and self._vm.context == context
                        and self._page_vm.context_choice_revision == revision
                    ),
                )
                try:
                    await self.app.push_screen_wait(modal)
                finally:
                    modal.invalidate()
                    self._options_pending = False

            self._run_lifecycle_worker(show_options, group="athena-query-options", exclusive=False)

    def authoring_available(self, command: str = "menu") -> bool:
        return (
            self.is_mounted
            and self.is_attached
            and self.is_running
            and self._page_vm._is_alive()
            and self._page_vm.active_view == "query"
            and not self._authoring_pending
            and not self._vm.is_context_resolving
            and not self._vm.is_submitting
            and not self._vm.is_executing
            and (command != "complete" or not self._page_vm.completion.busy)
        )

    def dispatch_authoring(self, command: str) -> None:
        if not self.authoring_available(command):
            return
        self._sync_sql_from_editor()
        editor = self.query_one("#athena-editor", TextArea)
        capture = _EditorCapture(
            editor.text,
            editor.selection,
            self._vm.editor_revision,
            self._page_vm.authoring.ownership_revision,
            self._vm.context,
            self._page_vm.context_choice_revision,
        )
        self._authoring_pending = True
        self._run_lifecycle_worker(
            partial(self._perform_authoring, command, capture),
            group="athena-authoring",
            exclusive=False,
        )

    def _owns_capture(self, capture: _EditorCapture) -> bool:
        task = asyncio.current_task()
        if (
            not self.is_mounted
            or not self.is_attached
            or not self.is_running
            or not self._page_vm._is_alive()
            or (task is not None and task.cancelling())
        ):
            return False
        editor = self.query_one("#athena-editor", TextArea)
        return (
            self._page_vm.active_view == "query"
            and editor.text == capture.text
            and editor.selection == capture.selection
            and self._vm.editor_revision == capture.editor_revision
            and self._page_vm.authoring.ownership_revision == capture.document_revision
            and self._vm.context == capture.context
            and self._page_vm.context_choice_revision == capture.context_revision
        )

    async def _confirm_sql(self, message: str) -> bool:
        return await ask_sql_confirmation(
            self, hub=self._hub, dispatcher=self._page_vm.dispatcher, message=message
        )

    async def _show_prompt(self, prompt: SqlChoiceModal | SqlValueModal) -> str | None:
        try:
            return await self.app.push_screen_wait(prompt)
        finally:
            # push_screen_wait shields the screen's future; worker retirement
            # must invalidate its exact prompt without dismissing a newer one.
            prompt.invalidate()

    def _native_edit(self, text: str, start: tuple[int, int], end: tuple[int, int]) -> None:
        editor = self.query_one("#athena-editor", TextArea)
        editor.history.checkpoint()
        editor.replace(text, start, end, maintain_selection_offset=False)
        editor.history.checkpoint()
        self._vm.set_sql(editor.text)

    async def _perform_authoring(self, command: str, capture: _EditorCapture) -> None:
        authoring = self._page_vm.authoring
        try:
            if not self._owns_capture(capture):
                return
            if command == "menu":
                selected = await self._show_prompt(SqlChoiceModal("SQL authoring", SQL_COMMANDS))
                if selected is None or not self._owns_capture(capture):
                    return
                command = selected
            editor = self.query_one("#athena-editor", TextArea)
            if command == "format":
                result = await authoring.format_document()
                if result is not None and result.reason is None and self._owns_capture(capture):
                    self._native_edit(
                        result.sql,
                        (0, 0),
                        editor.document.end,
                    )
            elif command == "complete":
                batch = await self._page_vm.completion.complete(
                    len(editor.document.get_text_range((0, 0), capture.selection.end))
                )
                if (
                    not self._owns_capture(capture)
                    or not self._page_vm.completion.is_batch_current(batch)
                    or batch is None
                ):
                    return
                selected = await self._show_prompt(
                    SqlChoiceModal(
                        "SQL completion",
                        tuple(
                            (str(i), f"{choice.label} · {choice.kind} {choice.detail}")
                            for i, choice in enumerate(batch.choices)
                        ),
                        detail=batch.message,
                    )
                )
                if (
                    selected is not None
                    and self._owns_capture(capture)
                    and self._page_vm.completion.is_batch_current(batch)
                ):
                    # Candidates are computed for the token under the cursor, so only
                    # that token is replaced; a selection is not part of the target.
                    document = Document(capture.text)
                    start = document.get_location_from_index(batch.target.start)
                    end = document.get_location_from_index(batch.target.end)
                    self._native_edit(batch.choices[int(selected)].text, start, end)
            elif command in {"open", "save", "save_as"}:
                path = authoring.path
                if command != "save" or path is None:
                    value = await self._show_prompt(
                        SqlValueModal(
                            "Open local SQL file"
                            if command == "open"
                            else "Save local SQL file as",
                            value=str(path) if path else "",
                            detail="UTF-8 .sql · up to 1 MiB · existing files require confirmation",
                        )
                    )
                    if value is None or not self._owns_capture(capture):
                        return
                    try:
                        path = Path(value).expanduser().absolute()
                    except (OSError, ValueError, RuntimeError):
                        authoring.report_invalid_path()
                        return
                if path is not None:
                    if command == "open":
                        await authoring.open_sql(path, confirm=self._confirm_sql)
                    else:
                        await authoring.save_sql(path, confirm=self._confirm_sql)
            elif command == "save_snippet":
                name = await self._show_prompt(
                    SqlValueModal(
                        "Save local SQL snippet",
                        detail="Local library only · name up to 80 characters · no AWS named-query changes",
                    )
                )
                if name is not None and self._owns_capture(capture):
                    await authoring.save_snippet(name)
            elif command == "insert_snippet":
                if not await authoring.load_snippets() or not self._owns_capture(capture):
                    return
                selected = await self._show_prompt(
                    SqlChoiceModal(
                        "Local SQL snippets",
                        tuple((s.id, f"{s.name} · {s.provenance}") for s in authoring.snippets),
                        detail="Local library · separate from AWS named queries and prepared statements",
                    )
                )
                if selected is not None and self._owns_capture(capture):
                    sql = authoring.snippet_sql(selected)
                    if sql is not None:
                        self._native_edit(sql, capture.selection.start, capture.selection.end)
        finally:
            self._authoring_pending = False
            if self.is_mounted and self.is_attached and self.is_running:
                self._refresh(sync_editor=False)
                if (
                    self.screen is self.app.screen
                    and self._page_vm._is_alive()
                    and self._page_vm.active_view == "query"
                    and self.app.focused
                    in (None, self.query_one("#athena-editor"), self.query_one("#athena-authoring"))
                ):
                    self.query_one("#athena-editor", TextArea).focus()

    def dispatch_execute(self) -> None:
        """Start the query on a worker, never on the message pump.

        ``AthenaQueryVM.execute`` awaits ``StartQueryExecution`` with a
        10-second connect and 60-second read timeout across up to six adaptive
        attempts. Textual awaits a binding's action inside the App's message
        handler, so the keyboard path used to block the pump for that whole
        round trip: no repaint, no key handling, and no way to reach the cancel
        key -- while clicking the very same control stayed responsive, because
        the button path already dispatched. Both paths now take this one.

        The worker is not exclusive: replacing it would cancel the running
        query and start a second, billed one. The view model ignores a Run
        while it is busy.
        """
        self._sync_sql_from_editor()
        self._run_lifecycle_worker(self._vm.execute, group="athena-query-execute", exclusive=False)

    def dispatch_cancel(self) -> None:
        """Cancel on a worker, for the same reason as :meth:`dispatch_execute`."""
        self._run_lifecycle_worker(self._vm.cancel, group="athena-query-cancel")

    def action_focus_next(self) -> None:
        self._move_focus(forward=True)

    def action_focus_previous(self) -> None:
        self._move_focus(forward=False)

    def insert_table_reference(self, identifier: str) -> bool:
        if not identifier:
            return False
        try:
            editor = self.query_one("#athena-editor", TextArea)
        except Exception:
            return False
        selection = editor.selection
        editor.replace(
            identifier,
            selection.start,
            selection.end,
            maintain_selection_offset=False,
        )
        self._vm.set_sql(editor.text)
        return True

    def refresh_from_vm(self) -> None:
        self._refresh()

    def refresh_metadata_from_vm(self) -> None:
        """Project page metadata and controls without replacing queued editor input."""
        self._refresh(sync_editor=False)

    def _move_focus(self, *, forward: bool) -> None:
        targets: tuple[Widget, ...] = (
            self.query_one("#athena-editor", TextArea),
            self.query_one("#athena-execute", Button),
            self.query_one("#athena-cancel", Button),
            self.query_one("#athena-drafts", Button),
            self.query_one("#athena-authoring", Button),
            self.query_one("#athena-query-options", Button),
            self.query_one("#athena-query-status", Static),
            self.query_one("#athena-query-detail", VerticalScroll),
        )
        focus_chain = self.screen.focus_chain
        focused = self.app.focused
        try:
            index = targets.index(focused)
        except ValueError:
            # A control this ring does not list must not trap Tab.
            self._move_focus_outside_surface(focus_chain, forward=forward)
            return
        candidates = targets[index + 1 :] if forward else targets[:index][::-1]
        for target in candidates:
            if target in focus_chain:
                target.focus()
                return
        self._move_focus_outside_surface(focus_chain, forward=forward)

    def _move_focus_outside_surface(
        self,
        focus_chain: list[Widget],
        *,
        forward: bool,
    ) -> None:
        focused = self.app.focused
        if focused is None:
            return
        try:
            index = focus_chain.index(focused)
        except ValueError:
            return
        ordered = (
            [*focus_chain[index + 1 :], *focus_chain[:index]]
            if forward
            else [*focus_chain[:index][::-1], *focus_chain[index + 1 :][::-1]]
        )
        for target in ordered:
            if self not in target.ancestors_with_self:
                target.focus()
                return

    def _on_vm_changed(self, _property_name: str) -> None:
        self.call_after_refresh(self._refresh)

    def _on_command_changed(self, _: None) -> None:
        if self.is_mounted and self.is_attached and self.is_running:
            self.call_after_refresh(self._refresh_command_buttons)

    def _refresh_command_buttons(self) -> None:
        try:
            execute = self.query_one("#athena-execute", Button)
            cancel = self.query_one("#athena-cancel", Button)
        except NoMatches:
            return
        execute.disabled = not self._vm.execute_command.can_execute()
        cancel.disabled = not self._vm.cancel_command.can_execute()

    def _on_page_changed(self, _property_name: str) -> None:
        if self.is_mounted and self.is_attached and self.is_running:
            self.call_after_refresh(self._refresh_document_metadata)

    def _refresh_document_metadata(self) -> None:
        self._refresh(
            sync_editor=self._replacement_revision != self._page_vm.authoring.replacement_revision
        )

    def _sync_sql_from_editor(self) -> None:
        try:
            editor = self.query_one("#athena-editor", TextArea)
        except Exception:
            return
        self._vm.set_sql(editor.text)

    def _refresh(self, *, sync_editor: bool = True) -> None:
        try:
            editor = self.query_one("#athena-editor", TextArea)
            execute = self.query_one("#athena-execute", Button)
            cancel = self.query_one("#athena-cancel", Button)
            status = self.query_one("#athena-query-status", Static)
            detail = self.query_one("#athena-query-detail-text", Static)
            # Every control is looked up here: a refresh queued before
            # teardown can run after only some of them were removed.
            authoring_button = self.query_one("#athena-authoring", Button)
            options_button = self.query_one("#athena-query-options", Button)
            button = self.query_one("#athena-drafts", Button)
        except Exception:
            return
        replacement_changed = (
            self._replacement_revision != self._page_vm.authoring.replacement_revision
        )
        if sync_editor and (
            replacement_changed or self._editor_vm_revision != self._vm.editor_revision
        ):
            # A queued refresh with no new VM document must preserve native
            # input whose Changed message has not reached the VM yet.
            if editor.text != self._vm.sql or replacement_changed:
                self._syncing_editor = True
                try:
                    # Changed is queued by Textual. A projection must not later
                    # echo its old text over a newer VM document.
                    with editor.prevent(TextArea.Changed):
                        editor.text = self._vm.sql
                    self._replacement_revision = self._page_vm.authoring.replacement_revision
                finally:
                    self._syncing_editor = False
            self._editor_vm_revision = self._vm.editor_revision
        execute.disabled = not self._vm.execute_command.can_execute()
        cancel.disabled = not self._vm.cancel_command.can_execute()
        authoring = self._page_vm.authoring
        document = authoring.path.name if authoring.path else "Untitled"
        message = authoring.status_message or self._status_text()
        if self._page_vm.completion.state != "idle":
            message = self._page_vm.completion.message
        if (
            self._vm.is_context_resolving
            or self._vm.is_submitting
            or self._vm.is_executing
            or self._vm.state is not None
            or self._vm.validation_error is not None
            or self._vm.error_text is not None
            or self._vm.draft_execution_blocked
        ):
            # Authoring feedback must never replace execution ownership,
            # progress, validation, error or draft-block feedback for Run/Stop.
            message = self._status_text()
        status.update(escape_controls(f"{document}{' *' if authoring.dirty else ''} · {message}"))
        status.tooltip = Text(
            escape_controls(str(authoring.path)) if authoring.path else "Unsaved local SQL document"
        )
        authoring_button.disabled = not self.authoring_available()
        options_button.disabled = not self.authoring_available()
        detail.update(self._detail_text())
        drafts = self._page_vm.drafts
        button.display = drafts is not None and drafts.enabled
        editor.border_title = (
            "query editor · " + DRAFT_LABELS.get(self._vm.draft_state, "No saved draft")
            if button.display
            else "query editor"
        )
        detail.set_class(
            self._vm.error_text is not None
            or self._page_vm.workgroup_detail_error_text is not None,
            "-error",
        )

    def _status_text(self) -> str:
        ref = self._vm.execution_ref
        if self._vm.is_context_resolving:
            state = "RESOLVING TABLE CONTEXT"
        elif self._vm.is_submitting:
            state = "SUBMITTING"
        elif self._vm.validation_error is not None:
            # The refused SQL is not the execution that the state describes.
            return "INVALID QUERY"
        elif (
            self._vm.error_text is not None
            and not self._vm.is_executing
            and self._vm.state in (None, QueryState.QUEUED, QueryState.RUNNING)
        ):
            # A failed request or poll leaves no query in flight, so the last
            # QUEUED or RUNNING state it reported is not current.
            state = "REQUEST FAILED"
        elif self._vm.draft_execution_blocked and not self._vm.is_executing:
            return "Run blocked · see Drafts"
        elif self._vm.state is not None:
            state = self._vm.state.value
        elif self._vm.error_text is not None:
            state = "REQUEST FAILED"
        elif not self._vm.sql:
            return "Enter a read-only query"
        else:
            return "Ready · read-only SQL"
        return state if ref is None else f"{state} · {ref.execution_id}"

    def _detail_text(self) -> str:
        rows: list[str] = []
        if self._page_vm.authoring.path is not None:
            rows.append(f"SQL file        {self._page_vm.authoring.path}")
        if self._page_vm.authoring.status_message:
            rows.append(f"SQL authoring   {self._page_vm.authoring.status_message}")
        for label, error_text in (
            ("Workgroup", self._page_vm.workgroup_detail_error_text),
            ("Workgroups", self._page_vm.workgroups_error_text),
            ("Catalogs", self._page_vm.catalogs_error_text),
            ("Databases", self._page_vm.databases_error_text),
        ):
            if error_text is not None:
                rows.append(f"{label:<15} {error_text}")
        if self._vm.validation_error is not None:
            rows.append(f"Validation      {self._vm.validation_error}")
        if self._vm.error_text is not None:
            rows.append(f"Request         {self._vm.error_text}")
        if self._vm.state_reason is not None:
            rows.append(f"State detail    {self._vm.state_reason}")
        error = self._vm.query_error
        if error is not None:
            rows.extend(
                (
                    f"Error category  {display_value(error.category)}",
                    f"Error type      {display_value(error.error_type)}",
                    f"Retryable       {display_value(error.retryable)}",
                    f"Message         {error.message}",
                )
            )
        workgroup = self._page_vm.workgroup_detail
        if workgroup is not None and workgroup.summary.name != self._vm.context.workgroup:
            workgroup = None
        cutoff = "Unavailable (workgroup metadata not loaded)"
        if workgroup is not None:
            value = workgroup.bytes_scanned_cutoff
            if value is None:
                cutoff = "Not reported by workgroup"
            elif type(value) is not int or value < 10_000_000:
                cutoff = "Invalid workgroup metadata"
            else:
                cutoff = f"{value} bytes ({humanize_bytes(value)})"
        rows.append(f"Scan cutoff     {cutoff}")
        reason = self._vm.reuse_unavailable_reason
        reuse = (
            f"On · up to {self._vm.reuse_max_age_minutes} minutes"
            if self._vm.reuse_enabled
            else "Off"
        )
        rows.append(f"Result reuse    {reuse}" + (f" · {reason}" if reason else ""))
        if workgroup is not None:
            managed = workgroup.managed_query_results_enabled
            rows.extend(
                (
                    f"{'Workgroup mode':<15} {'managed results' if managed else 'S3 output'}",
                    f"{'Configuration':<15} "
                    f"{'enforced' if workgroup.enforce_workgroup_configuration else 'caller configurable'}",
                    f"{'Workgroup output':<15} "
                    f"{'Athena managed' if managed else display_value(workgroup.output_location)}",
                )
            )
        stats = self._vm.statistics
        if self._vm.execution_ref is not None:
            rows.extend(
                (
                    f"Engine          {display_value(self._vm.engine_version)}",
                    f"Bytes scanned   {display_value(stats.bytes_scanned)}",
                    f"Reused result   {'Yes' if stats.reused_previous_result else 'No'}",
                    f"Queue           {display_value(stats.queue_ms)} ms",
                    f"Planning        {display_value(stats.planning_ms)} ms",
                    f"Engine time     {display_value(stats.engine_ms)} ms",
                    f"Result          {display_value(self._vm.output_location)}",
                )
            )
        if (
            self._page_vm.drafts is not None
            and self._page_vm.drafts.enabled
            and self._vm.draft_error_text
        ):
            rows.append(self._vm.draft_error_text)
        # Paths, state reasons and error messages are unconstrained strings, and
        # each row is one line: a line feed in a value must not draw a new row.
        return "\n".join(escape_controls(row) for row in rows) if rows else "No execution yet"


__all__ = ["AthenaQueryView"]
