"""Smoke test for S3ConnectionsPanel construction."""

from __future__ import annotations

from pathlib import Path

import pytest
from textual.app import App, ComposeResult
from vmx import NULL_DISPATCHER

from aws_tui.infra.config_store import ConfigStore, ConnectionEntry
from aws_tui.infra.connection_resolver import ConnectionResolver
from aws_tui.infra.theme_store import ThemeStore
from aws_tui.ui.widgets.settings.connection_form import (
    ConnectionFormInline,
    ConnectionFormSubmitted,
)
from aws_tui.ui.widgets.settings.s3_connections_panel import S3ConnectionsPanel
from aws_tui.vm.settings.s3_compat_form import S3CompatForm
from aws_tui.vm.settings.s3_connections_vm import S3ConnectionsVM
from tests.helpers import new_hub


def _entry(name: str) -> ConnectionEntry:
    """Minimal s3-compatible ConnectionEntry for test pre-seeding."""
    return ConnectionEntry(
        name=name,
        kind="s3-compatible",
        endpoint_url="http://localhost:9000",
        region="us-east-1",
        credentials="static",
        access_key_id="K",
        secret_access_key="S",
        session_token="TOK",
        force_path_style=True,
        verify_tls=True,
    )


def test_s3_connections_panel_can_be_constructed(tmp_path: Path) -> None:
    hub = new_hub()
    store = ConfigStore(path=tmp_path / "config.toml")
    resolver = ConnectionResolver(config_store=store)
    s3_vm = S3ConnectionsVM(
        resolver=resolver, config_store=store, hub=hub, dispatcher=NULL_DISPATCHER
    )
    s3_vm.construct()
    try:
        panel = S3ConnectionsPanel(vm=s3_vm, hub=hub)
        assert panel.vm is s3_vm
    finally:
        s3_vm.dispose()


class _PanelHost(App[None]):
    def __init__(self, panel: S3ConnectionsPanel) -> None:
        super().__init__()
        self._panel = panel

    def compose(self) -> ComposeResult:
        yield self._panel


@pytest.mark.asyncio
async def test_refresh_rows_safe_post_mount(tmp_path: Path) -> None:
    """Regression: refresh_rows must NOT use compose-phase context
    managers; it must work after the panel is mounted."""
    hub = new_hub()
    store = ConfigStore(path=tmp_path / "config.toml")
    resolver = ConnectionResolver(config_store=store)
    s3_vm = S3ConnectionsVM(
        resolver=resolver, config_store=store, hub=hub, dispatcher=NULL_DISPATCHER
    )
    s3_vm.construct()
    try:
        panel = S3ConnectionsPanel(vm=s3_vm, hub=hub)
        app = _PanelHost(panel)
        async with app.run_test() as pilot:
            await pilot.pause()
            # If this raises IndexError, the regression has returned.
            await panel.refresh_rows()
            await pilot.pause()
    finally:
        s3_vm.dispose()


def _saves_settled(pilot) -> bool:
    """True once no connection save is still running, so a negative assertion is not premature."""
    return not any(
        worker.group == "s3-connections-save" and not worker.is_finished
        for worker in pilot.app.workers
    )


async def _settle_until(predicate, pilot, *, what: str, timeout: float = 30.0) -> None:
    """Wait for ``predicate`` to hold rather than assuming one pause covers it.

    ``S3ConnectionsPanel.on_connection_form_submitted`` awaits
    ``S3ConnectionsVM.add_async`` / ``update_async`` / ``remove_async``, each of
    which hands its persistence step to a worker thread -- the keyring reach and
    the ``config.toml`` OS file lock must not run on the event loop. A single
    ``pilot.pause()`` can therefore return before the handler has resumed past
    the thread round-trip, so an assertion straight after the post reads state
    from before the write. That is load- and platform-dependent: it passed on
    macOS, Linux, Windows py3.11 and Windows py3.13, and failed on Windows
    py3.12 in the same CI run. Reproduced locally by delaying the blocking half
    by 0.4s, which fails the old one-pause form every time.
    """
    import asyncio

    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() >= deadline:
            raise AssertionError(f"timed out after {timeout}s waiting for {what}")
        await pilot.pause(0.01)


@pytest.mark.asyncio
async def test_panel_routes_form_submission_to_vm_add(tmp_path: Path) -> None:
    """When ConnectionFormSubmitted fires with mode='add', the panel
    calls vm.add(entry_from_form(form))."""
    hub = new_hub()
    store = ConfigStore(path=tmp_path / "config.toml")
    resolver = ConnectionResolver(config_store=store)
    s3_vm = S3ConnectionsVM(
        resolver=resolver, config_store=store, hub=hub, dispatcher=NULL_DISPATCHER
    )
    s3_vm.construct()
    panel = S3ConnectionsPanel(vm=s3_vm, hub=hub)

    class _Host(App[None]):
        def __init__(self, w: S3ConnectionsPanel) -> None:
            super().__init__()
            self._w = w

        def compose(self) -> ComposeResult:
            yield self._w

    app = _Host(panel)
    try:
        async with app.run_test() as pilot:
            await pilot.pause()
            form = S3CompatForm(
                name="from-event",
                endpoint_url="http://localhost:9999",
                region="us-east-1",
                access_key_id="K",
                secret_access_key="S",
                session_token="TOKEN",
                force_path_style=True,
                verify_tls=True,
            )
            panel.post_message(ConnectionFormSubmitted(form=form, mode="add", original_name=None))
            await _settle_until(
                lambda: "from-event" in store.load().connections,
                pilot,
                what="the added connection to be persisted",
            )
        # After event handling the row must be persisted.
        entry = store.load().connections["from-event"]
        assert entry.session_token == "TOKEN"
    finally:
        s3_vm.dispose()


@pytest.mark.asyncio
async def test_edit_preserves_hidden_session_token(tmp_path: Path) -> None:
    hub = new_hub()
    store = ConfigStore(path=tmp_path / "config.toml")
    store.add_connection(_entry("sts"))
    resolver = ConnectionResolver(config_store=store)
    s3_vm = S3ConnectionsVM(
        resolver=resolver, config_store=store, hub=hub, dispatcher=NULL_DISPATCHER
    )
    s3_vm.construct()
    panel = S3ConnectionsPanel(vm=s3_vm, hub=hub)
    app = _PanelHost(panel)
    try:
        async with app.run_test() as pilot:
            await pilot.pause()
            form = panel.query_one(ConnectionFormInline)
            panel._on_edit_clicked("sts")
            await _settle_until(
                lambda: form.has_class("-open") and form._form_vm.model.name == "sts",
                pilot,
                what="selected edit credentials loaded",
            )
            submitted = form._form_vm.model
            assert submitted.session_token == "TOK"
            panel.post_message(
                ConnectionFormSubmitted(form=submitted, mode="edit", original_name="sts")
            )
            await _settle_until(
                lambda: store.load().connections["sts"].session_token == "TOK",
                pilot,
                what="the edited connection to be persisted",
            )

        assert store.load().connections["sts"].session_token == "TOK"
    finally:
        s3_vm.dispose()


@pytest.mark.asyncio
async def test_edit_accepts_virtual_hosted_r2_connection(tmp_path: Path) -> None:
    hub = new_hub()
    store = ConfigStore(path=tmp_path / "config.toml")
    store.add_connection(
        ConnectionEntry(
            name="r2-prod",
            kind="s3-compatible",
            endpoint_url="https://account.r2.cloudflarestorage.com",
            region="auto",
            credentials="static",
            access_key_id="R2_ACCESS_KEY",
            secret_access_key="R2_SECRET",
            force_path_style=False,
            verify_tls=True,
        )
    )
    resolver = ConnectionResolver(config_store=store)
    s3_vm = S3ConnectionsVM(
        resolver=resolver, config_store=store, hub=hub, dispatcher=NULL_DISPATCHER
    )
    s3_vm.construct()
    panel = S3ConnectionsPanel(vm=s3_vm, hub=hub)
    try:
        async with _PanelHost(panel).run_test() as pilot:
            await pilot.pause()
            form = panel.query_one(ConnectionFormInline)
            panel._on_edit_clicked("r2-prod")
            await _settle_until(
                lambda: form.has_class("-open") and form._form_vm.model.name == "r2-prod",
                pilot,
                what="R2 edit credentials loaded",
            )

            assert form._form_vm.errors == {}
            assert form._form_vm.can_submit is True
            assert form._form_vm.model.force_path_style is False
    finally:
        s3_vm.dispose()


@pytest.mark.asyncio
async def test_duplicate_name_keeps_form_open_and_surfaces_error(tmp_path: Path) -> None:
    """Regression: when vm.add raises ValueError (duplicate name), the
    panel must keep the form open + mark the name field invalid + show
    a toast (not silently swallow the error)."""
    import asyncio

    from textual.widgets import Input

    add_failed = asyncio.Event()
    hub = new_hub()
    store = ConfigStore(path=tmp_path / "config.toml")
    # Pre-seed a conflict.
    store.add_connection(_entry("dup"))
    resolver = ConnectionResolver(config_store=store)
    s3_vm = S3ConnectionsVM(
        resolver=resolver, config_store=store, hub=hub, dispatcher=NULL_DISPATCHER
    )
    s3_vm.construct()
    original_add = s3_vm.add_async

    async def recording_add(entry):  # type: ignore[no-untyped-def]
        try:
            return await original_add(entry)
        except ValueError:
            add_failed.set()
            raise

    s3_vm.add_async = recording_add  # type: ignore[method-assign]
    panel = S3ConnectionsPanel(vm=s3_vm, hub=hub)
    toasts: list[str] = []
    surface_toast = panel._surface_error_toast

    def recording_toast(message: str, **kwargs: object) -> None:
        toasts.append(message)
        surface_toast(message, **kwargs)  # type: ignore[arg-type]

    panel._surface_error_toast = recording_toast  # type: ignore[method-assign]

    class _Host(App[None]):
        def __init__(self, w: S3ConnectionsPanel) -> None:
            super().__init__()
            self._w = w

        def compose(self) -> ComposeResult:
            yield self._w

    app = _Host(panel)
    try:
        async with app.run_test() as pilot:
            await pilot.pause()
            form_obj = S3CompatForm(
                name="dup",  # duplicate!
                endpoint_url="http://localhost:9999",
                region="us-east-1",
                access_key_id="K",
                secret_access_key="S",
                force_path_style=True,
                verify_tls=True,
            )
            form = panel.query_one(ConnectionFormInline)
            form.open_for_add()
            await pilot.pause()
            form.post_message(
                ConnectionFormSubmitted(form=form_obj, mode="add", original_name=None)
            )
            # The name field is already marked invalid when the form opens empty, so wait for the
            # save itself to fail, then for the worker to finish marking the form.
            await _settle_until(add_failed.is_set, pilot, what="the duplicate add to fail")
            await _settle_until(lambda: _saves_settled(pilot), pilot, what="the save to finish")
            # Form must still be open
            assert form.has_class("-open")
            # The duplicate itself must be reported: the name is marked and the toast names it.
            # (The empty form already marks the name, so the mark alone proves nothing.)
            assert pilot.app.query_one("#form-name", Input).has_class("-invalid")
            assert toasts == ["Connection 'dup' already exists."]
    finally:
        s3_vm.dispose()


@pytest.mark.asyncio
async def test_a_save_finishing_after_edit_opens_leaves_the_edit_form_alone(tmp_path: Path) -> None:
    """A background save closed the form that Edit had reopened while the save was pending.

    The save acted on the single reused form, so its success closed the Edit form and discarded
    the edits. A save now acts on the form only while the form's intent is the one it submitted.
    """
    import asyncio

    from textual.widgets import Input

    release = asyncio.Event()
    hub = new_hub()
    store = ConfigStore(path=tmp_path / "config.toml")
    store.add_connection(_entry("beta"))
    resolver = ConnectionResolver(config_store=store)
    s3_vm = S3ConnectionsVM(
        resolver=resolver, config_store=store, hub=hub, dispatcher=NULL_DISPATCHER
    )
    s3_vm.construct()
    original_add = s3_vm.add_async

    async def gated_add(entry):  # type: ignore[no-untyped-def]
        await release.wait()
        return await original_add(entry)

    s3_vm.add_async = gated_add  # type: ignore[method-assign]
    panel = S3ConnectionsPanel(vm=s3_vm, hub=hub)
    try:
        async with _PanelHost(panel).run_test() as pilot:
            await pilot.pause()
            form = panel.query_one(ConnectionFormInline)
            form.open_for_add()
            await pilot.pause()
            form.post_message(
                ConnectionFormSubmitted(
                    form=S3CompatForm(
                        name="gamma",
                        endpoint_url="http://localhost:9999",
                        region="us-east-1",
                        access_key_id="K",
                        secret_access_key="S",
                        force_path_style=True,
                        verify_tls=True,
                    ),
                    mode="add",
                    original_name=None,
                )
            )
            await pilot.pause()
            # Edit reopens the same form while the add is still waiting on the keychain.
            panel._on_edit_clicked("beta")
            name_input = pilot.app.query_one("#form-name", Input)
            await _settle_until(
                lambda: name_input.value == "beta", pilot, what="the Edit form to load"
            )

            release.set()
            await _settle_until(
                lambda: any(entry.name == "gamma" for entry in store.load().connections.values()),
                pilot,
                what="the pending add to persist",
            )
            await _settle_until(lambda: _saves_settled(pilot), pilot, what="the save to finish")

            assert form.has_class("-open")
            assert name_input.value == "beta"
    finally:
        s3_vm.dispose()


@pytest.mark.asyncio
async def test_unusable_keychain_renders_a_notice_instead_of_killing_the_app(
    tmp_path: Path,
) -> None:
    """Locked credentials leave metadata listable and Edit reports a safe error.

    The resolver still raises instead of silently falling back to another
    credential source. Settings must survive both listing and editing.
    """
    from aws_tui.infra.keychain import InMemoryKeychain

    class _LockedKeychain(InMemoryKeychain):
        def get(self, service: str, key: str) -> str | None:
            del service, key
            raise RuntimeError("keychain locked")

    hub = new_hub()
    store = ConfigStore(path=tmp_path / "config.toml")
    store.add_connection(
        ConnectionEntry(
            name="minio-local",
            kind="s3-compatible",
            endpoint_url="http://localhost:9000",
            credentials="keychain:aws-tui:minio-local",
        )
    )
    resolver = ConnectionResolver(
        config_store=store,
        keychain=_LockedKeychain(),
        aws_config_path=tmp_path / "missing",
        aws_credentials_path=tmp_path / "missing",
    )
    s3_vm = S3ConnectionsVM(
        resolver=resolver, config_store=store, hub=hub, dispatcher=NULL_DISPATCHER
    )
    s3_vm.construct()
    try:
        panel = S3ConnectionsPanel(vm=s3_vm, hub=hub)
        app = _PanelHost(panel)
        async with app.run_test() as pilot:
            await pilot.pause()
            from textual.widgets import Static as _Static

            rendered = " ".join(str(node.render()) for node in app.query(_Static))
            assert "minio-local" in rendered
            assert "S3-compatible connections are unavailable" not in rendered
            panel._on_edit_clicked("minio-local")
            await _settle_until(
                lambda: (
                    "Could not load"
                    in str(panel.query_one("#connection-read-status", _Static).render())
                ),
                pilot,
                what="locked credential error rendered",
            )
            rendered = str(panel.query_one("#connection-read-status", _Static).render())
            assert "keychain" in rendered
            assert "try Edit again" in rendered
            assert len(panel.query(".connection-row")) == 1
        # The resolver itself must still refuse to disguise the failure.
        with pytest.raises(RuntimeError, match="keychain locked"):
            resolver.resolve("minio-local")
    finally:
        s3_vm.dispose()


@pytest.mark.asyncio
async def test_a_pending_keychain_write_does_not_hold_the_message_loop(tmp_path: Path) -> None:
    """The save handler awaited the keychain write, so the panel's loop could not handle anything.

    The write now runs in a worker. A second message posted while the first write is pending is
    handled before that write completes.
    """
    import asyncio
    import threading

    hub = new_hub()
    store = ConfigStore(path=tmp_path / "config.toml")
    resolver = ConnectionResolver(config_store=store)
    s3_vm = S3ConnectionsVM(
        resolver=resolver, config_store=store, hub=hub, dispatcher=NULL_DISPATCHER
    )
    s3_vm.construct()
    panel = S3ConnectionsPanel(vm=s3_vm, hub=hub)
    gate = threading.Event()
    original_add = s3_vm.add_async

    async def held_add(entry):  # type: ignore[no-untyped-def]
        await asyncio.to_thread(gate.wait)
        return await original_add(entry)

    s3_vm.add_async = held_add  # type: ignore[method-assign]
    handled: list[str] = []

    class _Host(App[None]):
        def compose(self) -> ComposeResult:
            yield panel

    app = _Host()
    try:
        async with app.run_test() as pilot:
            await pilot.pause()
            form = S3CompatForm(
                name="held",
                endpoint_url="http://localhost:9999",
                region="us-east-1",
                access_key_id="K",
                secret_access_key="S",
                session_token=None,
                force_path_style=True,
                verify_tls=True,
            )
            panel.post_message(ConnectionFormSubmitted(form=form, mode="add", original_name=None))
            await pilot.pause()
            panel.call_later(handled.append, "handled")
            await _settle_until(
                lambda: handled,
                pilot,
                what="the panel to handle a queued call during the held write",
            )
            assert not gate.is_set()
            gate.set()
            await _settle_until(
                lambda: "held" in store.load().connections,
                pilot,
                what="the held write to finish",
            )
    finally:
        gate.set()
        s3_vm.dispose()


@pytest.mark.asyncio
async def test_a_delete_failure_toast_redacts_the_provider_text(
    tmp_path: Path, monkeypatch
) -> None:
    """The delete toast interpolated the raw exception, and a keychain error can carry a secret."""
    from aws_tui.ui.widgets.settings import s3_connections_panel as panel_module

    store = ConfigStore(path=tmp_path / "config.toml")
    store.add_connection(_entry("doomed"))
    resolver = ConnectionResolver(config_store=store)
    hub = new_hub()
    s3_vm = S3ConnectionsVM(
        resolver=resolver, config_store=store, hub=hub, dispatcher=NULL_DISPATCHER
    )
    s3_vm.construct()

    async def refused(_name: str) -> None:
        raise OSError("keychain refused password=[ab]SECRETTAIL")

    async def confirmed(*_args, **_kwargs) -> bool:
        return True

    s3_vm.remove_async = refused  # type: ignore[method-assign]
    monkeypatch.setattr(panel_module, "ask_with_scratch_confirmation", confirmed)
    panel = S3ConnectionsPanel(vm=s3_vm, hub=hub)
    toasts: list[str] = []
    surface_toast = panel._surface_error_toast

    def recording_toast(message: str, **kwargs: object) -> None:
        toasts.append(message)
        surface_toast(message, **kwargs)  # type: ignore[arg-type]

    panel._surface_error_toast = recording_toast  # type: ignore[method-assign]
    try:
        async with _PanelHost(panel).run_test() as pilot:
            await pilot.pause()
            panel._do_delete("doomed")
            await _settle_until(lambda: bool(toasts), pilot, what="the delete failure toast")

        assert toasts[0].startswith("Could not delete 'doomed': ")
        assert "SECRETTAIL" not in toasts[0]
    finally:
        s3_vm.dispose()


@pytest.mark.asyncio
async def test_a_save_finishing_while_edit_loads_does_not_discard_the_edit(tmp_path: Path) -> None:
    """A save that finished while a newer Edit was still loading bumped the edit generation, so
    the Edit's load found itself stale and opened nothing, and the click did nothing.
    """
    import asyncio

    from textual.widgets import Input

    release_add, release_find = asyncio.Event(), asyncio.Event()
    hub = new_hub()
    store = ConfigStore(path=tmp_path / "config.toml")
    store.add_connection(_entry("beta"))
    resolver = ConnectionResolver(config_store=store)
    s3_vm = S3ConnectionsVM(
        resolver=resolver, config_store=store, hub=hub, dispatcher=NULL_DISPATCHER
    )
    s3_vm.construct()
    original_add = s3_vm.add_async
    original_find = s3_vm.find_by_name_async

    async def gated_add(entry):  # type: ignore[no-untyped-def]
        await release_add.wait()
        return await original_add(entry)

    async def gated_find(name):  # type: ignore[no-untyped-def]
        await release_find.wait()
        return await original_find(name)

    s3_vm.add_async = gated_add  # type: ignore[method-assign]
    s3_vm.find_by_name_async = gated_find  # type: ignore[method-assign]
    panel = S3ConnectionsPanel(vm=s3_vm, hub=hub)
    try:
        async with _PanelHost(panel).run_test() as pilot:
            await pilot.pause()
            form = panel.query_one(ConnectionFormInline)
            form.open_for_add()
            await pilot.pause()
            form.post_message(
                ConnectionFormSubmitted(
                    form=S3CompatForm(
                        name="gamma",
                        endpoint_url="http://localhost:9999",
                        region="us-east-1",
                        access_key_id="K",
                        secret_access_key="S",
                        force_path_style=True,
                        verify_tls=True,
                    ),
                    mode="add",
                    original_name=None,
                )
            )
            await pilot.pause()
            panel._on_edit_clicked("beta")
            await pilot.pause()

            release_add.set()
            await _settle_until(
                lambda: any(entry.name == "gamma" for entry in store.load().connections.values()),
                pilot,
                what="the pending add to persist",
            )
            await _settle_until(lambda: _saves_settled(pilot), pilot, what="the save to finish")
            release_find.set()

            name_input = pilot.app.query_one("#form-name", Input)
            await _settle_until(
                lambda: name_input.value == "beta",
                pilot,
                what="the Edit form to open for beta after the save finished",
            )
            assert form.has_class("-open")
    finally:
        s3_vm.dispose()


@pytest.mark.asyncio
async def test_a_save_failure_toast_redacts_the_provider_text(tmp_path: Path, monkeypatch) -> None:
    """A save that failed with a provider error showed the raw exception in its toast."""
    store = ConfigStore(path=tmp_path / "config.toml")
    resolver = ConnectionResolver(config_store=store)
    hub = new_hub()
    s3_vm = S3ConnectionsVM(
        resolver=resolver, config_store=store, hub=hub, dispatcher=NULL_DISPATCHER
    )
    s3_vm.construct()

    async def refused(_entry) -> None:  # type: ignore[no-untyped-def]
        raise OSError("disk refused password=[ab]SECRETTAIL")

    s3_vm.add_async = refused  # type: ignore[method-assign]
    panel = S3ConnectionsPanel(vm=s3_vm, hub=hub)
    toasts: list[str] = []
    surface_toast = panel._surface_error_toast

    def recording_toast(message: str, **kwargs: object) -> None:
        toasts.append(message)
        surface_toast(message, **kwargs)  # type: ignore[arg-type]

    panel._surface_error_toast = recording_toast  # type: ignore[method-assign]
    try:
        async with _PanelHost(panel).run_test() as pilot:
            await pilot.pause()
            form = panel.query_one(ConnectionFormInline)
            form.open_for_add()
            await pilot.pause()
            form.post_message(
                ConnectionFormSubmitted(
                    form=S3CompatForm(
                        name="fresh",
                        endpoint_url="http://localhost:9999",
                        region="us-east-1",
                        access_key_id="K",
                        secret_access_key="S",
                        force_path_style=True,
                        verify_tls=True,
                    ),
                    mode="add",
                    original_name=None,
                )
            )
            await _settle_until(lambda: bool(toasts), pilot, what="the save failure toast")

        assert toasts[0].startswith("Could not save 'fresh': ")
        assert "SECRETTAIL" not in toasts[0]
    finally:
        s3_vm.dispose()


@pytest.mark.asyncio
async def test_a_delete_during_a_pending_save_does_not_strand_the_save_form(
    tmp_path: Path, monkeypatch
) -> None:
    """Delete advanced the edit generation, which the save read as a newer intent. The form then
    stayed open in its submitting state after the save succeeded: Save was disabled and Cancel did
    nothing, until Add or Edit was clicked.
    """
    import asyncio

    from textual.widgets import Button

    from aws_tui.ui.widgets.settings import s3_connections_panel as panel_module

    release_add = asyncio.Event()
    hub = new_hub()
    store = ConfigStore(path=tmp_path / "config.toml")
    store.add_connection(_entry("beta"))
    resolver = ConnectionResolver(config_store=store)
    s3_vm = S3ConnectionsVM(
        resolver=resolver, config_store=store, hub=hub, dispatcher=NULL_DISPATCHER
    )
    s3_vm.construct()
    original_add = s3_vm.add_async

    async def gated_add(entry):  # type: ignore[no-untyped-def]
        await release_add.wait()
        return await original_add(entry)

    async def declined(*_args, **_kwargs) -> bool:
        return False

    s3_vm.add_async = gated_add  # type: ignore[method-assign]
    monkeypatch.setattr(panel_module, "ask_with_scratch_confirmation", declined)
    panel = S3ConnectionsPanel(vm=s3_vm, hub=hub)
    try:
        async with _PanelHost(panel).run_test() as pilot:
            await pilot.pause()
            form = panel.query_one(ConnectionFormInline)
            form.open_for_add()
            await pilot.pause()
            form.post_message(
                ConnectionFormSubmitted(
                    form=S3CompatForm(
                        name="gamma",
                        endpoint_url="http://localhost:9999",
                        region="us-east-1",
                        access_key_id="K",
                        secret_access_key="S",
                        force_path_style=True,
                        verify_tls=True,
                    ),
                    mode="add",
                    original_name=None,
                )
            )
            await pilot.pause()
            delete_button = panel.query(".row-chip-delete").first()
            assert isinstance(delete_button, Button)
            delete_button.press()
            await pilot.pause()

            release_add.set()
            await _settle_until(
                lambda: any(entry.name == "gamma" for entry in store.load().connections.values()),
                pilot,
                what="the pending add to persist",
            )
            await _settle_until(lambda: _saves_settled(pilot), pilot, what="the save to finish")

            assert not form.has_class("-open")
    finally:
        s3_vm.dispose()


@pytest.mark.asyncio
async def test_settings_names_the_config_key_that_is_wrong(tmp_path: Path) -> None:
    from textual.widgets import Static as _Static

    hub = new_hub()
    store = ConfigStore(path=tmp_path / "config.toml")
    store.path.write_text('[connections.prod]\nkind = "aws"\nprotectd = true\n', encoding="utf-8")
    s3_vm = S3ConnectionsVM(
        resolver=ConnectionResolver(config_store=store),
        config_store=store,
        hub=hub,
        dispatcher=NULL_DISPATCHER,
    )
    s3_vm.construct()
    try:
        app = _PanelHost(S3ConnectionsPanel(vm=s3_vm, hub=hub))
        async with app.run_test() as pilot:
            await pilot.pause()
            rendered = " ".join(str(node.render()) for node in app.query(_Static))
            assert "[connections.prod] has an unknown key 'protectd'" in rendered
    finally:
        s3_vm.dispose()


def _panel_with(tmp_path: Path, *names: str) -> tuple[S3ConnectionsPanel, S3ConnectionsVM]:
    hub = new_hub()
    store = ConfigStore(path=tmp_path / "config.toml")
    for name in names:
        store.add_connection(_entry(name))
    resolver = ConnectionResolver(config_store=store)
    s3_vm = S3ConnectionsVM(
        resolver=resolver, config_store=store, hub=hub, dispatcher=NULL_DISPATCHER
    )
    s3_vm.construct()
    return S3ConnectionsPanel(vm=s3_vm, hub=hub), s3_vm


@pytest.mark.parametrize("closer", ["escape", "cancel"])
@pytest.mark.parametrize("opener", ["edit-0", "add-populated", "add-empty"])
@pytest.mark.asyncio
async def test_closing_the_form_returns_focus_to_the_control_that_opened_it(
    tmp_path: Path, opener: str, closer: str
) -> None:
    """Esc left focus on a hidden form field, and Cancel left focus nowhere.

    The next key then typed into the hidden form, or Tab started from no control.
    An empty list shows its own Add button, ``add-empty``.
    """
    from textual.widgets import Button

    from aws_tui.ui.widgets.modal_button import ModalButton
    from tests.helpers import wait_until

    panel, s3_vm = _panel_with(tmp_path, *(() if opener == "add-empty" else ("alpha",)))
    try:
        async with _PanelHost(panel).run_test() as pilot:
            form = panel.query_one(ConnectionFormInline)
            chip = panel.query_one(f"#{opener}", Button)
            chip.focus()
            await wait_until(lambda: pilot.app.focused is chip, what="focus on the opener")
            await pilot.press("enter")
            await wait_until(
                lambda: (
                    form.has_class("-open")
                    and pilot.app.focused is not None
                    and form in pilot.app.focused.ancestors
                ),
                what="the form to open with focus in it",
            )
            if closer == "cancel":
                cancel = next(
                    b for b in form.query(ModalButton) if b.button_id == "form-cancel-btn"
                )
                cancel.focus()
                await wait_until(lambda: pilot.app.focused is cancel, what="focus on Cancel")
            await pilot.press("enter" if closer == "cancel" else "escape")
            await wait_until(lambda: not form.has_class("-open"), what="the form to close")
            await wait_until(
                lambda: pilot.app.focused is panel.query_one(f"#{opener}", Button),
                what="focus back on the control that opened the form",
            )
    finally:
        s3_vm.dispose()


@pytest.mark.asyncio
async def test_deleting_the_connection_open_in_edit_closes_the_form(
    tmp_path: Path, monkeypatch
) -> None:
    """The Edit form stayed open after its connection was deleted.

    Save then failed with "Could not save 'alpha': 'alpha'".
    """
    from textual.widgets import Button

    from aws_tui.ui.widgets.settings import s3_connections_panel as panel_module
    from tests.helpers import wait_until

    async def confirmed(*_args, **_kwargs) -> bool:
        return True

    monkeypatch.setattr(panel_module, "ask_with_scratch_confirmation", confirmed)
    panel, s3_vm = _panel_with(tmp_path, "alpha", "beta")
    try:
        async with _PanelHost(panel).run_test():
            form = panel.query_one(ConnectionFormInline)
            panel._on_edit_clicked("alpha")
            await wait_until(
                lambda: form.has_class("-open") and form._form_vm.model.name == "alpha",
                what="the Edit form for alpha to open",
            )
            panel.query_one("#delete-0", Button).press()
            await wait_until(
                lambda: [c.name for c in s3_vm.connection_metadata] == ["beta"],
                what="alpha to be deleted",
            )
            await wait_until(lambda: not form.has_class("-open"), what="the Edit form to close")
    finally:
        s3_vm.dispose()


@pytest.mark.asyncio
async def test_deleting_another_connection_leaves_the_edit_form_open(
    tmp_path: Path, monkeypatch
) -> None:
    """Only a delete of the connection being edited closes the Edit form."""
    from textual.widgets import Button

    from aws_tui.ui.widgets.settings import s3_connections_panel as panel_module
    from tests.helpers import wait_until

    async def confirmed(*_args, **_kwargs) -> bool:
        return True

    monkeypatch.setattr(panel_module, "ask_with_scratch_confirmation", confirmed)
    panel, s3_vm = _panel_with(tmp_path, "alpha", "beta")
    try:
        async with _PanelHost(panel).run_test() as pilot:
            form = panel.query_one(ConnectionFormInline)
            panel._on_edit_clicked("alpha")
            await wait_until(
                lambda: form.has_class("-open") and form._form_vm.model.name == "alpha",
                what="the Edit form for alpha to open",
            )
            panel.query_one("#delete-1", Button).press()
            await wait_until(
                lambda: [c.name for c in s3_vm.connection_metadata] == ["alpha"],
                what="beta to be deleted",
            )
            await wait_until(
                lambda: (
                    not any(
                        w.group == "s3-connections-delete" and not w.is_finished
                        for w in pilot.app.workers
                    )
                ),
                what="the delete worker to finish",
            )
            assert form.has_class("-open")
    finally:
        s3_vm.dispose()


@pytest.mark.parametrize(("chip", "glyph"), [("edit-0", "✎"), ("delete-0", "✕")])
@pytest.mark.parametrize("theme", ThemeStore.BUILTIN_NAMES)
@pytest.mark.asyncio
async def test_a_focused_row_chip_still_shows_its_glyph(theme: str, chip: str, glyph: str) -> None:
    """The themes gave a focused chip a tall border, and the chip is one row high.

    The border filled that row, so the focused Edit or Delete chip showed no glyph.
    """
    from textual.widgets import Button

    from tests.helpers import wait_until
    from tests.snapshot.apps.settings_view import SettingsViewPopulatedApp

    app = SettingsViewPopulatedApp(theme=theme)
    async with app.run_test(size=(90, 40)):
        button = app.query_one(f"#{chip}", Button)
        button.focus()
        await wait_until(
            lambda: app.focused is button and button.styles.text_style.reverse,
            what="the focus style on the chip",
        )
        region = button.region
        row = app.screen._compositor.render_strips()[region.y]
        assert glyph in row.crop(region.x, region.x + region.width).text
