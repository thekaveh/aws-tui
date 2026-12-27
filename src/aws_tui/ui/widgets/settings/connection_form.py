"""ConnectionFormInline — inline form for adding / editing an
s3-compatible connection. Lifted from the deleted
``S3CompatFormModal``.

Round-3 directive §9.bis.11: the form's validation state is owned
by :class:`S3ConnectionFormVM` (composes
:class:`vmx.FormVM[S3CompatForm]`), not by a private View-side
helper. The widget consumes the VM's
``has_errors`` / ``errors`` / ``model`` surface and routes
``Input.Changed`` through ``form_vm.set_field`` so the
validators (field presence, name format, endpoint URL format and
region format) live in one place.
The VM's persister is a no-op and its ``submit_command`` is unused:
the parent panel persists the submitted model.
"""

from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal
from urllib.parse import urlsplit

from textual import on
from textual.app import ComposeResult
from textual.containers import Container, Horizontal, Vertical
from textual.css.query import NoMatches
from textual.events import Click
from textual.message import Message as TextualMessage
from textual.widget import Widget
from textual.widgets import Input, Static

from aws_tui.infra.connection_validation import validate_endpoint_url
from aws_tui.ui.widgets.modal_button import ModalButton
from aws_tui.vm.settings.s3_compat_form import S3CompatForm
from aws_tui.vm.settings.s3_connection_form_vm import S3ConnectionFormVM

if TYPE_CHECKING:
    from reactivex.abc import DisposableBase

_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")

# The host and region rules of botocore.utils (is_valid_endpoint_url,
# is_valid_ipv6_endpoint_url and validate_region_name). botocore refuses a client
# for an endpoint or region that breaks them, so every S3 call of a saved
# connection fails. The View layer may not import botocore, so the rules are
# restated here; tests/unit/ui/test_connection_form_inline.py checks them against
# botocore.
_UNSAFE_URL_CHARS = frozenset("\t\r\n")
_HOST_NAME_RE = re.compile(
    r"^((?!-)[A-Z\d-]{1,63}(?<!-)\.)*((?!-)[A-Z\d-]{1,63}(?<!-))$", re.IGNORECASE
)
_IPV6_ZONE_RE = re.compile(r"^(?:[A-Za-z0-9._!~-]|%[0-9A-Fa-f]{2})+$")
_REGION_RE = re.compile(r"^(?![0-9]+$)(?!-)[a-zA-Z0-9-]{,63}(?<!-)$")

_FIELDS: tuple[tuple[str, str, str, bool], ...] = (
    ("name", "Name", "minio-local", False),
    ("endpoint_url", "Endpoint URL", "http://localhost:9000", False),
    ("region", "Region", "us-east-1", False),
    ("access_key_id", "Access key ID", "", False),
    ("secret_access_key", "Secret access key", "", True),
    ("session_token", "Session token", "", True),
)


def _validate_name(form: S3CompatForm) -> str | None:
    """Name must match the connection-id regex (1-32 chars,
    alphanumeric + dash/underscore). Surfaced as a per-field
    validator on :class:`S3ConnectionFormVM`."""
    if not _NAME_RE.match(form.name):
        return "1-32 chars, alphanumeric + dash/underscore only"
    return None


def _validate_endpoint_url(form: S3CompatForm) -> str | None:
    """``endpoint_url`` must be a syntactically valid
    ``http://`` or ``https://`` URL with a non-empty netloc.
    Field-presence is enforced by :class:`S3ConnectionFormVM`'s
    built-in non-empty validators; this validator runs only when the
    field is non-empty (regression: format wins over presence)."""
    if not form.endpoint_url.strip():
        return None  # field-presence validator already flagged it
    error = validate_endpoint_url(form.endpoint_url)
    if error is not None:
        return error.removeprefix("is ")
    if not _sdk_accepts_endpoint_host(form.endpoint_url.strip()):
        return "contains an invalid host name: use letters, digits, hyphens and dots"
    return None


def _sdk_accepts_endpoint_host(url: str) -> bool:
    """Whether botocore accepts the host of ``url``, a URL that already passed
    :func:`validate_endpoint_url`."""
    if _UNSAFE_URL_CHARS.intersection(url):
        return False
    host = urlsplit(url).hostname or ""
    address, _, zone = host.partition("%")
    try:
        ipaddress.IPv6Address(address)
    except ValueError:
        pass
    else:
        return not zone or _IPV6_ZONE_RE.match(zone) is not None
    return 0 < len(host) <= 255 and _HOST_NAME_RE.match(host.removesuffix(".")) is not None


def _validate_region(form: S3CompatForm) -> str | None:
    """``region`` must be a name botocore accepts: letters, digits and
    hyphens, at most 63 characters, not only digits, and no hyphen at
    either end."""
    region = form.region.strip()
    if not region:
        return None  # field-presence validator already flagged it
    if _REGION_RE.fullmatch(region) is None:
        return "must be a region name such as us-east-1"
    return None


async def _noop_persister(_m: S3CompatForm) -> None:
    """The widget's S3ConnectionFormVM persister is a no-op — the
    actual persistence (config-store write + hub publish) is the
    parent panel's job. We only use the VM for its validation
    surface."""
    pass


@dataclass
class _OpenContext:
    mode: Literal["add", "edit"]
    original_name: str | None


class ConnectionFormSubmitted(TextualMessage):
    """Emitted by ``ConnectionFormInline`` when the user clicks Save
    on a valid form."""

    def __init__(
        self,
        *,
        form: S3CompatForm,
        mode: Literal["add", "edit"],
        original_name: str | None,
        control: ConnectionFormInline | None = None,
    ) -> None:
        super().__init__()
        self.form: S3CompatForm = form
        self.mode: Literal["add", "edit"] = mode
        self.original_name: str | None = original_name
        self._control = control

    @property
    def control(self) -> ConnectionFormInline | None:
        """Public sender for owners to scope bubbled submissions to their form."""
        return self._control


class ConnectionFormCancelled(TextualMessage):
    """Emitted by ``ConnectionFormInline`` when the user clicks Cancel
    or presses Esc inside the form."""


class ConnectionFormInline(Widget):
    """Inline form for s3-compatible connections.

    Hidden by default (``display: none``). Call ``open_for_add()`` or
    ``open_for_edit(name, defaults)`` to populate fields and show.

    Click Save → emits :class:`ConnectionFormSubmitted`.  The form does
    **not** close itself; the parent panel calls :meth:`close` only when
    the persistence step succeeds, so that errors can keep the form open.

    Click Cancel or Esc → emits :class:`ConnectionFormCancelled` and
    hides.

    Validation: composes :class:`S3ConnectionFormVM` internally
    (round-3 directive §9.bis.11). The form VM is NOT exposed
    publicly; consumers see the same ``ConnectionFormSubmitted`` /
    ``ConnectionFormCancelled`` message surface as before. Each
    ``Input.Changed`` calls ``form_vm.set_field``; the save button is
    gated on ``form_vm.has_errors``.
    """

    DEFAULT_CSS = """
    ConnectionFormInline {
        display: none;
        height: auto;
        width: 1fr;
    }
    ConnectionFormInline.-open {
        display: block;
    }
    ConnectionFormInline > Container {
        height: auto;
        padding: 1 2;
    }
    ConnectionFormInline .form-title {
        text-style: bold;
        padding: 0 0 1 0;
    }
    ConnectionFormInline .form-label {
        padding: 0 0 0 0;
    }
    ConnectionFormInline .form-fields {
        height: auto;
    }
    ConnectionFormInline .form-footer {
        height: 3;
        align: right middle;
    }
    """

    BINDINGS = [  # noqa: RUF012
        ("escape", "cancel", "Cancel"),
    ]

    def __init__(self, *, submit_label: str = "save") -> None:
        super().__init__()
        self._submit_label = submit_label
        self._ctx: _OpenContext | None = None
        # Form VM: composes VMx FormVM over S3CompatForm. A
        # blank model on construction; reset to actual values via
        # ``set_model`` when the form opens for add/edit. The form
        # is recreated each open so the snapshot/dirty state is
        # fresh — under round-3 the VM owns dirty tracking, and
        # form re-opens are conceptually new edit sessions.
        self._form_vm: S3ConnectionFormVM = self._build_form_vm()
        self._errors_sub: DisposableBase | None = None
        # Re-entrancy guard for _submit — see _submit docstring.
        self._submitting: bool = False
        # The form control that had focus when Save was pressed.
        self._submit_focus: Widget | None = None
        self._intent_revision = 0

    @staticmethod
    def _build_form_vm() -> S3ConnectionFormVM:
        return S3ConnectionFormVM(
            initial=S3CompatForm(
                name="",
                endpoint_url="",
                region="",
                access_key_id="",
                secret_access_key="",
                force_path_style=True,
                verify_tls=True,
            ),
            persister=_noop_persister,
            strict=False,
            validators={
                "name": _validate_name,
                "endpoint_url": _validate_endpoint_url,
                "region": _validate_region,
            },
        )

    def compose(self) -> ComposeResult:
        with Container():
            # ``markup=False`` — open_for_edit() later calls update()
            # with ``f"Edit {name!r}"``. The form regex (_NAME_RE) blocks
            # brackets at SUBMISSION, but ConfigStore loads the existing
            # config.toml without re-applying that regex, so a
            # hand-edited or migrated file can round-trip ``minio[v2]``
            # back into the form. The bracketed name would crash the
            # Rich markup parser when the Edit-mode title updates.
            yield Static(
                "New s3-compatible connection",
                classes="form-title",
                id="form-title",
                markup=False,
            )
            with Vertical(classes="form-fields"):
                for key, label, placeholder, secret in _FIELDS:
                    yield Static(label, classes="form-label")
                    yield Input(
                        value="",
                        placeholder=placeholder,
                        password=secret,
                        id=f"form-{key}",
                    )
                    # The VM computes an exact message per field. Without a
                    # slot to render it, an invalid entry showed only a red
                    # border and a dead Save button — no statement of what was
                    # wrong or how to fix it. `markup=False`: the messages are
                    # plain text but may echo user input.
                    yield Static(
                        "",
                        classes="form-error",
                        id=f"form-error-{key}",
                        markup=False,
                    )
            with Horizontal(classes="form-footer"):
                yield ModalButton("cancel", button_id="form-cancel-btn")
                yield ModalButton(self._submit_label, button_id="form-save-btn", classes="-primary")

    def on_mount(self) -> None:
        self._errors_sub = self._form_vm.on_errors_changed.subscribe(
            on_next=self._on_errors_changed
        )
        for field in self.query(Input):
            self.watch(field, "value", self._advance_intent, init=False)

    def _advance_intent(self) -> None:
        # Reactive changes are synchronous, including input that changes back
        # before queued Input.Changed messages have been processed.
        self._intent_revision += 1

    def on_unmount(self) -> None:
        if self._errors_sub is not None:
            self._errors_sub.dispose()
            self._errors_sub = None
        self._form_vm.dispose()

    # ── Public API ─────────────────────────────────────────────────────────

    @property
    def intent_revision(self) -> int:
        """Changes whenever a form session or newer input supersedes a read."""
        return self._intent_revision

    @property
    def has_errors(self) -> bool:
        """Whether the existing validation model currently rejects submission."""
        return self._form_vm.has_errors

    @property
    def editing_name(self) -> str | None:
        """The connection that the open Edit form changes, or ``None``."""
        ctx = self._ctx
        return ctx.original_name if ctx is not None and ctx.mode == "edit" else None

    def open_for_add(self) -> None:
        """Show the form in Add mode (all fields empty, name unlocked)."""
        self._intent_revision += 1
        self._ctx = _OpenContext(mode="add", original_name=None)
        self._submitting = False
        self.query_one("#form-title", Static).update("New s3-compatible connection")
        # Reset the form VM to a blank model. Use set_model so the
        # snapshot also resets; that way ``is_dirty`` is False on
        # the empty form.
        self._reset_form_vm(
            S3CompatForm(
                name="",
                endpoint_url="",
                region="",
                access_key_id="",
                secret_access_key="",
                force_path_style=True,
                verify_tls=True,
            )
        )
        for key, _, _, _ in _FIELDS:
            inp = self.query_one(f"#form-{key}", Input)
            inp.value = ""
            inp.disabled = False
            inp.remove_class("-invalid")
        # An empty form has required-field errors; apply them now, as open_for_edit does.
        self._apply_error_classes()
        self._refresh_save_button()
        self.add_class("-open")
        # Focus the first field for keyboard convenience -- but only once the
        # class above has actually been applied. `.-open` is what sets
        # `display: block`; until the next refresh this widget is still
        # `display: none`, and `App.set_focus` is a no-op on a widget that
        # cannot take focus. Focusing inline here is therefore dropped silently
        # and the form opens with focus nowhere in it (#276).
        self.call_after_refresh(self.query_one("#form-name", Input).focus)

    def open_for_edit(self, *, name: str, defaults: S3CompatForm) -> None:
        """Show the form in Edit mode (pre-filled, name locked)."""
        self._intent_revision += 1
        self._ctx = _OpenContext(mode="edit", original_name=name)
        self._submitting = False
        self.query_one("#form-title", Static).update(f"Edit {name!r}")
        self._reset_form_vm(defaults)
        for key, _, _, _ in _FIELDS:
            inp = self.query_one(f"#form-{key}", Input)
            default_val = getattr(defaults, key, "")
            inp.value = str(default_val) if default_val is not None else ""
            inp.disabled = key == "name"
            inp.remove_class("-invalid")
        self._refresh_save_button()
        # Apply error markers from any initial validation pass.
        self._apply_error_classes()
        self.add_class("-open")
        # Deferred for the same reason as `open_for_add` above: `.-open` is what
        # makes this focusable, and it is not applied until the next refresh.
        self.call_after_refresh(self.query_one("#form-endpoint_url", Input).focus)

    def close(self) -> None:
        """Hide the form and clear state."""
        self._intent_revision += 1
        self.remove_class("-open")
        self._submitting = False
        self._ctx = None
        self._refresh_save_button()

    def cycle_focus(self, *, reverse: bool = False) -> bool:
        """Cycle within the open form when one of its controls owns focus."""
        if not self.has_class("-open"):
            return False
        focused = self.app.focused
        if focused is None or self not in focused.ancestors_with_self:
            return False
        controls = tuple(
            widget
            for widget in self.walk_children(Widget)
            if isinstance(widget, (Input, ModalButton)) and widget.can_focus and not widget.disabled
        )
        if not controls:
            return False
        try:
            index = controls.index(focused)
        except ValueError:
            index = 0 if reverse else -1
        step = -1 if reverse else 1
        controls[(index + step) % len(controls)].focus()
        return True

    def _reset_form_vm(self, model: S3CompatForm) -> None:
        """Dispose the prior form VM and build a fresh one with
        ``model`` as both the working and snapshot values, then
        re-install validators + the errors subscription.

        Edit locks the name, so the Add name pattern does not apply to it: a
        connection in config.toml can have a name that the pattern refuses.
        """
        if self._errors_sub is not None:
            self._errors_sub.dispose()
            self._errors_sub = None
        self._form_vm.dispose()
        validators = {
            "name": _validate_name,
            "endpoint_url": _validate_endpoint_url,
            "region": _validate_region,
        }
        if self._ctx is not None and self._ctx.mode == "edit":
            del validators["name"]
        self._form_vm = S3ConnectionFormVM(
            initial=model,
            persister=_noop_persister,
            strict=False,
            validators=validators,
        )
        self._errors_sub = self._form_vm.on_errors_changed.subscribe(
            on_next=self._on_errors_changed
        )

    # ── Event handlers ─────────────────────────────────────────────────────

    @on(Input.Changed)
    def _on_input_changed(self, event: Input.Changed) -> None:
        field = event.input.id.removeprefix("form-") if event.input.id else ""
        if field not in {
            "name",
            "endpoint_url",
            "region",
            "access_key_id",
            "secret_access_key",
            "session_token",
        }:
            return
        if event.value != event.input.value:
            return
        # Drive the form VM — re-runs all validators and updates
        # ``errors`` / ``has_errors`` reactively.
        self._form_vm.set_field(field, event.value)
        # Per-field error class still applied directly because the
        # focus event for THIS input may have already fired
        # by the time the errors subscription runs; setting the
        # class here keeps the per-keystroke feedback tight.
        err = self._form_vm.errors.get(field)
        if err is None:
            event.input.remove_class("-invalid")
        else:
            event.input.add_class("-invalid")
        self._refresh_save_button()

    def on_click(self, event: Click) -> None:
        # Walk up from the click target to find the ModalButton (if any).
        # ModalButton is a Static subclass (not Button), so @on(Button.Pressed)
        # won't fire. Use the same walk-up pattern as ConfirmModal.
        node: object | None = event.widget if hasattr(event, "widget") else None
        while node is not None:
            if isinstance(node, ModalButton):
                if node.button_id == "form-cancel-btn":
                    self.action_cancel()
                elif node.button_id == "form-save-btn":
                    self._submit()
                return
            node = getattr(node, "parent", None)

    def action_cancel(self) -> None:
        if self._ctx is None or self._submitting or self.is_disabled:
            return
        self.close()
        self.post_message(ConnectionFormCancelled())

    # ── Internal ───────────────────────────────────────────────────────────

    def _on_errors_changed(self, errors: dict[str, str]) -> None:
        """Subscription callback: paint ``-invalid`` markers on the
        affected inputs whenever the form VM's errors map flips."""
        self._apply_error_classes()
        self._refresh_save_button()

    def _apply_error_classes(self) -> None:
        errors = self._form_vm.errors
        for key, _, _, _ in _FIELDS:
            try:
                inp = self.query_one(f"#form-{key}", Input)
            except NoMatches:
                continue
            if key in errors:
                inp.add_class("-invalid")
            else:
                inp.remove_class("-invalid")
            try:
                message = self.query_one(f"#form-error-{key}", Static)
            except NoMatches:
                continue
            message.update(errors.get(key, ""))
            message.display = key in errors

    def _refresh_save_button(self) -> None:
        save_btn: ModalButton | None = None
        for btn in self.query(ModalButton):
            if btn.button_id == "form-save-btn":
                save_btn = btn
                break
        if save_btn is None:
            return
        # Save follows ``has_errors`` alone, so the form does NOT also
        # require is_dirty. Pristine-but-valid stays enabled,
        # preserving the prior "save always available when all
        # fields valid" semantics the form had pre-round-3.
        save_btn.disabled = self._submitting or self._form_vm.has_errors
        for button in self.query(ModalButton):
            if button.button_id == "form-cancel-btn":
                button.disabled = self._submitting
        for inp in self.query(Input):
            inp.disabled = self._submitting or (
                self._ctx is not None and self._ctx.mode == "edit" and inp.id == "form-name"
            )

    def mark_name_invalid(self) -> None:
        """Add ``-invalid`` to the name Input so the user sees the error.

        Callers should also surface the specific error message (e.g. via
        a toast) — this method only paints the field; it does not show
        the reason.

        Also clears the ``_submitting`` re-entrancy flag so the user
        can correct the name and re-submit. The parent panel signals
        a persistence failure by calling this method instead of
        :meth:`close`, so this is the single seam where the form
        learns "your last submit failed; you can try again".
        """
        name = self.query_one("#form-name", Input)
        name.add_class("-invalid")
        self._submitting = False
        self._refresh_save_button()
        self._refocus_after_failed_submit(name)

    def clear_submitting(self) -> None:
        """Clear the ``_submitting`` re-entrancy flag.

        For failure paths that don't go through :meth:`mark_name_invalid`
        — generic persistence errors (disk full, permission denied)
        where the name itself is fine but the save couldn't complete.
        The parent panel calls this before surfacing the toast so the
        user can edit field values and retry.
        """
        self._submitting = False
        self._refresh_save_button()
        self._refocus_after_failed_submit(None)

    def _refocus_after_failed_submit(self, preferred: Widget | None) -> None:
        """Put focus back in the form after a failed save.

        The save disables every control, so the focused one loses focus and
        Tab does not enter the form again. Deferred: a control enabled again
        takes focus only after the next refresh. Focus that the user moved
        meanwhile, or a reopened or closed form, is left alone.
        """
        revision = self._intent_revision
        candidates = (preferred, self._submit_focus)
        self._submit_focus = None

        def refocus() -> None:
            if (
                revision != self._intent_revision
                or self._submitting
                or not self.has_class("-open")
                or not self.is_attached
                or self.screen is not self.app.screen
                or self.app.focused is not None
            ):
                return
            target = next(
                (
                    widget
                    for widget in candidates
                    if widget is not None and widget.is_attached and widget.focusable
                ),
                None,
            )
            if target is None:
                target = next(
                    (
                        widget
                        for widget in self.walk_children(Widget)
                        if isinstance(widget, (Input, ModalButton)) and widget.focusable
                    ),
                    None,
                )
            if target is not None:
                target.focus()

        self.call_after_refresh(refocus)

    def _submit(self) -> None:
        """Validate fields and post :class:`ConnectionFormSubmitted`.

        The form does **not** close itself here — the parent panel is
        responsible for calling :meth:`close` only when the persistence step
        succeeds.  On a duplicate-name or other persistence error the parent
        keeps the form open and surfaces an appropriate error message.

        Under round-3 the gate is ``self._form_vm.has_errors`` rather
        than a re-run of a private validator function. The Input
        values are pulled into the form VM via ``set_field`` on every
        keystroke, so the VM's ``model`` is always live with the
        latest values; the message carries that model directly.

        Re-entrancy guard: a second click (or Enter / Space repeat)
        between this method posting the message and the panel's
        async handler calling :meth:`close` would queue a SECOND
        ConnectionFormSubmitted. The panel processes them in order,
        so M1 successfully writes the config + closes + refreshes,
        then M2 lands on a now-closed form, the duplicate check
        fires, and the user sees a spurious "already exists" error
        toast for the entry they just successfully created. The
        ``_submitting`` flag short-circuits the second post; the
        panel clears it via :meth:`close` and :meth:`open_for_add`
        / :meth:`open_for_edit` so the next form interaction starts
        fresh.
        """
        if self._ctx is None or self.is_disabled:
            return
        if self._form_vm.has_errors:
            # Defense in depth — the save button should already be
            # disabled, but the form VM's errors map is the canonical
            # gate so we re-check here.
            return
        if self._submitting:
            return
        self._intent_revision += 1
        focused = self.app.focused
        self._submit_focus = (
            focused if focused is not None and self in focused.ancestors_with_self else None
        )
        self._submitting = True
        self._refresh_save_button()
        # Pull the live model from the form VM. set_field has been
        # threading every keystroke into the working model, so it's
        # current — just hand it off. The initial force_path_style
        # and verify_tls values survive untouched because no Input
        # writes to those fields.
        model = self._form_vm.model
        ctx = self._ctx
        self.post_message(
            ConnectionFormSubmitted(
                form=model, mode=ctx.mode, original_name=ctx.original_name, control=self
            )
        )


__all__ = [
    "ConnectionFormCancelled",
    "ConnectionFormInline",
    "ConnectionFormSubmitted",
]
