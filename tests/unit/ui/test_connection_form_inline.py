"""Tests for ConnectionFormInline (formerly S3CompatFormModal validation)."""

from __future__ import annotations

from pathlib import Path

import botocore.utils
import pytest
from botocore.exceptions import InvalidRegionError

from aws_tui.ui.widgets.settings.connection_form import ConnectionFormInline


def _error(field: str, value: str) -> str | None:
    """Validate one field through the form's own view model, as the widget does."""
    form = ConnectionFormInline._build_form_vm()
    form.set_field(field, value)
    return form.errors.get(field)


def test_name_valid_simple() -> None:
    assert _error("name", "minio-local") is None


def test_name_invalid_empty() -> None:
    assert _error("name", "") is not None


def test_name_invalid_chars() -> None:
    assert _error("name", "has space") is not None
    assert _error("name", "with/slash") is not None


def test_name_invalid_too_long() -> None:
    assert _error("name", "x" * 33) is not None


def test_name_valid_max_length() -> None:
    assert _error("name", "x" * 32) is None


def test_endpoint_url_valid() -> None:
    assert _error("endpoint_url", "http://localhost:9000") is None
    assert _error("endpoint_url", "https://minio.internal:443/path") is None


def test_endpoint_url_invalid() -> None:
    assert _error("endpoint_url", "") is not None
    assert _error("endpoint_url", "ftp://wrong") is not None
    assert _error("endpoint_url", "no-scheme") is not None
    assert _error("endpoint_url", "http://") is not None
    assert _error("endpoint_url", "http://localhost:notaport") is not None
    assert _error("endpoint_url", "http://localhost:99999") is not None
    assert _error("endpoint_url", "https://user:pass@example.com") is not None
    assert _error("endpoint_url", "https://example.com?X-Amz-Signature=sig") is not None
    assert _error("endpoint_url", "https://example.com#SECRETFRAG") is not None


@pytest.mark.parametrize(
    "url",
    [
        "http://minio_local:9000",
        "http://-bad.example.com",
        "http://bad-.example.com",
        "http://a..b",
        "http://" + "a" * 64 + ".com",
        "http://" + ".".join(["a" * 63] * 4) + ".com",
        "http://host%20name",
        "http://exa$mple.com",
        "http://exämple.com",
        "http://local\thost:9000",
        "http://[fe80::1%25e$h0]:9000",
    ],
)
def test_endpoint_url_refuses_a_host_botocore_refuses(url: str) -> None:
    """Before, Save kept such an endpoint; every S3 call then failed with "Invalid endpoint"."""
    assert not botocore.utils.is_valid_uri(url)
    assert _error("endpoint_url", url) == (
        "contains an invalid host name: use letters, digits, hyphens and dots"
    )


@pytest.mark.parametrize(
    "url",
    [
        "http://localhost:9000",
        "http://127.0.0.1:9000",
        "http://[::1]:9000",
        "http://[fe80::1%25eth0]:9000",
        "https://MinIO.Internal.:443/path",
        "https://xn--exmple-cua.com",
        "http://" + "a" * 63 + ".com",
        "https://abc123.r2.cloudflarestorage.com",
    ],
)
def test_endpoint_url_keeps_a_host_botocore_accepts(url: str) -> None:
    assert botocore.utils.is_valid_uri(url)
    assert _error("endpoint_url", url) is None


@pytest.mark.parametrize(
    "region", ["us east 1", "us_east_1", "eu-west-1/", "-x", "x-", "12345", "a" * 64]
)
def test_region_refuses_a_name_botocore_refuses(region: str) -> None:
    """Before, Save kept such a region; every S3 call then failed with InvalidRegionError."""
    with pytest.raises(InvalidRegionError):
        botocore.utils.validate_region_name(region)
    assert _error("region", region) == "must be a region name such as us-east-1"


@pytest.mark.parametrize("region", ["us-east-1", "auto", "garage", "US-EAST-1", "a" * 63])
def test_region_keeps_a_name_botocore_accepts(region: str) -> None:
    botocore.utils.validate_region_name(region)
    assert _error("region", region) is None


@pytest.mark.parametrize("field", ["region", "access_key_id", "secret_access_key"])
def test_required_field_rejects_empty(field: str) -> None:
    assert _error(field, "") is not None
    assert _error(field, "   ") is not None


@pytest.mark.parametrize("field", ["region", "access_key_id", "secret_access_key"])
def test_required_field_accepts_nonempty(field: str) -> None:
    assert _error(field, "valid") is None


@pytest.mark.parametrize("value", ["", "   ", "SESSION"])
def test_session_token_is_optional(value: str) -> None:
    assert _error("session_token", value) is None


def test_construction_smoke() -> None:
    """Sanity-check that the widget instantiates without an app context."""

    from aws_tui.ui.widgets.settings.connection_form import ConnectionFormInline

    widget = ConnectionFormInline()
    assert widget is not None


@pytest.mark.asyncio
async def test_submit_does_not_close_form_so_parent_can_keep_open_on_error(
    tmp_path: Path,
) -> None:
    """Regression: _submit must NOT call close() — the parent panel
    decides whether to close based on whether the persistence step
    succeeded. If the form closes itself on submit and the parent's
    vm.add raises ValueError on a duplicate name, the user sees
    silence: the form disappeared with no error."""

    from textual.app import App, ComposeResult
    from textual.widgets import Input

    from aws_tui.ui.widgets.settings.connection_form import (
        ConnectionFormInline,
        ConnectionFormSubmitted,
    )

    submissions: list[ConnectionFormSubmitted] = []

    class _Host(App[None]):
        def __init__(self, w: ConnectionFormInline) -> None:
            super().__init__()
            self._w = w

        def compose(self) -> ComposeResult:
            yield self._w

        def on_connection_form_submitted(self, event: ConnectionFormSubmitted) -> None:
            submissions.append(event)

    form = ConnectionFormInline()
    app = _Host(form)
    async with app.run_test() as pilot:
        await pilot.pause()
        form.open_for_add()
        await pilot.pause()
        pilot.app.query_one("#form-name", Input).value = "x"
        pilot.app.query_one("#form-endpoint_url", Input).value = "http://localhost:9000"
        pilot.app.query_one("#form-region", Input).value = "us-east-1"
        pilot.app.query_one("#form-access_key_id", Input).value = "K"
        pilot.app.query_one("#form-secret_access_key", Input).value = "S"
        pilot.app.query_one("#form-session_token", Input).value = "TOKEN"
        await pilot.pause()
        form._submit()
        await pilot.pause()

    # Submission fired
    assert len(submissions) == 1
    assert submissions[0].form.session_token == "TOKEN"
    assert submissions[0].control is form
    # CRITICAL: form must NOT have closed itself
    assert form.has_class("-open"), (
        "ConnectionFormInline._submit() closed the form — parent can no "
        "longer keep it open on duplicate-name / persistence errors"
    )


@pytest.mark.asyncio
async def test_public_caption_errors_pending_controls_and_edit_name_lock() -> None:

    from textual.app import App, ComposeResult
    from textual.widgets import Input

    from aws_tui.ui.widgets.modal_button import ModalButton
    from aws_tui.ui.widgets.settings.connection_form import ConnectionFormInline
    from aws_tui.vm.settings.s3_compat_form import S3CompatForm

    form = ConnectionFormInline(submit_label="Save and open")

    class Host(App[None]):
        def compose(self) -> ComposeResult:
            yield form

    async with Host().run_test() as pilot:
        form.open_for_add()
        await pilot.pause()
        assert form.has_errors
        save = next(b for b in form.query(ModalButton) if b.button_id == "form-save-btn")
        assert str(save.render()) == "Save and open"
        defaults = S3CompatForm(
            name="local",
            endpoint_url="http://localhost:9000",
            region="us-east-1",
            access_key_id="K",
            secret_access_key="S",
            force_path_style=True,
            verify_tls=True,
        )
        form.open_for_edit(name="local", defaults=defaults)
        await pilot.pause()
        assert not form.has_errors
        save.focus()
        await pilot.press("enter")
        assert all(i.disabled for i in form.query(Input))
        assert all(b.disabled for b in form.query(ModalButton))
        form.clear_submitting()
        assert form.query_one("#form-name", Input).disabled
        assert not form.query_one("#form-region", Input).disabled
        assert not save.disabled
        save.focus()
        await pilot.press("enter")
        form.mark_name_invalid()
        assert form.query_one("#form-name", Input).disabled
        assert form.query_one("#form-name", Input).has_class("-invalid")
        assert not form.query_one("#form-region", Input).disabled
        assert not save.disabled
        save.focus()
        await pilot.press("enter")
        form.close()
        assert not form.query_one("#form-name", Input).disabled
        assert not form.query_one("#form-region", Input).disabled


@pytest.mark.asyncio
async def test_settings_default_caption_remains_save() -> None:

    from textual.app import App, ComposeResult

    from aws_tui.ui.widgets.modal_button import ModalButton
    from aws_tui.ui.widgets.settings.connection_form import ConnectionFormInline

    form = ConnectionFormInline()

    class Host(App[None]):
        def compose(self) -> ComposeResult:
            yield form

    async with Host().run_test() as pilot:
        await pilot.pause()
        assert (
            str(next(b for b in form.query(ModalButton) if b.button_id == "form-save-btn").render())
            == "save"
        )


def test_submitted_legacy_constructor_preserves_model_without_control() -> None:
    from aws_tui.ui.widgets.settings.connection_form import ConnectionFormSubmitted
    from aws_tui.vm.settings.s3_compat_form import S3CompatForm

    model = S3CompatForm(
        name="local",
        endpoint_url="http://localhost:9000",
        region="us-east-1",
        access_key_id="KEY",
        secret_access_key="SECRET",
    )
    event = ConnectionFormSubmitted(form=model, mode="add", original_name=None)
    assert event.control is None
    assert event.form is model
    assert event.mode == "add"
    assert event.original_name is None


@pytest.mark.asyncio
async def test_add_form_shows_its_required_field_errors_when_opened() -> None:
    """Opening an empty Add form left Save disabled with no visible error or mark.

    open_for_add reset the inputs but never applied the form's errors, so the
    error slots stayed empty. open_for_edit applied them; the Add path now does too.
    """
    from textual.app import App, ComposeResult
    from textual.widgets import Input, Static

    from aws_tui.ui.widgets.settings.connection_form import ConnectionFormInline

    form = ConnectionFormInline(submit_label="Save")

    class Host(App[None]):
        def compose(self) -> ComposeResult:
            yield form

    async with Host().run_test() as pilot:
        form.open_for_add()
        await pilot.pause()
        assert form.has_errors
        assert form.query_one("#form-name", Input).has_class("-invalid")
        assert form.query_one("#form-error-name", Static).display
        assert str(form.query_one("#form-error-name", Static).render()) != ""


async def _submit_from_save(form: ConnectionFormInline, pilot: object) -> object:
    """Fill a valid Add form, press Enter on Save and wait for the disabled-save state.

    The host app must avoid two effects that the real app does not have here. Textual's own
    start-up focus also lands on the name field, so the first wait can pass before the form's
    deferred focus runs, and that focus then takes Save's focus away: set ``AUTO_FOCUS = None``.
    Enter on a ModalButton posts a Click at (0, 0), which Textual also delivers to the widget in
    that corner, so a form there gets a second Save: put a header above the form.
    """
    from textual.widgets import Input

    from aws_tui.ui.widgets.modal_button import ModalButton
    from tests.helpers import wait_until

    assert form.app.AUTO_FOCUS is None, "the host's auto focus races the form's own first focus"
    form.open_for_add()
    await wait_until(lambda: form.app.focused is not None, what="the form's first field focus")
    for key, value in {
        "name": "local",
        "endpoint_url": "http://localhost:9000",
        "region": "us-east-1",
        "access_key_id": "K",
        "secret_access_key": "S",
    }.items():
        form.query_one(f"#form-{key}", Input).value = value
    save = next(b for b in form.query(ModalButton) if b.button_id == "form-save-btn")
    await wait_until(lambda: not save.disabled, what="Save enabled for a valid form")
    save.focus()
    await wait_until(lambda: form.app.focused is save, what="focus on Save")
    await pilot.press("enter")  # type: ignore[attr-defined]
    await wait_until(lambda: form.app.focused is None, what="focus dropped by the disabled Save")
    return save


@pytest.mark.asyncio
async def test_a_refused_name_returns_focus_to_the_name_field() -> None:
    """After a duplicate-name Save, focus stayed nowhere and Tab never re-entered the form."""
    from textual.app import App, ComposeResult
    from textual.widgets import Input, Static

    from tests.helpers import wait_until

    form = ConnectionFormInline(submit_label="Save")

    class Host(App[None]):
        AUTO_FOCUS = None  # see _submit_from_save

        def compose(self) -> ComposeResult:
            yield Static("header")
            yield form

    async with Host().run_test() as pilot:
        await _submit_from_save(form, pilot)
        form.mark_name_invalid()
        name = form.query_one("#form-name", Input)
        await wait_until(lambda: pilot.app.focused is name, what="focus back on the name field")


@pytest.mark.asyncio
async def test_a_failed_save_returns_focus_to_the_save_button() -> None:
    """After a failed Save, focus stayed nowhere and Tab never re-entered the form."""
    from textual.app import App, ComposeResult
    from textual.widgets import Static

    from tests.helpers import wait_until

    form = ConnectionFormInline(submit_label="Save")

    class Host(App[None]):
        AUTO_FOCUS = None  # see _submit_from_save

        def compose(self) -> ComposeResult:
            yield Static("header")
            yield form

    async with Host().run_test() as pilot:
        save = await _submit_from_save(form, pilot)
        form.clear_submitting()
        await wait_until(lambda: pilot.app.focused is save, what="focus back on Save")


@pytest.mark.asyncio
async def test_edit_saves_a_connection_whose_locked_name_breaks_the_add_pattern() -> None:
    """Edit locks the name, but still validated it against the Add pattern.

    A connection named in config.toml with a space or a dot had a disabled Save
    in Edit, so the user could never save a change to it.
    """
    from textual.app import App, ComposeResult
    from textual.widgets import Input

    from aws_tui.ui.widgets.modal_button import ModalButton
    from aws_tui.ui.widgets.settings.connection_form import ConnectionFormSubmitted
    from aws_tui.vm.settings.s3_compat_form import S3CompatForm
    from tests.helpers import wait_until

    submissions: list[ConnectionFormSubmitted] = []
    form = ConnectionFormInline(submit_label="Save")

    class Host(App[None]):
        def compose(self) -> ComposeResult:
            yield form

        def on_connection_form_submitted(self, event: ConnectionFormSubmitted) -> None:
            submissions.append(event)

    async with Host().run_test() as pilot:
        defaults = S3CompatForm(
            name="my minio",
            endpoint_url="http://localhost:9000",
            region="us-east-1",
            access_key_id="K",
            secret_access_key="S",
            force_path_style=True,
            verify_tls=True,
        )
        form.open_for_edit(name="my minio", defaults=defaults)
        save = next(b for b in form.query(ModalButton) if b.button_id == "form-save-btn")
        endpoint = form.query_one("#form-endpoint_url", Input)
        await wait_until(lambda: pilot.app.focused is endpoint, what="the Edit form's first focus")
        assert not form.has_errors
        assert not save.disabled
        save.focus()
        await wait_until(lambda: pilot.app.focused is save, what="focus on Save")
        await pilot.press("enter")
        await wait_until(lambda: len(submissions) == 1, what="the Edit form to submit")
        assert submissions[0].form.name == "my minio"
