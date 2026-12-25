"""S3ConnectionsPanel — list + CRUD chips for s3-compatible connections."""

from __future__ import annotations

from textual import on, work
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.css.query import NoMatches
from textual.widget import Widget
from textual.widgets import Button, Static
from vmx import Message, MessageHub

from aws_tui.infra.config_store import ConfigError, ConnectionEntry
from aws_tui.infra.redaction import redact_text, safe_endpoint_display
from aws_tui.ui.widgets.confirm_modal import ask_with_scratch_confirmation
from aws_tui.ui.widgets.settings.connection_form import (
    ConnectionFormCancelled,
    ConnectionFormInline,
    ConnectionFormSubmitted,
)
from aws_tui.vm.chrome.confirm_vm import (
    ConfirmPath,
    ConfirmRequest,
)
from aws_tui.vm.settings.s3_compat_form import S3CompatForm
from aws_tui.vm.settings.s3_connections_vm import S3ConnectionsVM


class _RowAccent(Static):
    """1-cell wide colored left rule for a connection row."""


class _AddButton(Button):
    """Pill-shaped 'Add s3-compatible connection' button."""


class _ChipEdit(Button):
    """Inline edit chip for a connection row."""


class _ChipDelete(Button):
    """Inline delete chip for a connection row."""


class S3ConnectionsPanel(Widget):
    """Renders the list of s3-compatible connections + CRUD chips."""

    DEFAULT_CSS = """
    /* Auto-size to content (rows + optional inline form). The earlier
       ``1fr`` posture stretched the panel to absorb whatever
       VerticalScroll handed it, leaving a tall blank region when the
       user hadn't added any connections yet. With the post-PR-67
       per-Collapsible borders on the Settings page, the surrounding
       Collapsible now gives the panel a proper visual frame; the
       panel itself just needs to fit its content. The form-open
       case sizes naturally tall — VerticalScroll above will scroll
       to reach the Save button when total content exceeds the
       viewport. */
    S3ConnectionsPanel {
        height: auto;
        width: 1fr;
    }
    S3ConnectionsPanel > #panel-body {
        height: auto;
        padding: 0 1;
    }
    S3ConnectionsPanel .connection-row {
        height: 1;
        width: 1fr;
    }
    S3ConnectionsPanel .empty-state {
        height: auto;
        padding: 1 2;
    }
    S3ConnectionsPanel .empty-state Static {
        text-align: center;
    }
    """

    def __init__(self, *, vm: S3ConnectionsVM, hub: MessageHub[Message]) -> None:
        super().__init__()
        self._vm: S3ConnectionsVM = vm
        self._hub: MessageHub[Message] = hub
        # Index-keyed map from row id slug to connection name. The
        # name itself can't go into the widget id because Textual
        # validates against ``^[a-zA-Z_-][a-zA-Z0-9_-]*$`` and would
        # raise ``BadIdentifier`` on a config.toml-loaded name
        # containing ``[``, ``.``, whitespace, or any non-ASCII
        # character. Rebuilt on every render in ``_render_children``.
        self._id_to_name: dict[str, str] = {}
        self._edit_generation = 0
        # Advanced only when the form is reopened for a different intent (Add or Edit). A save compares
        # against it; Delete and list refreshes do not reopen the form, so they must not strand a save.
        self._intent_generation = 0
        self._edit_form_revision: int | None = None
        # The connection whose Edit chip opened the form, or None for the Add button.
        # Focus goes back to that control when the user cancels the form.
        self._form_opener: str | None = None

    @property
    def vm(self) -> S3ConnectionsVM:
        return self._vm

    def compose(self) -> ComposeResult:
        yield Vertical(*self._render_children(), id="panel-body")
        status = Static("", id="connection-read-status", markup=False)
        status.display = False
        yield status
        yield ConnectionFormInline()

    def on_hide(self) -> None:
        self._edit_generation += 1
        self._set_read_status("")

    def on_unmount(self) -> None:
        self._edit_generation += 1

    def _render_children(self) -> list[Widget]:
        """Build the body's children as constructed widget instances.

        Safe to call OUTSIDE compose() (no context-manager state required).
        Advancing the edit generation is the caller's decision (``refresh_rows``), not a side effect.
        """
        # Rows require metadata only. A locked keychain must not prevent the
        # user from opening Settings; malformed configuration still needs a
        # guarded compose path.
        try:
            conns = self._vm.connection_metadata
        except Exception as exc:
            self._id_to_name = {}
            # A ConfigError names the table and key to repair. Other errors may carry private text.
            reason = str(exc) if isinstance(exc, ConfigError) else f"{type(exc).__name__}."
            return [
                Vertical(
                    Static("S3-compatible connections are unavailable."),
                    Static(""),
                    Static(f"Connection metadata could not be read: {reason}", markup=False),
                    Static("Check the configuration and reopen Settings."),
                    classes="empty-state",
                )
            ]
        if not conns:
            return [
                Vertical(
                    Static("No S3-compatible connections configured yet."),
                    Static(""),
                    Static("Add one to access MinIO, Wasabi, R2, etc."),
                    Static("from the same panes you use for AWS S3."),
                    Static(""),
                    _AddButton("+ Add s3-compatible connection", id="add-empty"),
                    classes="empty-state",
                )
            ]
        children: list[Widget] = []
        # Rebuild the id → name map. Use index-based slugs because
        # connection names can come from a config.toml that allows
        # quoted bracketed keys (``[connections."minio[v2]"]``) or
        # any other character Textual's ``^[a-zA-Z_-][a-zA-Z0-9_-]*$``
        # widget-id grammar rejects. Without this the Settings page
        # crashes on mount before the user can even see the row to
        # repair the bad name.
        self._id_to_name = {}
        for idx, c in enumerate(conns):
            self._id_to_name[str(idx)] = c.name
            # ``markup=False`` on every user-controlled field. The
            # connection-form validator gates ``c.name`` against
            # ``[A-Za-z0-9_-]{1,32}`` so brackets are blocked there,
            # but ``endpoint_url`` and ``region`` are not similarly
            # restricted, and ``c.name`` itself can arrive from a
            # hand-edited config.toml. Defensive guard.
            children.append(
                Horizontal(
                    _RowAccent("▎", classes="row-accent"),
                    Static(c.name, classes="row-name", markup=False),
                    Static(
                        safe_endpoint_display(c.endpoint_url) or "",
                        classes="row-endpoint",
                        markup=False,
                    ),
                    Static(c.region, classes="row-region", markup=False),
                    # Glyph-only controls need a label: "✕" beside "✎" is not
                    # self-evidently "delete this connection" rather than
                    # "close", and one of these is destructive. Every
                    # comparable control in the tree already carries a tooltip.
                    _ChipEdit(
                        "✎",
                        id=f"edit-{idx}",
                        classes="row-chip-edit",
                        tooltip="Edit connection",
                    ),
                    _ChipDelete(
                        "✕",
                        id=f"delete-{idx}",
                        classes="row-chip-delete",
                        tooltip="Delete connection",
                    ),
                    classes="connection-row",
                    id=f"row-{idx}",
                )
            )
        children.append(_AddButton("+ Add s3-compatible connection", id="add-populated"))
        return children

    async def refresh_rows(self, *, invalidate_edits: bool = True) -> None:
        """Tear down + re-render the body container after a CRUD op.

        ``remove_children()`` returns an ``AwaitRemove``; awaiting it
        ensures the old widgets are fully unmounted before the new ones
        are mounted, preventing ``DuplicateIds`` errors.

        A save passes ``invalidate_edits=False``: a newer Edit that is still
        loading is not stale because a save finished, and bumping the
        generation would discard it without opening its form.
        """
        if invalidate_edits:
            self._edit_generation += 1
            self._set_read_status("")
        body = self.query_one("#panel-body", Vertical)
        await body.remove_children()
        await body.mount_all(self._render_children())

    @on(Button.Pressed, "#add-empty, #add-populated")
    def _on_add(self, event: Button.Pressed) -> None:
        event.stop()
        self._on_add_clicked()

    def _on_add_clicked(self) -> None:
        self._edit_generation += 1
        self._intent_generation += 1
        self._form_opener = None
        self._set_read_status("")
        form = self.query_one(ConnectionFormInline)
        form.open_for_add()

    @on(Button.Pressed, ".row-chip-edit")
    def _on_edit(self, event: Button.Pressed) -> None:
        event.stop()
        if not event.button.is_attached or not any(
            event.button is current for current in self.query(_ChipEdit)
        ):
            return
        btn_id = event.button.id or ""
        slug = btn_id.removeprefix("edit-")
        # Map back through ``_id_to_name`` because the button id is
        # an index slug (Textual widget-id grammar rejects names
        # containing brackets / dots / whitespace, so we can't
        # round-trip the name through the id).
        name = self._id_to_name.get(slug)
        if name is None:
            return
        self._on_edit_clicked(name)

    def _on_edit_clicked(self, name: str) -> None:
        if name not in self._id_to_name.values():
            return
        self._edit_generation += 1
        self._intent_generation += 1
        self._form_opener = name
        form = self.query_one(ConnectionFormInline)
        self._edit_form_revision = form.intent_revision
        self._set_read_status("Loading connection. Unlock the keychain if prompted.")
        self._load_edit(name, self._edit_generation, form, form.intent_revision)

    def _set_read_status(self, text: str) -> None:
        try:
            status = self.query_one("#connection-read-status", Static)
        except NoMatches:
            return
        status.update(text)
        status.display = bool(text)

    def _owns_edit(self, generation: int, form: ConnectionFormInline, revision: int) -> bool:
        return (
            generation == self._edit_generation
            and self.is_attached
            and self._vm.is_constructed
            and form.is_attached
            and form.parent is self
            and form.intent_revision == revision
            and all(node.display and node.visible for node in self.ancestors_with_self)
        )

    @work(exclusive=True, group="s3-connections-edit")
    async def _load_edit(
        self, name: str, generation: int, form: ConnectionFormInline, revision: int
    ) -> None:
        if not self._owns_edit(generation, form, revision):
            if self.is_attached and generation == self._edit_generation:
                self._set_read_status("")
            return
        try:
            existing = await self._vm.find_by_name_async(name)
        except Exception:
            if self._owns_edit(generation, form, revision):
                message = (
                    "Could not load this connection. Check its configuration or unlock "
                    "the keychain, then try Edit again."
                )
                self._set_read_status(message)
                self._surface_error_toast(message, toast_id="edit-credentials-error")
            elif self.is_attached and generation == self._edit_generation:
                self._set_read_status("")
            return
        if not self._owns_edit(generation, form, revision):
            if self.is_attached and generation == self._edit_generation:
                self._set_read_status("")
            return
        if existing is None:
            self._set_read_status("This connection is no longer available. Refresh the list.")
            return
        defaults = S3CompatForm(
            name=existing.name,
            endpoint_url=existing.endpoint_url or "",
            region=existing.region,
            access_key_id=existing.access_key_id or "",
            secret_access_key=existing.secret_access_key or "",
            session_token=existing.session_token,
            force_path_style=existing.force_path_style,
            verify_tls=existing.verify_tls,
        )
        self._set_read_status("")
        form.open_for_edit(name=name, defaults=defaults)

    @on(Button.Pressed, ".row-chip-delete")
    def _on_delete(self, event: Button.Pressed) -> None:
        event.stop()
        if not event.button.is_attached or not any(
            event.button is current for current in self.query(_ChipDelete)
        ):
            return
        btn_id = event.button.id or ""
        slug = btn_id.removeprefix("delete-")
        # Same id-slug → name mapping as the edit handler.
        name = self._id_to_name.get(slug)
        if name is None:
            return
        self._edit_generation += 1
        self._set_read_status("")
        self._do_delete(name)

    @work(exclusive=True, group="s3-connections-delete")
    async def _do_delete(self, name: str) -> None:
        # The latest delete request supersedes any in-flight request in
        # this group, so two workers cannot confirm and remove concurrently.
        request = ConfirmRequest(
            title=f"Delete connection {name!r}?",
            paths=(ConfirmPath(label="Name", path=name),),
            body_lines=("This cannot be undone.",),
            confirm_label="Delete",
            cancel_label="Cancel",
            danger=True,
        )
        confirmed = await ask_with_scratch_confirmation(
            self.app, request, hub=self._hub, dispatcher=self._vm.dispatcher
        )
        if not confirmed:
            return
        try:
            await self._vm.remove_async(name)
        except Exception as exc:
            # The connection vanished between the dialog opening and our
            # remove() call (concurrent edit, file corruption, etc.).
            # Surface the failure rather than letting it crash the worker.
            self._surface_error_toast(
                f"Could not delete {name!r}: {redact_text(str(exc))}",
                toast_id=f"delete-error-{name}",
            )
            return
        form = self.query_one(ConnectionFormInline)
        if form.editing_name == name:
            # A Save of the deleted connection can only fail, so the Edit form closes.
            form.close()
        await self.refresh_rows()

    def _surface_error_toast(self, text: str, toast_id: str) -> None:
        """Show an ERROR-level toast if the app context is available.

        Uses the public ``app_ctx`` property instead of reaching into
        ``_app_ctx``. The ``hasattr`` gate still covers tests / harnesses
        that mount this panel under a vanilla Textual ``App`` without
        the ``AwsTuiApp`` wrapper.
        """
        if hasattr(self.app, "app_ctx"):
            from aws_tui.ui import notifications

            notifications.error(
                self.app.app_ctx.root_vm.chrome.toast_stack,
                subject="Settings",
                message=text,
                toast_id=toast_id,
            )

    async def on_connection_form_submitted(self, event: ConnectionFormSubmitted) -> None:
        """Handle a Save from the inline form.

        The form stays open until *this* handler decides the persistence
        step succeeded.  On success we call ``form.close()`` then refresh
        the row list.  On failure we keep the form open and surface an
        error (mark name field + toast).

        Async so we can ``await self.refresh_rows()`` directly; using
        ``run_worker`` would silently swallow any exception from the
        refresh (e.g., panel not yet mounted) and the user would see
        the form close without the list updating.
        """
        self._edit_generation += 1
        self._set_read_status("")
        form = self.query_one(ConnectionFormInline)
        entry = self._vm.entry_from_form(event.form)
        # The keychain and the config file run in a worker, so the message loop keeps handling
        # keys and the form's own controls while a prompt or lock is pending.
        self._save_submitted(event, form, entry, form.intent_revision, self._intent_generation)

    def _form_is_live(self, form: ConnectionFormInline, revision: int, generation: int) -> bool:
        """The panel, its form and this save's intent are still current.

        Add and Edit reopen the same widget while a save is pending, advancing its revision. An Edit
        that is still loading has not reopened the form yet, so it advances only the panel's edit
        generation. A save that finishes after either must not close, or mark, the newer intent's
        form.
        """
        return (
            self.is_attached
            and form.is_attached
            and form.intent_revision == revision
            and self._intent_generation == generation
        )

    @work(exclusive=False, group="s3-connections-save")
    async def _save_submitted(
        self,
        event: ConnectionFormSubmitted,
        form: ConnectionFormInline,
        entry: ConnectionEntry,
        revision: int,
        generation: int,
    ) -> None:
        if event.mode == "add":
            try:
                await self._vm.add_async(entry)
            except ValueError:
                # Duplicate name — keep form open, mark the field invalid.
                if self._form_is_live(form, revision, generation):
                    form.mark_name_invalid()
                if self.is_attached:
                    self._surface_error_toast(
                        f"Connection {event.form.name!r} already exists.",
                        toast_id=f"duplicate-{event.form.name}",
                    )
                return
            except Exception as exc:
                # ConfigError (invalid kind), OSError (disk full / read-only),
                # or anything else from ConfigStore.save(). Keep the form
                # open so the user doesn't lose their entered values; surface
                # the error so they understand why it didn't save.
                # ``clear_submitting()`` re-arms the re-entrancy flag so the
                # user can retry after fixing the underlying problem.
                if self._form_is_live(form, revision, generation):
                    form.clear_submitting()
                if self.is_attached:
                    self._surface_error_toast(
                        f"Could not save {event.form.name!r}: {redact_text(str(exc))}",
                        toast_id=f"add-error-{event.form.name}",
                    )
                return
        else:  # "edit"
            if event.original_name is None:
                # A contract violation from the form widget, not user input.
                # As an ``assert`` this vanished under ``python -O`` and the
                # ``None`` reached ``update()``, which raised a confusing
                # "connection cannot be renamed in place: old=None" instead.
                if self.is_attached:
                    self._surface_error_toast(
                        "Could not save: the edit form did not report which connection it was editing.",
                        toast_id="edit-error-missing-original-name",
                    )
                if self._form_is_live(form, revision, generation):
                    form.clear_submitting()
                return
            try:
                await self._vm.update_async(event.original_name, entry)
            except Exception as exc:
                if self._form_is_live(form, revision, generation):
                    form.clear_submitting()
                if self.is_attached:
                    self._surface_error_toast(
                        f"Could not save {event.form.name!r}: {redact_text(str(exc))}",
                        toast_id=f"edit-error-{event.form.name}",
                    )
                return
        # Persistence succeeded — close the form and refresh the list.
        if self._form_is_live(form, revision, generation):
            form.close()
        try:
            await self.refresh_rows(invalidate_edits=False)
        except Exception as exc:
            if self.is_attached:
                self._surface_error_toast(
                    f"Connection saved, but the list could not refresh: {redact_text(str(exc))}",
                    toast_id="save-refresh-error",
                )

    def on_connection_form_cancelled(self, event: ConnectionFormCancelled) -> None:
        """Retire pending edit reads when the current form is cancelled."""
        # close() advances the form revision synchronously. If a newer Edit
        # already captured that revision, this queued cancellation predates it.
        form = self.query_one(ConnectionFormInline)
        if self._edit_form_revision == form.intent_revision:
            return
        self._edit_generation += 1
        self._set_read_status("")
        focused = self.app.focused
        if focused is None or form in focused.ancestors_with_self:
            # The closed form hides the focused control, or Textual dropped focus.
            self._focus_form_opener()

    def _focus_form_opener(self) -> None:
        """Focus the Edit chip or the Add button that opened the form."""
        slug = next(
            (slug for slug, name in self._id_to_name.items() if name == self._form_opener),
            None,
        )
        selector = "#add-populated, #add-empty" if slug is None else f"#edit-{slug}"
        for target in self.query(selector):
            target.focus()
            return


__all__ = ["S3ConnectionsPanel"]
