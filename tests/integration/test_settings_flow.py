"""In-process integration tests for the nav-routed Settings flow."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import threading
from pathlib import Path

import pytest

from aws_tui.app import _RETRY_CREDENTIALS_HINT, AwsTuiApp
from aws_tui.composition import build_app_context
from aws_tui.infra.aws_session import TokenState
from aws_tui.infra.config_store import ConfigStore
from aws_tui.infra.keychain import InMemoryKeychain, app_keychain_service
from aws_tui.ui.widgets.confirm_modal import ConfirmModal
from tests.helpers import (
    DEFAULT_DRAIN_TIMEOUT_SECONDS,
    EVENT_TIMEOUT_SECONDS,
    drain_workers,
    wait_until,
)

_MINIO_LOCAL_TOML = (
    "[connections.minio-local]\n"
    'kind = "s3-compatible"\n'
    'endpoint_url = "http://127.0.0.1:1"\n'  # unreachable on purpose
    'region = "us-east-1"\n'
    'credentials = "static"\n'
    'access_key_id = "AKIATEST"\n'
    'secret_access_key = "SECRETTEST"\n'
    "force_path_style = true\n"
    "verify_tls = false\n"
)


def _prep(tmp_path: Path, toml_text: str = "") -> Path:
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "config.toml").write_text(toml_text)
    return config_dir


async def _await_boot(pilot: object, app: object) -> None:
    """Wait for the initial-mount worker to clear ``_boot_in_flight``.

    Tests previously relied on a single ``pilot.pause()`` because
    ``on_mount`` did the initial mount synchronously — it awaited
    ``switch_service`` inline, which awaited ``PaneVM.setup`` →
    ``S3FS.list`` → boto3 connection-refused (7-15s wall-clock on
    the unreachable ``127.0.0.1:1`` test endpoint). Slow tests but
    deterministic.

    The mount now runs in a worker spawned by ``on_mount`` so the
    chrome paints immediately, but a single ``pilot.pause()`` no
    longer reaches the post-mount state. We wait for the
    ``content-mount`` group of workers to drain instead.

    Then we dismiss boot-chain narration and configuration-risk toasts —
    they dock right and would cover Settings-panel click targets the test
    then exercises. Their contents have dedicated assertions elsewhere in
    this module; interaction tests operate after startup notices are cleared.
    """
    await drain_workers(app)
    await pilot.pause()  # type: ignore[attr-defined]
    stack = app.app_ctx.root_vm.chrome.toast_stack  # type: ignore[attr-defined]
    for toast in tuple(stack.toasts):
        tid = toast.model.id
        if (
            tid.startswith("boot-")
            or tid.startswith("initial-fallback-")
            or tid.startswith("config-")
        ):
            stack.dismiss(tid)
    await pilot.pause()  # type: ignore[attr-defined]


async def _await_fallback_panes(app: AwsTuiApp) -> None:
    """Wait until both panes of the mounted DualPane have listed and painted.

    The boot chain ends by mounting a DualPane whose pane VMs list in the content
    host's setup task. That task is not a Textual worker, so ``drain_workers`` does
    not cover it, and each pane paints its rows from a later refresh. A failed or
    empty listing also settles the wait, so the caller's assertions, not this
    wait, report what the panes show.
    """
    from aws_tui.ui.widgets.pane import EntryRow, Pane
    from aws_tui.vm.file_manager.pane_vm import PaneState

    setup_task = app.app_ctx.root_vm.content_host._setup_task
    if setup_task is not None and not setup_task.done():
        await setup_task

    def pane_settled(pane: Pane) -> bool:
        vm = pane.vm
        if vm.state is PaneState.IDLE:
            return bool(vm.entries) and len(pane.query(EntryRow)) > 0
        return vm.state is not PaneState.LOADING

    await wait_until(
        lambda: len(app.query(Pane)) == 2 and all(pane_settled(pane) for pane in app.query(Pane)),
        what="both panes listed their folders and painted the rows",
    )


async def _await_content_mount(app: AwsTuiApp, expected_id: str) -> None:
    await drain_workers(app)
    setup_task = app.app_ctx.root_vm.content_host._setup_task
    if setup_task is not None and not setup_task.done():
        await setup_task
    await wait_until(
        lambda: app.app_ctx.root_vm.content_host.current_id == expected_id,
        what=f"the content host mounted {expected_id!r}",
    )


def _dispose(ctx: object) -> None:
    """Standard teardown — mirrors the pattern in build_app_context order."""
    for attr in [
        "s3_connections_vm",
        "transfers_vm",
        "confirm_vm",
        "quick_look_vm",
        "command_palette_vm",
    ]:
        v = getattr(ctx, attr, None)
        if v is not None and hasattr(v, "dispose"):
            with contextlib.suppress(Exception):
                v.dispose()
    root = getattr(ctx, "root_vm", None)
    if root is not None and hasattr(root, "dispose"):
        with contextlib.suppress(Exception):
            root.dispose()
    log_sink = getattr(ctx, "log_sink", None)
    if log_sink is not None and hasattr(log_sink, "close"):
        with contextlib.suppress(Exception):
            log_sink.close()


def _toml_connections(path: Path) -> dict[str, object] | None:
    """Connections from ``config.toml``, or ``None`` if the read raced the writer.

    The settings path writes ``config.toml`` from a worker thread and replaces it
    atomically. On Windows, opening a file while it is being replaced raises
    ``PermissionError`` rather than returning either version, so a poll that reads
    it can fail on the race instead of on the outcome. That is #274, and it is why
    all three windows-latest legs failed here as
    ``PermissionError: [Errno 13] Permission denied: 'C:\\Users...'`` or as the
    30s wait timing out.

    ``None`` means "no information yet", which is deliberately distinct from an
    empty mapping: the delete path asserts a name is *absent*, and treating a
    failed read as an empty file would satisfy that assertion for the wrong
    reason. Both callers therefore require a successful read first.
    """
    try:
        return dict(ConfigStore(path=path).load().connections)
    except OSError:
        return None


@pytest.mark.asyncio
async def test_toggle_settings_s3_settings_does_not_crash(tmp_path: Path) -> None:
    """Regression: clicking Settings → S3 → Settings used to crash with
    ``StatusTransitionError('Cannot construct from state Disposed.')``.

    Root cause: ``ctx.settings_vm`` was a singleton; ``ContentHostVM``
    calls ``vm.dispose()`` on swap-out and ``vm.construct()`` on
    swap-in, so the second Settings click tried to re-construct an
    already-Disposed VM. Fix: build a fresh ``SettingsVM`` per mount.
    """
    config_dir = _prep(tmp_path)
    ctx = build_app_context(
        config_dir=config_dir,
        cache_dir=tmp_path / "cache",
        demo=True,
    )
    app = AwsTuiApp(ctx)
    try:
        async with app.run_test() as pilot:
            await _await_boot(pilot, app)
            menu = ctx.root_vm.services_menu
            # 1st: settings
            menu.switch_service_command.execute("settings")
            await _await_content_mount(app, "settings")
            # 2nd: back to s3
            menu.switch_service_command.execute("s3")
            await _await_content_mount(app, "s3")
            # 3rd: settings again — this was the crash path.
            menu.switch_service_command.execute("settings")
            await _await_content_mount(app, "settings")

            from aws_tui.vm.settings.settings_vm import SettingsVM

            assert isinstance(ctx.root_vm.content_host.current, SettingsVM), (
                "Settings VM should be re-mounted; if the singleton was reused "
                "it would have been Disposed after the s3 swap and the second "
                "Settings switch would have crashed in ContentHostVM.set_content "
                "while calling vm.construct()."
            )
    finally:
        _dispose(ctx)


@pytest.mark.asyncio
async def test_startup_warns_for_plaintext_static_credentials_and_disabled_tls(
    tmp_path: Path,
) -> None:
    """Config-risk toasts must match the docs/security promises."""
    config_dir = _prep(
        tmp_path,
        "[connections.minio-local]\n"
        'kind = "s3-compatible"\n'
        'endpoint_url = "http://127.0.0.1:9000"\n'
        'region = "us-east-1"\n'
        'credentials = "static"\n'
        'access_key_id = "AKIATEST"\n'
        'secret_access_key = "SECRETTEST"\n'
        "verify_tls = false\n",
    )
    ctx = build_app_context(config_dir=config_dir, cache_dir=tmp_path / "cache")
    ctx.connection_resolver.list = lambda **_: []  # type: ignore[assignment,method-assign]
    app = AwsTuiApp(ctx)
    try:
        async with app.run_test() as pilot:
            await pilot.pause()

            toasts = {
                toast.model.id: toast.model for toast in ctx.root_vm.chrome.toast_stack.toasts
            }
            assert "config-static-credentials" in toasts
            assert "config-verify-tls-disabled" in toasts
            assert "minio-local" in toasts["config-static-credentials"].text
            assert "minio-local" in toasts["config-verify-tls-disabled"].text
    finally:
        _dispose(ctx)


@pytest.mark.asyncio
async def test_demo_mode_suppresses_config_risk_toasts(tmp_path: Path) -> None:
    """Demo mode must not warn on or mutate a user-style config file."""
    config_dir = _prep(
        tmp_path,
        "[connections.minio-local]\n"
        'kind = "s3-compatible"\n'
        'endpoint_url = "http://127.0.0.1:9000"\n'
        'region = "us-east-1"\n'
        'credentials = "static"\n'
        'access_key_id = "AKIATEST"\n'
        'secret_access_key = "SECRETTEST"\n'
        "verify_tls = false\n",
    )
    ctx = build_app_context(
        config_dir=config_dir,
        cache_dir=tmp_path / "cache",
        demo=True,
    )
    app = AwsTuiApp(ctx)
    try:
        async with app.run_test() as pilot:
            await pilot.pause()

            ids = {toast.model.id for toast in ctx.root_vm.chrome.toast_stack.toasts}
            assert "config-static-credentials" not in ids
            assert "config-verify-tls-disabled" not in ids
    finally:
        _dispose(ctx)


@pytest.mark.asyncio
async def test_comma_selects_settings_and_swaps_main_area(tmp_path: Path) -> None:
    """Press comma → SettingsView becomes the ContentHost's current content."""
    config_dir = _prep(tmp_path)
    ctx = build_app_context(config_dir=config_dir, cache_dir=tmp_path / "cache")
    app = AwsTuiApp(ctx)
    try:
        async with app.run_test() as pilot:
            await _await_boot(pilot, app)
            await pilot.press("comma")
            await wait_until(
                lambda: (
                    ctx.root_vm.services_menu.selected_id == "settings"
                    and ctx.root_vm.content_host.current_id == "settings"
                    and bool(app.query("SettingsView"))
                ),
                what="Settings navigation and content view to mount",
            )
            # NavMenuVM should now have settings selected.
            # ctx.root_vm.services_menu is the canonical accessor (NavMenuVM).
            assert ctx.root_vm.services_menu.selected_id == "settings"
            # ContentHost's current VM should be the SettingsVM.
            from aws_tui.vm.settings.settings_vm import SettingsVM

            assert isinstance(ctx.root_vm.content_host.current, SettingsVM)
    finally:
        _dispose(ctx)


@pytest.mark.asyncio
async def test_add_inline_form_persists_to_toml(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Open Settings → expand inline form → fill + Save → TOML round-trip."""
    config_dir = _prep(tmp_path)
    keychain = InMemoryKeychain()
    monkeypatch.setattr("aws_tui.composition.Keyring", lambda: keychain)
    ctx = build_app_context(config_dir=config_dir, cache_dir=tmp_path / "cache")
    app = AwsTuiApp(ctx)
    try:
        async with app.run_test() as pilot:
            await _await_boot(pilot, app)
            await pilot.press("comma")
            await pilot.pause()

            # The inline form widget should be mounted (hidden) within
            # the SettingsView's Connections panel. Open it.
            from aws_tui.ui.widgets.settings.connection_form import (
                ConnectionFormInline,
                ConnectionFormSubmitted,
            )
            from aws_tui.vm.settings.s3_compat_form import S3CompatForm

            form = pilot.app.query_one(ConnectionFormInline)
            form.open_for_add()
            await pilot.pause()

            # Fill programmatically (pilot.press char-by-char is flaky
            # under the textual test harness for Input widgets).
            from textual.widgets import Input

            pilot.app.query_one("#form-name", Input).value = "minio-test"
            pilot.app.query_one("#form-endpoint_url", Input).value = "http://localhost:9000"
            pilot.app.query_one("#form-region", Input).value = "us-east-1"
            pilot.app.query_one("#form-access_key_id", Input).value = "AKIATEST"
            pilot.app.query_one("#form-secret_access_key", Input).value = "SECRETTEST"
            pilot.app.query_one("#form-session_token", Input).value = "SESSIONTEST"
            await pilot.pause()

            # Post the submission event the form would emit on Save click.
            form_obj = S3CompatForm(
                name="minio-test",
                endpoint_url="http://localhost:9000",
                region="us-east-1",
                access_key_id="AKIATEST",
                secret_access_key="SECRETTEST",
                session_token="SESSIONTEST",
                force_path_style=True,
                verify_tls=True,
            )
            assert form.has_class("-open")
            form.post_message(
                ConnectionFormSubmitted(form=form_obj, mode="add", original_name=None)
            )
            # The async message handler closes the form only after persistence
            # succeeds. It uses an AnyIO thread, not a Textual worker, so
            # drain_workers cannot await it. Polling config.toml here can hold
            # a read handle across the writer's atomic replace on Windows.
            await wait_until(
                lambda: not form.has_class("-open"),
                what="the connection form to close after successful persistence",
                timeout=DEFAULT_DRAIN_TIMEOUT_SECONDS,
            )
    finally:
        _dispose(ctx)

    cfg = ConfigStore(path=config_dir / "config.toml").load()
    assert "minio-test" in cfg.connections
    entry = cfg.connections["minio-test"]
    assert entry.endpoint_url == "http://localhost:9000"
    assert entry.credentials == f"keychain:{app_keychain_service('minio-test')}"
    assert entry.access_key_id is None
    assert entry.secret_access_key is None
    assert entry.session_token is None
    persisted = (config_dir / "config.toml").read_text(encoding="utf-8")
    assert "AKIATEST" not in persisted
    assert "SECRETTEST" not in persisted
    assert "SESSIONTEST" not in persisted

    from aws_tui.infra.connection_resolver import ConnectionResolver

    resolved = ConnectionResolver(
        config_store=ConfigStore(path=config_dir / "config.toml"),
        keychain=keychain,
    ).resolve("minio-test")
    assert resolved.access_key_id == "AKIATEST"
    assert resolved.secret_access_key == "SECRETTEST"
    assert resolved.session_token == "SESSIONTEST"


@pytest.mark.asyncio
async def test_open_connection_form_owns_tab_traversal(
    tmp_path: Path,
) -> None:
    """App-priority Tab remains inside the visible Settings form."""
    config_dir = _prep(tmp_path)
    ctx = build_app_context(config_dir=config_dir, cache_dir=tmp_path / "cache")
    app = AwsTuiApp(ctx)
    try:
        async with app.run_test() as pilot:
            await _await_boot(pilot, app)
            await pilot.press("comma")
            await pilot.pause()

            from textual.widgets import Input

            from aws_tui.ui.widgets.modal_button import ModalButton
            from aws_tui.ui.widgets.settings.connection_form import ConnectionFormInline

            form = app.query_one(ConnectionFormInline)
            form.open_for_add()
            values = {
                "form-name": "minio-test",
                "form-endpoint_url": "http://localhost:9000",
                "form-region": "us-east-1",
                "form-access_key_id": "AKIATEST",
                "form-secret_access_key": "SECRETTEST",
                "form-session_token": "",
            }
            for widget_id, value in values.items():
                app.query_one(f"#{widget_id}", Input).value = value
            await pilot.pause()

            # This test asserts the Tab *order* through the form, which only
            # means anything from a known starting point. `open_for_add()`
            # lands focus on the first field through a deferred refresh, so a
            # single pause can leave focus still on the rail's add button --
            # the traversal then reads one slot off and the first assertion
            # fails comparing _AddButton to an Input, as seen on
            # windows-latest. Establish the starting slot before stepping.
            #
            # A bounded count of `pilot.pause()` calls is NOT sufficient here,
            # and a 50-round version of exactly that still failed one run in six
            # on windows-latest/py3.11 (#235 stress harness). A pause yields one
            # scheduler cycle; it does not advance the clock, so fifty of them
            # can retire in microseconds while the deferred focus is waiting on
            # real time. `wait_until` polls against a wall-clock deadline, which
            # is the thing this actually needs.
            first_field = app.query_one("#form-name", Input)
            await wait_until(
                lambda: app.focused is first_field,
                what="the connection form took focus on open",
            )

            expected_ids = (
                "form-endpoint_url",
                "form-region",
                "form-access_key_id",
                "form-secret_access_key",
                "form-session_token",
            )
            for expected_id in expected_ids:
                await pilot.press("tab")
                assert app.focused is app.query_one(f"#{expected_id}", Input)

            await pilot.press("tab")
            assert isinstance(app.focused, ModalButton)
            assert app.focused.button_id == "form-cancel-btn"
            await pilot.press("tab")
            assert isinstance(app.focused, ModalButton)
            assert app.focused.button_id == "form-save-btn"
            await pilot.press("tab")
            assert app.focused is app.query_one("#form-name", Input)
            await pilot.press("shift+tab")
            assert isinstance(app.focused, ModalButton)
            assert app.focused.button_id == "form-save-btn"
    finally:
        _dispose(ctx)


@pytest.mark.asyncio
async def test_settings_add_and_inline_form_are_keyboard_accessible(tmp_path: Path) -> None:
    config_dir = _prep(tmp_path)
    ctx = build_app_context(config_dir=config_dir, cache_dir=tmp_path / "cache")
    app = AwsTuiApp(ctx)
    try:
        async with app.run_test() as pilot:
            await _await_boot(pilot, app)
            await pilot.press("comma")
            await _await_content_mount(app, "settings")

            from textual.widgets import Button, Input

            from aws_tui.ui.widgets.modal_button import ModalButton
            from aws_tui.ui.widgets.settings.connection_form import ConnectionFormInline
            from aws_tui.ui.widgets.settings_view import SettingsView

            def settings_control_ids() -> set[str | None]:
                return {
                    control.id
                    for view in app.query(SettingsView)
                    for control in view._focus_controls()
                }

            # The content host reports Settings before the view mounts its
            # sections and their add buttons.
            await wait_until(
                lambda: bool({"add-empty", "add-populated"} & settings_control_ids()),
                what="the Settings add buttons joined the focus order",
            )
            settings = app.query_one(SettingsView)
            initial_focus = settings._section_focus_target()
            assert initial_focus is not None
            await wait_until(
                lambda: app.focused is initial_focus,
                what="focus returned to the widget that had it before the modal",
            )

            await pilot.press("tab")
            assert app._last_action_id == "pane.switch_focus"
            assert isinstance(app.focused, Button)
            assert app.focused.id == "add-empty"

            await pilot.press("enter")
            form = app.query_one(ConnectionFormInline)
            # The form opens and focuses its first field through later
            # refreshes, so wait for each instead of asserting after the press.
            await wait_until(lambda: form.has_class("-open"), what="the connection form opened")
            await wait_until(
                lambda: app.focused is app.query_one("#form-name", Input),
                what="the connection form focused its first field",
            )

            # The app forwards each key to the focused field as a new message,
            # so the field can handle it after the press returns.
            name_input = app.query_one("#form-name", Input)
            await pilot.press("x")
            await wait_until(lambda: name_input.value == "x", what="the name field took 'x'")
            await pilot.press("backspace")
            await wait_until(lambda: name_input.value == "", what="backspace cleared the name")

            await pilot.press("shift+tab")
            await wait_until(
                lambda: (
                    isinstance(app.focused, ModalButton)
                    and app.focused.button_id == "form-cancel-btn"
                ),
                what="shift+tab focused Cancel",
            )
            await pilot.press("enter")
            await wait_until(lambda: not form.has_class("-open"), what="Cancel closed the form")
    finally:
        _dispose(ctx)


@pytest.mark.asyncio
async def test_settings_edit_and_delete_are_keyboard_accessible(tmp_path: Path) -> None:
    config_dir = _prep(tmp_path, _MINIO_LOCAL_TOML)
    ctx = build_app_context(config_dir=config_dir, cache_dir=tmp_path / "cache", demo=True)
    app = AwsTuiApp(ctx)
    try:
        async with app.run_test() as pilot:
            await _await_boot(pilot, app)
            await pilot.press("comma")
            await _await_content_mount(app, "settings")

            from textual.widgets import Button

            from aws_tui.ui.widgets.modal_button import ModalButton
            from aws_tui.ui.widgets.settings.connection_form import ConnectionFormInline
            from aws_tui.ui.widgets.settings_view import SettingsView

            await pilot.press("tab", "tab")
            assert isinstance(app.focused, Button)
            assert app.focused.id == "edit-0"
            await pilot.press("enter")
            form = app.query_one(ConnectionFormInline)
            assert form.has_class("-open")

            await pilot.press("tab", "tab", "tab", "tab", "tab")
            assert isinstance(app.focused, ModalButton)
            assert app.focused.button_id == "form-cancel-btn"
            await pilot.press("enter")
            assert not form.has_class("-open")

            app.query_one(SettingsView).focus_default()
            await pilot.press("tab", "tab")
            assert isinstance(app.focused, Button)
            assert app.focused.id == "delete-0"
            await pilot.press("enter")
            assert isinstance(app.screen, ConfirmModal)
            await pilot.press("escape")
    finally:
        _dispose(ctx)


@pytest.mark.asyncio
async def test_delete_via_confirm_removes_from_toml(tmp_path: Path) -> None:
    """Seed a connection → open Settings → click delete chip → confirm → TOML removed."""
    config_dir = _prep(tmp_path, _MINIO_LOCAL_TOML)
    ctx = build_app_context(config_dir=config_dir, cache_dir=tmp_path / "cache")
    app = AwsTuiApp(ctx)
    try:
        async with app.run_test() as pilot:
            await _await_boot(pilot, app)
            await pilot.press("comma")
            await drain_workers(app)
            await pilot.pause()
            await pilot.click("#delete-0")
            await wait_until(
                lambda: (isinstance(app.screen, ConfirmModal)) and (app.screen.vm.is_open),
                what="delete confirmation modal to open",
            )
            assert isinstance(app.screen, ConfirmModal)
            assert app.screen.vm.is_open
            # ConfirmModal opens; danger defaults focus to Cancel — press
            # Right then Enter to confirm.
            await pilot.press("right")
            await pilot.press("enter")
            # ``S3ConnectionsPanel._do_delete`` awaits ``remove_async``, whose
            # persistence step runs in a worker thread -- the keyring reach and
            # the ``config.toml`` OS file lock must not block the event loop.
            #
            # Drain that worker rather than polling the file on a timer. The
            # worker IS the completion contract, and polling for it timed out
            # on a loaded windows-latest/py3.11 runner (`TimeoutError`, CI run
            # 35677788659) while every other job in the same matrix passed. The
            # `wait_until` that follows is then only confirming the write the
            # drained worker already made.
            await drain_workers(app)
            await wait_until(
                lambda: (
                    (found := _toml_connections(config_dir / "config.toml")) is not None
                    and "minio-local" not in found
                ),
                what="the deleted connection left config.toml",
                timeout=DEFAULT_DRAIN_TIMEOUT_SECONDS,  # see the add path above
            )
    finally:
        _dispose(ctx)

    cfg = ConfigStore(path=config_dir / "config.toml").load()
    assert "minio-local" not in cfg.connections


@pytest.mark.asyncio
async def test_dual_pane_mounts_at_startup_without_blank_screen(tmp_path: Path) -> None:
    """Regression: startup with an S3 connection MUST render the DualPane in
    the content host. Without the ``_boot_in_flight`` guard on
    ``_on_nav_selection_changed``, the seed selected_id change that
    ``switch_service("s3")`` fires during ``on_mount`` would spawn a
    ``_mount_service_view`` worker that races against on_mount's own
    ``_mount_initial_service_view``. Both call ``host.remove_children()`` +
    ``host.mount()`` on the same container; whichever runs second silently
    clobbers the other and the user sees a blank screen at startup.

    This test asserts the DualPane is actually mounted (not just that the
    VM is set), which is the user-visible outcome.
    """
    config_dir = _prep(tmp_path, _MINIO_LOCAL_TOML)
    # Mark the seeded connection as the default so on_mount picks it up.
    (config_dir / "config.toml").write_text(
        _MINIO_LOCAL_TOML + '\n[defaults]\nconnection = "minio-local"\n'
    )
    ctx = build_app_context(config_dir=config_dir, cache_dir=tmp_path / "cache")
    app = AwsTuiApp(ctx)
    try:
        async with app.run_test() as pilot:
            await _await_boot(pilot, app)
            # Boot guard must release after on_mount completes.
            assert app._boot_in_flight is False
            # DualPane must be mounted in #content-host.
            from textual.containers import Container

            from aws_tui.ui.widgets.dual_pane import DualPane

            host = pilot.app.query_one("#content-host", Container)
            dual_panes = host.query(DualPane)
            assert len(dual_panes) == 1, (
                f"expected exactly one DualPane in #content-host but got "
                f"{len(dual_panes)} — the seed selected_id change may be "
                f"racing _mount_initial_service_view again"
            )
            # Content host MUST have non-zero rendered width.  Without
            # the AwsTuiApp.CSS rule giving ``#content-host`` an
            # explicit ``width: 1fr``, the Horizontal layout doesn't
            # allocate the remaining space (NavMenu starts collapsed
            # at width 0), so the content host renders at zero width
            # and the DualPane mounted inside is invisible — the
            # user-reported "blank screen at launch" symptom.
            assert host.region.width > 0, (
                "#content-host rendered at zero width — DualPane is "
                "mounted but invisible. AwsTuiApp.CSS must give "
                "#content-host an explicit width:1fr so it takes the "
                "space the collapsed (display:none) NavMenu leaves."
            )
    finally:
        _dispose(ctx)


@pytest.mark.asyncio
async def test_settings_selection_during_boot_replays_after_boot_mount(
    tmp_path: Path,
) -> None:
    """A user nav choice made during slow boot must survive boot completion.

    ``_boot_in_flight`` suppresses the initial seed S3 selection to avoid a
    duplicate startup mount. It must not drop a real user selection forever:
    the late boot worker can otherwise mount file panes over a Settings nav
    selection.
    """
    config_dir = _prep(tmp_path, _MINIO_LOCAL_TOML)
    (config_dir / "config.toml").write_text(
        _MINIO_LOCAL_TOML + '\n[defaults]\nconnection = "minio-local"\n'
    )
    ctx = build_app_context(config_dir=config_dir, cache_dir=tmp_path / "cache")
    app = AwsTuiApp(ctx)
    started = asyncio.Event()
    release = asyncio.Event()

    async def _slow_try_connection(conn: object, *, timeout: float = 90.0) -> str:
        del timeout
        started.set()
        await release.wait()
        await app._mount_local_only_dual_pane(  # type: ignore[arg-type]
            initial_conn=conn,
            reason="test-delayed-boot",
        )
        return "ok"

    app._try_connection = _slow_try_connection  # type: ignore[method-assign]

    try:
        async with app.run_test(size=(120, 40)) as pilot:
            await asyncio.wait_for(started.wait(), timeout=EVENT_TIMEOUT_SECONDS)

            from aws_tui.ui.widgets.dual_pane import DualPane
            from aws_tui.ui.widgets.settings_view import SettingsView
            from aws_tui.vm.nav_menu_vm import SETTINGS_NAV_ID

            ctx.root_vm.services_menu.switch_service_command.execute(SETTINGS_NAV_ID)
            await wait_until(
                lambda: (
                    ctx.root_vm.services_menu.selected_id == SETTINGS_NAV_ID
                    and bool(app.query(SettingsView))
                ),
                what="Settings view to mount while startup is paused",
            )
            assert ctx.root_vm.services_menu.selected_id == SETTINGS_NAV_ID

            release.set()
            # Selecting Settings intentionally cancels the boot worker. Drain
            # remaining work without requiring cancelled work to succeed.
            await drain_workers(app)
            host = pilot.app.query_one("#content-host")
            await wait_until(
                lambda: (
                    ctx.root_vm.content_host.current_id == SETTINGS_NAV_ID
                    and len(host.query(SettingsView)) == 1
                    and len(host.query(DualPane)) == 0
                ),
                what="Settings to remain mounted after boot cancellation settles",
            )
            assert ctx.root_vm.content_host.current_id == SETTINGS_NAV_ID
            assert len(host.query(SettingsView)) == 1
            assert len(host.query(DualPane)) == 0
    finally:
        with contextlib.suppress(Exception):
            _dispose(ctx)


@pytest.mark.asyncio
async def test_settings_selection_during_boot_mounts_without_waiting_for_boot_chain(
    tmp_path: Path,
) -> None:
    """A real user nav choice during boot must abort the slow S3 attempt.

    Replaying Settings after the boot chain eventually finishes still leaves
    users stuck behind a slow or unreachable endpoint. The Settings page is the
    escape hatch for fixing that config, so it should mount immediately and
    cancel the in-flight boot attempt.
    """
    config_dir = _prep(tmp_path, _MINIO_LOCAL_TOML)
    (config_dir / "config.toml").write_text(
        _MINIO_LOCAL_TOML + '\n[defaults]\nconnection = "minio-local"\n'
    )
    ctx = build_app_context(config_dir=config_dir, cache_dir=tmp_path / "cache")
    app = AwsTuiApp(ctx)
    started = asyncio.Event()
    release = asyncio.Event()
    cancelled = asyncio.Event()

    async def _slow_try_connection(conn: object, *, timeout: float = 90.0) -> str:
        del timeout
        started.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise
        await app._mount_local_only_dual_pane(  # type: ignore[arg-type]
            initial_conn=conn,
            reason="test-delayed-boot",
        )
        return "ok"

    app._try_connection = _slow_try_connection  # type: ignore[method-assign]

    try:
        async with app.run_test(size=(120, 40)) as pilot:
            await asyncio.wait_for(started.wait(), timeout=EVENT_TIMEOUT_SECONDS)

            from aws_tui.ui.widgets.dual_pane import DualPane
            from aws_tui.ui.widgets.settings_view import SettingsView
            from aws_tui.vm.nav_menu_vm import SETTINGS_NAV_ID

            try:
                ctx.root_vm.services_menu.switch_service_command.execute(SETTINGS_NAV_ID)
                await pilot.pause()
                await pilot.pause()

                host = pilot.app.query_one("#content-host")
                assert ctx.root_vm.content_host.current_id == SETTINGS_NAV_ID
                assert len(host.query(SettingsView)) == 1
                assert len(host.query(DualPane)) == 0
                assert cancelled.is_set()
            finally:
                release.set()
                with contextlib.suppress(Exception):
                    await drain_workers(app)
    finally:
        with contextlib.suppress(Exception):
            _dispose(ctx)


_KEYCHAIN_DEFAULT_TOML = (
    "[defaults]\n"
    'connection = "minio-keychain"\n\n'
    "[connections.minio-keychain]\n"
    'kind = "s3-compatible"\n'
    'endpoint_url = "http://127.0.0.1:1"\n'
    'region = "us-east-1"\n'
    'credentials = "keychain:minio-keychain-service"\n'
)


@pytest.mark.asyncio
async def test_settings_selection_during_the_startup_keychain_read_keeps_the_default_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Settings during the default source's keychain read cancelled the startup worker.

    The default source was never made active, so S3, Glue and Athena showed the
    setup screen until the user chose a source by hand.
    """
    from aws_tui.demo.in_memory_fs import InMemoryFS
    from aws_tui.ui.widgets.dual_pane import DualPane
    from aws_tui.ui.widgets.settings_view import SettingsView
    from aws_tui.vm.nav_menu_vm import SETTINGS_NAV_ID

    reading = threading.Event()
    release = threading.Event()

    class _SlowKeychain(InMemoryKeychain):
        def get(self, service: str, key: str) -> str | None:
            if service == "minio-keychain-service" and key == "access_key_id":
                reading.set()
                release.wait(EVENT_TIMEOUT_SECONDS)
            return super().get(service, key)

    keychain = _SlowKeychain()
    keychain.set("minio-keychain-service", "access_key_id", "AKIATEST")
    keychain.set("minio-keychain-service", "secret_access_key", "SECRETTEST")
    monkeypatch.setattr("aws_tui.composition.Keyring", lambda: keychain)
    monkeypatch.setattr(
        AwsTuiApp, "_make_s3_provider_for_connection", lambda self, conn: InMemoryFS()
    )
    config_dir = _prep(tmp_path, _KEYCHAIN_DEFAULT_TOML)
    ctx = build_app_context(config_dir=config_dir, cache_dir=tmp_path / "cache")
    app = AwsTuiApp(ctx)
    try:
        async with app.run_test(size=(120, 40)) as pilot:
            await wait_until(reading.is_set, what="the startup keychain read to start")
            await pilot.press("comma")
            await wait_until(
                lambda: ctx.root_vm.services_menu.selected_id == SETTINGS_NAV_ID,
                what="Settings to be selected during the keychain read",
            )
            release.set()
            await wait_until(
                lambda: (
                    ctx.root_vm.content_host.current_id == SETTINGS_NAV_ID
                    and len(app.query_one("#content-host").query(SettingsView)) == 1
                ),
                what="Settings to mount",
            )
            await drain_workers(app)
            active = ctx.root_vm.active_connection
            assert active is not None, "startup dropped the default source"
            assert active.name == "minio-keychain"

            ctx.root_vm.services_menu.switch_service_command.execute("s3")
            await wait_until(
                lambda: (
                    ctx.root_vm.content_host.current_id == "s3"
                    and len(app.query_one("#content-host").query(DualPane)) == 1
                ),
                what="S3 to show the file panes of the default source",
            )
    finally:
        release.set()
        with contextlib.suppress(Exception):
            _dispose(ctx)


@pytest.mark.asyncio
async def test_s3_selection_after_local_fallback_retries_initial_connection(
    tmp_path: Path,
) -> None:
    """Selecting S3 after fallback should be an explicit retry path."""
    config_dir = _prep(tmp_path, _MINIO_LOCAL_TOML)
    (config_dir / "config.toml").write_text(
        _MINIO_LOCAL_TOML + '\n[defaults]\nconnection = "minio-local"\n'
    )
    ctx = build_app_context(config_dir=config_dir, cache_dir=tmp_path / "cache")
    app = AwsTuiApp(ctx)
    conn = ctx.connection_resolver.resolve("minio-local")
    app._chain_resolved_to_local = True
    app._chain_initial_conn = conn
    ctx.unreachable_connections.add((conn.kind, conn.name))
    attempts: list[str] = []

    async def _noop_cancel_transfers() -> None:
        return None

    async def _forbidden_local_mount(*args: object, **kwargs: object) -> None:
        raise AssertionError("successful S3 retry should not preserve local-only fallback")

    async def _fake_try_connection(retry_conn: object, *, timeout: float = 90.0) -> str:
        del timeout
        attempts.append(retry_conn.name)
        return "ok"

    app._cancel_transfer_workers_before_content_swap = _noop_cancel_transfers  # type: ignore[method-assign]
    app._mount_local_only_dual_pane = _forbidden_local_mount  # type: ignore[method-assign]
    app._try_connection = _fake_try_connection  # type: ignore[method-assign]

    try:
        await app._mount_service_view("s3")
    finally:
        with contextlib.suppress(Exception):
            _dispose(ctx)

    assert attempts == ["minio-local"]
    assert app._chain_resolved_to_local is False
    assert app._chain_initial_conn is None
    assert (conn.kind, conn.name) not in ctx.unreachable_connections


@pytest.mark.asyncio
async def test_s3_selection_propagates_failed_local_fallback_mount(
    tmp_path: Path,
) -> None:
    config_dir = _prep(tmp_path, _MINIO_LOCAL_TOML)
    ctx = build_app_context(config_dir=config_dir, cache_dir=tmp_path / "cache")
    app = AwsTuiApp(ctx)
    conn = ctx.connection_resolver.resolve("minio-local")
    app._chain_resolved_to_local = True
    app._chain_initial_conn = conn

    async def _noop_cancel_transfers() -> None:
        return None

    async def _failed_try_connection(retry_conn: object, *, timeout: float = 90.0) -> str:
        del timeout
        assert retry_conn is conn
        return "unreachable"

    async def _failed_local_mount(*args: object, **kwargs: object) -> bool:
        del args, kwargs
        return False

    app._cancel_transfer_workers_before_content_swap = _noop_cancel_transfers  # type: ignore[method-assign]
    app._try_connection = _failed_try_connection  # type: ignore[method-assign]
    app._mount_local_only_dual_pane = _failed_local_mount  # type: ignore[method-assign]

    try:
        result = await app._mount_service_view("s3")
    finally:
        with contextlib.suppress(Exception):
            _dispose(ctx)

    assert result is False


@pytest.mark.asyncio
async def test_failed_s3_retry_after_local_fallback_does_not_say_trying_next(
    tmp_path: Path,
) -> None:
    """The retry tries the remembered source alone, but its failure toast said "trying next"."""
    config_dir = _prep(tmp_path, _MINIO_LOCAL_TOML)
    ctx = build_app_context(config_dir=config_dir, cache_dir=tmp_path / "cache")
    app = AwsTuiApp(ctx)
    conn = ctx.connection_resolver.resolve("minio-local")
    app._chain_resolved_to_local = True
    app._chain_initial_conn = conn
    attempts: list[str] = []

    async def _noop_cancel_transfers() -> None:
        return None

    async def _failed_try_connection(retry_conn: object, *, timeout: float = 90.0) -> str:
        del timeout
        attempts.append(retry_conn.name)
        return "unreachable"

    async def _local_mount(*args: object, **kwargs: object) -> bool:
        del args, kwargs
        return True

    app._cancel_transfer_workers_before_content_swap = _noop_cancel_transfers  # type: ignore[method-assign]
    app._try_connection = _failed_try_connection  # type: ignore[method-assign]
    app._mount_local_only_dual_pane = _local_mount  # type: ignore[method-assign]

    try:
        assert await app._mount_service_view("s3")
        texts = {
            toast.model.id: toast.model.text for toast in ctx.root_vm.chrome.toast_stack.toasts
        }
    finally:
        with contextlib.suppress(Exception):
            _dispose(ctx)

    assert attempts == ["minio-local"]
    outcome = texts[f"boot-outcome-{conn.kind}-{conn.name}"]
    assert "minio-local endpoint unreachable" in outcome
    assert "trying next" not in outcome
    assert "boot-fallback-local" in texts


@pytest.mark.asyncio
async def test_failed_s3_retry_after_local_fallback_names_the_source_it_tried(
    tmp_path: Path,
) -> None:
    """The retry tries the remembered source alone, but its notice said "all sources unavailable".

    That notice also replaced a startup notice that counted the sources not tried.
    """
    config_dir = _prep(tmp_path, _MINIO_LOCAL_TOML)
    ctx = build_app_context(config_dir=config_dir, cache_dir=tmp_path / "cache")
    app = AwsTuiApp(ctx)
    app._chain_resolved_to_local = True
    app._chain_initial_conn = ctx.connection_resolver.resolve("minio-local")

    async def _noop_cancel_transfers() -> None:
        return None

    async def _failed_try_connection(retry_conn: object, *, timeout: float = 90.0) -> str:
        del retry_conn, timeout
        return "unreachable"

    async def _local_mount(*args: object, **kwargs: object) -> bool:
        del args, kwargs
        return True

    app._cancel_transfer_workers_before_content_swap = _noop_cancel_transfers  # type: ignore[method-assign]
    app._try_connection = _failed_try_connection  # type: ignore[method-assign]
    app._mount_local_only_dual_pane = _local_mount  # type: ignore[method-assign]

    try:
        assert await app._mount_service_view("s3")
        texts = {
            toast.model.id: toast.model.text for toast in ctx.root_vm.chrome.toast_stack.toasts
        }
    finally:
        with contextlib.suppress(Exception):
            _dispose(ctx)

    notice = texts["boot-fallback-local"]
    assert "minio-local unavailable, both panes set to local" in notice
    assert "all sources" not in notice
    assert _RETRY_CREDENTIALS_HINT in notice


@pytest.mark.asyncio
async def test_local_only_mount_returns_true_only_with_mounted_view(tmp_path: Path) -> None:
    from aws_tui.ui.widgets.dual_pane import DualPane

    ctx = build_app_context(
        config_dir=tmp_path / "config",
        cache_dir=tmp_path / "cache",
        demo=True,
    )
    app = AwsTuiApp(ctx)
    try:
        async with app.run_test(size=(120, 40)) as pilot:
            await _await_boot(pilot, app)
            connection = ctx.connection_resolver.resolve("demo-dev")

            result = await app._mount_local_only_dual_pane(
                initial_conn=connection,
                reason="test",
            )
            await wait_until(
                lambda: (
                    len(app.query_one("#content-host").query(DualPane)) == 1
                    and app.query_one(DualPane).vm is ctx.root_vm.content_host.current
                ),
                what="local-only dual pane to mount with the current view model",
            )

            assert result is True
            host = app.query_one("#content-host")
            mounted = list(host.query(DualPane))
            assert len(mounted) == 1
            assert mounted[0].vm is ctx.root_vm.content_host.current
    finally:
        _dispose(ctx)


@pytest.mark.asyncio
async def test_local_only_mount_returns_false_without_transfer_journal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = build_app_context(
        config_dir=tmp_path / "config",
        cache_dir=tmp_path / "cache",
        demo=True,
    )
    app = AwsTuiApp(ctx)
    try:
        async with app.run_test(size=(120, 40)) as pilot:
            await _await_boot(pilot, app)
            connection = ctx.connection_resolver.resolve("demo-dev")
            monkeypatch.setattr(ctx.registry.get("s3"), "_journal", None)

            result = await app._mount_local_only_dual_pane(
                initial_conn=connection,
                reason="test",
            )

            assert result is False
    finally:
        _dispose(ctx)


@pytest.mark.asyncio
async def test_local_only_mount_preserves_content_when_candidate_construction_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from aws_tui.vm.file_manager.dual_pane_vm import DualPaneVM

    ctx = build_app_context(
        config_dir=tmp_path / "config",
        cache_dir=tmp_path / "cache",
        demo=True,
    )
    app = AwsTuiApp(ctx)
    try:
        async with app.run_test(size=(120, 40)) as pilot:
            await _await_boot(pilot, app)
            connection = ctx.connection_resolver.resolve("demo-dev")
            outgoing = ctx.root_vm.content_host.current
            assert outgoing is not None

            def fail_construct(_self: DualPaneVM) -> None:
                raise RuntimeError("candidate construction failed")

            monkeypatch.setattr(DualPaneVM, "construct", fail_construct)
            result = await app._mount_local_only_dual_pane(
                initial_conn=connection,
                reason="test",
            )

            assert result is False
            assert ctx.root_vm.content_host.current is outgoing
    finally:
        _dispose(ctx)


@pytest.mark.asyncio
async def test_local_only_mount_returns_false_when_widget_mount_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = build_app_context(
        config_dir=tmp_path / "config",
        cache_dir=tmp_path / "cache",
        demo=True,
    )
    app = AwsTuiApp(ctx)
    try:
        async with app.run_test(size=(120, 40)) as pilot:
            await _await_boot(pilot, app)
            connection = ctx.connection_resolver.resolve("demo-dev")
            host = app.query_one("#content-host")
            real_mount = host.mount

            def fail_mount(*widgets: object, **kwargs: object) -> object:
                from aws_tui.ui.widgets.dual_pane import DualPane

                if any(isinstance(widget, DualPane) for widget in widgets):
                    raise RuntimeError("widget mount failed")
                return real_mount(*widgets, **kwargs)

            monkeypatch.setattr(host, "mount", fail_mount)
            result = await app._mount_local_only_dual_pane(
                initial_conn=connection,
                reason="test",
            )

            assert result is False
            assert len(app.query_one("#content-host").query("#content-mount-error")) == 1
            assert ctx.root_vm.content_host.current_id == "s3"
    finally:
        _dispose(ctx)


@pytest.mark.asyncio
async def test_settings_mount_failure_leaves_error_surface(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from aws_tui.ui.widgets.settings_view import SettingsView

    ctx = build_app_context(
        config_dir=tmp_path / "config",
        cache_dir=tmp_path / "cache",
        demo=True,
    )
    app = AwsTuiApp(ctx)
    try:
        async with app.run_test(size=(120, 40)) as pilot:
            await _await_boot(pilot, app)
            connection = ctx.connection_resolver.resolve("demo-dev")
            await ctx.root_vm.switch_connection_with(connection, TokenState.CONNECTED)
            host = app.query_one("#content-host")
            real_mount = host.mount
            errors: list[tuple[str, dict[str, object]]] = []
            monkeypatch.setattr(
                ctx.log_sink,
                "error",
                lambda event, **fields: errors.append((event, fields)),
            )

            def fail_settings(*widgets: object, **kwargs: object) -> object:
                if any(isinstance(widget, SettingsView) for widget in widgets):
                    raise RuntimeError("settings mount failed")
                return real_mount(*widgets, **kwargs)

            monkeypatch.setattr(host, "mount", fail_settings)

            await app._mount_settings_view()

            current_host = app.query_one("#content-host")
            assert len(current_host.query("#content-mount-error")) == 1, (
                list(current_host.children),
                errors,
            )
            assert ctx.root_vm.content_host.current_id == "settings"
    finally:
        _dispose(ctx)


@pytest.mark.asyncio
async def test_settings_mount_failure_says_try_again_instead_of_restored(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Settings stays the current view, but the toast said "restored settings"."""
    from aws_tui.ui.widgets.settings_view import SettingsView

    ctx = build_app_context(
        config_dir=tmp_path / "config",
        cache_dir=tmp_path / "cache",
        demo=True,
    )
    app = AwsTuiApp(ctx)
    try:
        async with app.run_test(size=(120, 40)) as pilot:
            await _await_boot(pilot, app)
            host = app.query_one("#content-host")
            real_mount = host.mount

            def fail_settings(*widgets: object, **kwargs: object) -> object:
                if any(isinstance(widget, SettingsView) for widget in widgets):
                    raise RuntimeError("settings mount failed")
                return real_mount(*widgets, **kwargs)

            monkeypatch.setattr(host, "mount", fail_settings)

            await app._mount_settings_view()

            texts = {
                toast.model.id: toast.model.text for toast in ctx.root_vm.chrome.toast_stack.toasts
            }
            assert ctx.root_vm.content_host.current_id == "settings"
            assert "Could not open Settings; try again" in texts["navigation-adoption-failed"]
            assert "restored" not in texts["navigation-adoption-failed"]
    finally:
        _dispose(ctx)


@pytest.mark.asyncio
async def test_service_mount_failure_leaves_error_surface(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from textual.widgets import Static

    ctx = build_app_context(
        config_dir=tmp_path / "config",
        cache_dir=tmp_path / "cache",
        demo=True,
    )
    app = AwsTuiApp(ctx)
    try:
        async with app.run_test(size=(120, 40)) as pilot:
            await _await_boot(pilot, app)
            host = app.query_one("#content-host")

            class FailingReplacement(Static):
                async def on_mount(self) -> None:
                    raise RuntimeError("glue mount failed")

            errors: list[tuple[str, dict[str, object]]] = []
            monkeypatch.setattr(
                ctx.log_sink,
                "error",
                lambda event, **fields: errors.append((event, fields)),
            )
            replacement = FailingReplacement("replacement", id="forced-replacement")
            result = await app._replace_content_widget(
                host,
                replacement,
            )
            await wait_until(
                lambda: len(app.query("#content-host #content-mount-error")) == 1,
                what="the content host rendered its mount-error panel",
            )

            assert result is None
            recovered_host = app.query_one("#content-host")
            assert [child.id for child in recovered_host.children] == ["content-mount-error"]
            assert len(app.query("#forced-replacement")) == 0, errors

            await app._replace_content_widget(
                recovered_host,
                Static("working", id="working-replacement"),
            )
            assert [child.id for child in app.query_one("#content-host").children] == [
                "working-replacement"
            ]
    finally:
        _dispose(ctx)


@pytest.mark.asyncio
async def test_initial_service_lifecycle_failure_uses_recovery_boundary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from textual.widgets import Static

    from aws_tui import app as app_module

    ctx = build_app_context(
        config_dir=tmp_path / "config",
        cache_dir=tmp_path / "cache",
        demo=True,
    )
    app = AwsTuiApp(ctx)

    class FailingInitialView(Static):
        async def on_mount(self) -> None:
            raise RuntimeError("initial view mount failed")

    try:
        async with app.run_test(size=(120, 40)) as pilot:
            await _await_boot(pilot, app)
            monkeypatch.setattr(
                app_module,
                "build_service_view",
                lambda *_args, **_kwargs: FailingInitialView("initial", id="failing-initial-view"),
            )

            assert await app._mount_initial_service_view() is True
            await wait_until(
                lambda: len(app.query("#content-mount-error")) == 1,
                what="the mount-error panel appeared",
            )

            assert [child.id for child in app.query_one("#content-host").children] == [
                "content-mount-error"
            ]
            assert len(app.query("#failing-initial-view")) == 0
    finally:
        _dispose(ctx)


@pytest.mark.asyncio
async def test_delayed_mount_recovery_does_not_overwrite_newer_content(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from textual.widgets import Static

    ctx = build_app_context(
        config_dir=tmp_path / "config",
        cache_dir=tmp_path / "cache",
        demo=True,
    )
    app = AwsTuiApp(ctx)
    recovery_started = asyncio.Event()
    release_recovery = asyncio.Event()
    original_recovery = app._recover_content_mount_lifecycle

    async def delayed_recovery(*args: object) -> None:
        recovery_started.set()
        await release_recovery.wait()
        await original_recovery(*args)  # type: ignore[arg-type]

    monkeypatch.setattr(app, "_recover_content_mount_lifecycle", delayed_recovery)

    class FailingReplacement(Static):
        async def on_mount(self) -> None:
            raise RuntimeError("delayed mount failure")

    try:
        async with app.run_test(size=(120, 40)) as pilot:
            await _await_boot(pilot, app)
            await app._replace_content_widget(
                app.query_one("#content-host"),
                FailingReplacement("failing", id="delayed-failure"),
            )
            await asyncio.wait_for(recovery_started.wait(), timeout=EVENT_TIMEOUT_SECONDS)

            await app._replace_content_widget(
                app.query_one("#content-host"),
                Static("newer", id="newer-content"),
            )
            release_recovery.set()
            await pilot.pause()

            current_host = app.query_one("#content-host")
            assert [child.id for child in current_host.children] == ["newer-content"]
            assert len(app.query("#delayed-failure")) == 0
            assert len(app.query("#content-mount-error")) == 0
    finally:
        release_recovery.set()
        _dispose(ctx)


@pytest.mark.asyncio
async def test_expired_sso_proactively_falls_back_to_local(tmp_path: Path) -> None:
    """Regression: when probe_token returns EXPIRED for the resolved AWS
    connection at startup, the app MUST mount a LocalFS-on-both-panes
    DualPane (not a giant error placeholder) and surface a sticky
    recovery toast — proactive graceful degradation.

    The history: PR #55 originally mounted an "auth required" Static
    placeholder when SSO was expired (because going through
    switch_service would block 15s on boto3 trying to refresh the
    expired token). User feedback after the v0.7 nav rework was that
    an error-message-instead-of-panes is worse UX than
    panes-with-graceful-fallback; this fix replaces the placeholder
    with a LocalFS-only DualPane + recovery-hint toast, and the
    boto3 wait is short-circuited entirely (no S3FS construction →
    no network call).

    The test asserts BOTH that switch_service is NOT called (which
    would block 15s) AND that a DualPane is actually mounted in
    #content-host (not the old static placeholder).
    """
    import contextlib as _contextlib

    from aws_tui.infra.aws_session import TokenProbeResult, TokenState
    from aws_tui.infra.connection_resolver import Connection
    from aws_tui.ui.widgets.dual_pane import DualPane

    config_dir = _prep(tmp_path)  # empty config — we'll seed via monkey-patch
    ctx = build_app_context(config_dir=config_dir, cache_dir=tmp_path / "cache")

    # Force a single AWS-kind connection to be the resolved initial,
    # and force probe_token to return EXPIRED for it.
    fake_conn = Connection(
        name="dev-sso",
        kind="aws",
        region="us-east-1",
        source="auto-aws-profile",
        profile="dev-sso",
    )
    ctx.connection_resolver.list = lambda **_: [fake_conn]  # type: ignore[assignment,method-assign]
    ctx.aws_session.probe_token = lambda _c: TokenProbeResult(  # type: ignore[assignment,method-assign]
        state=TokenState.EXPIRED
    )

    # Track whether switch_service was called — that's the hang path.
    called: list[str] = []
    original_switch = ctx.root_vm.switch_service

    async def _watching_switch(service_id: str) -> None:
        called.append(service_id)
        await original_switch(service_id)

    ctx.root_vm.switch_service = _watching_switch  # type: ignore[assignment,method-assign]

    app = AwsTuiApp(ctx)
    try:
        async with app.run_test() as pilot:
            await _await_boot(pilot, app)
            assert called == [], (
                f"switch_service must NOT be called when probe_token returns "
                f"EXPIRED — the S3 build path drives S3FS.list → boto3 SSO "
                f"token refresh → 15s network hang. Got call(s): {called}"
            )
            # DualPane MUST be mounted (graceful degradation — no
            # error-message-instead-of-panes UX regression).
            host = pilot.app.query_one("#content-host")
            assert len(host.query(DualPane)) == 1, (
                "expected exactly one DualPane mounted in #content-host "
                "(local-only graceful fallback); got "
                f"{len(host.query(DualPane))}"
            )
            # Connection marked unreachable so Shift+S skips it until
            # the user runs aws sso login + relaunches.
            assert (fake_conn.kind, fake_conn.name) in ctx.unreachable_connections
    finally:
        with _contextlib.suppress(Exception):
            _dispose(ctx)


@pytest.mark.asyncio
async def test_corrupt_sso_cache_at_startup_falls_back_to_local(tmp_path: Path) -> None:
    """A corrupt SSO cache must not crash the app during the initial
    pre-probe. Startup should continue through the boot chain and end
    in the same local-fallback state as other unavailable sources."""
    import contextlib as _contextlib

    from aws_tui.infra.connection_resolver import Connection
    from aws_tui.ui.widgets.dual_pane import DualPane

    aws_config = tmp_path / ".aws" / "config"
    aws_config.parent.mkdir()
    aws_config.write_text(
        "[profile dev-sso]\n"
        "region = us-east-1\n"
        "sso_session = company-sso\n"
        "[sso-session company-sso]\n"
        "sso_start_url = https://example.awsapps.com/start\n",
        encoding="utf-8",
    )
    sso_cache_dir = tmp_path / "sso-cache"
    sso_cache_dir.mkdir()
    cache_name = hashlib.sha1(b"company-sso").hexdigest()
    (sso_cache_dir / f"{cache_name}.json").write_text("{not json", encoding="utf-8")

    config_dir = _prep(tmp_path)
    ctx = build_app_context(config_dir=config_dir, cache_dir=tmp_path / "cache")
    ctx.aws_session._aws_config_path = aws_config
    ctx.aws_session._sso_cache_dir = sso_cache_dir

    fake_conn = Connection(
        name="dev-sso",
        kind="aws",
        region="us-east-1",
        source="auto-aws-profile",
        profile="dev-sso",
    )
    ctx.connection_resolver.list = lambda **_: [fake_conn]  # type: ignore[method-assign]

    app = AwsTuiApp(ctx)
    try:
        async with app.run_test() as pilot:
            await _await_boot(pilot, app)

            host = pilot.app.query_one("#content-host")
            assert len(host.query(DualPane)) == 1
            assert app._chain_resolved_to_local is True
            assert app._chain_initial_conn == fake_conn
            assert (fake_conn.kind, fake_conn.name) in ctx.unreachable_connections
    finally:
        with _contextlib.suppress(Exception):
            _dispose(ctx)


@pytest.mark.asyncio
async def test_boot_chain_with_mixed_failures_populates_both_panes(tmp_path: Path) -> None:
    """User report: AWS profile + an s3-compatible connection BOTH
    unavailable. After boot, neither pane shows content. After
    Settings → S3 toggle, the local source appears. The boot path must
    replace the failed S3 content with the local fallback even though both
    VMs share ``service_id="s3"``.
    """
    import contextlib as _contextlib

    from aws_tui.infra.aws_session import TokenProbeResult, TokenState
    from aws_tui.infra.connection_resolver import Connection

    config_dir = _prep(tmp_path, _MINIO_LOCAL_TOML)
    ctx = build_app_context(config_dir=config_dir, cache_dir=tmp_path / "cache")

    aws_conn = Connection(
        name="dev-sso",
        kind="aws",
        region="us-east-1",
        source="auto-aws-profile",
        profile="dev-sso",
    )
    # The minio-local entry from _MINIO_LOCAL_TOML provides the
    # s3-compatible candidate; the resolver returns AWS first so the
    # chain probes AWS+MISSING (fast-fail), then attempts the
    # s3-compatible against 127.0.0.1:1 (UNREACHABLE).
    real_list = ctx.connection_resolver.list

    def _list_with_aws_first(**kwargs: bool) -> list[Connection]:
        return [aws_conn, *real_list(**kwargs)]

    ctx.connection_resolver.list = _list_with_aws_first  # type: ignore[assignment,method-assign]
    ctx.aws_session.probe_token = lambda _c: TokenProbeResult(  # type: ignore[assignment,method-assign]
        state=TokenState.MISSING
    )

    app = AwsTuiApp(ctx)
    try:
        async with app.run_test() as pilot:
            await _await_boot(pilot, app)
            await _await_fallback_panes(app)

            dual_vm = ctx.root_vm.content_host.current
            assert dual_vm is not None
            # The current VM must be the LOCAL DualPaneVM. If
            # ``set_content`` short-circuited the swap during chain
            # exhaustion, ``current`` will still be the FAILED S3 VM
            # whose left pane is UNREACHABLE.
            from aws_tui.domain.local_fs import LocalFS

            left_provider = dual_vm.left._provider  # type: ignore[union-attr]
            assert isinstance(left_provider, LocalFS), (
                f"after chain exhaustion the LEFT pane should be LocalFS "
                f"but is {type(left_provider).__name__} — "
                f"``set_content(service_id='s3')`` was a no-op because "
                f"the failed s3-compatible attempt earlier in the chain "
                f"already set current_id to 's3'"
            )

            # And the rendered DOM must reflect populated panes.
            from aws_tui.ui.widgets.pane import EntryRow, Pane

            panes = pilot.app.query(Pane)
            assert len(panes) == 2
            for pane in panes:
                rows = list(pane.query(EntryRow))
                assert len(rows) > 0, (
                    f"Pane #{pane.id} has 0 EntryRows. VM state: "
                    f"{getattr(pane._vm, 'state', '?')}. This is the "  # type: ignore[attr-defined]
                    f"user-visible empty-panes bug."
                )
    finally:
        with _contextlib.suppress(Exception):
            _dispose(ctx)


@pytest.mark.asyncio
async def test_boot_chain_local_fallback_populates_both_panes(tmp_path: Path) -> None:
    """User report against PR #73: "upon launching the app, neither pane
    shows any content when neither aws s3 nor s3-compatible are
    available. Only when I browse the settings and come back to S3,
    it shows the local source."

    The mount-the-widget contract (asserted in
    ``test_boot_chain_narrates_failure_then_local_fallback``) is not
    the same as the panes-actually-show-files contract. The DualPane
    is mounted with two LocalFS panes but their entries are empty
    on user-visible screen at boot, even though a subsequent
    Settings → S3 toggle through the SAME ``_mount_local_only_dual_pane``
    code path populates them. This test pins the boot-time contract
    so any future regression on this UX gap fails fast.
    """
    import contextlib as _contextlib

    from aws_tui.infra.aws_session import TokenProbeResult, TokenState
    from aws_tui.infra.connection_resolver import Connection

    config_dir = _prep(tmp_path)
    ctx = build_app_context(config_dir=config_dir, cache_dir=tmp_path / "cache")

    fake_conn = Connection(
        name="dev-sso",
        kind="aws",
        region="us-east-1",
        source="auto-aws-profile",
        profile="dev-sso",
    )
    ctx.connection_resolver.list = lambda **_: [fake_conn]  # type: ignore[assignment,method-assign]
    ctx.aws_session.probe_token = lambda _c: TokenProbeResult(  # type: ignore[assignment,method-assign]
        state=TokenState.MISSING
    )

    app = AwsTuiApp(ctx)
    try:
        async with app.run_test() as pilot:
            await _await_boot(pilot, app)
            await _await_fallback_panes(app)

            dual_vm = ctx.root_vm.content_host.current
            assert dual_vm is not None
            # VM-side entries must be populated.
            left_entries = list(dual_vm.left.entries)
            right_entries = list(dual_vm.right.entries)
            assert len(left_entries) > 0, (
                f"LEFT pane VM is empty after boot-chain local-fallback. "
                f"VM state: {dual_vm.left.state}."
            )
            assert len(right_entries) > 0, "RIGHT pane VM is empty after boot-chain local-fallback."

            # DOM-side EntryRow widgets must be rendered. The user's
            # report is "neither pane shows any content" — that's the
            # widget contract, not the VM contract. The VM having
            # entries doesn't help if the Pane widget never re-rendered
            # them.
            from aws_tui.ui.widgets.pane import EntryRow, Pane

            panes = pilot.app.query(Pane)
            assert len(panes) == 2, f"expected 2 Pane widgets, got {len(panes)}"
            for pane in panes:
                rows = list(pane.query(EntryRow))
                assert len(rows) > 0, (
                    f"Pane widget #{pane.id} mounted with no EntryRow "
                    f"children — VM has {len(dual_vm.left.entries) if pane.id == 'pane-left' else len(dual_vm.right.entries)} "
                    f"entries but they aren't rendered in the DOM. "
                    f"This is the user-visible 'neither pane shows any "
                    f"content' bug after boot-chain local-fallback."
                )
    finally:
        with _contextlib.suppress(Exception):
            _dispose(ctx)


@pytest.mark.asyncio
async def test_settings_to_s3_toggle_retries_then_falls_back_to_local(
    tmp_path: Path,
) -> None:
    """If an explicit S3 retry still fails, keep the user on local panes."""
    import contextlib as _contextlib

    from aws_tui.domain.local_fs import LocalFS
    from aws_tui.infra.aws_session import TokenProbeResult, TokenState
    from aws_tui.infra.connection_resolver import Connection
    from aws_tui.ui.widgets.dual_pane import DualPane

    config_dir = _prep(tmp_path)
    ctx = build_app_context(config_dir=config_dir, cache_dir=tmp_path / "cache")

    fake_conn = Connection(
        name="dev-sso",
        kind="aws",
        region="us-east-1",
        source="auto-aws-profile",
        profile="dev-sso",
    )
    ctx.connection_resolver.list = lambda **_: [fake_conn]  # type: ignore[assignment,method-assign]
    probe_calls = 0

    def _probe_missing(_conn: object) -> TokenProbeResult:
        nonlocal probe_calls
        probe_calls += 1
        return TokenProbeResult(state=TokenState.MISSING)

    ctx.aws_session.probe_token = _probe_missing  # type: ignore[assignment,method-assign]

    app = AwsTuiApp(ctx)
    try:
        async with app.run_test() as pilot:
            await _await_boot(pilot, app)
            # Sanity: boot ended in local-fallback.
            assert app._chain_resolved_to_local is True

            # Toggle Settings → S3 via the NavMenu VM (same path the
            # ``comma`` keybinding takes, but VM-direct keeps the
            # test off keymap-routing concerns).
            from aws_tui.vm.nav_menu_vm import SETTINGS_NAV_ID

            ctx.root_vm.services_menu.switch_service_command.execute(SETTINGS_NAV_ID)
            await drain_workers(app)
            await pilot.pause()
            ctx.root_vm.services_menu.switch_service_command.execute("s3")
            await drain_workers(app)
            await pilot.pause()

            host = pilot.app.query_one("#content-host")
            dual_panes = host.query(DualPane)
            assert len(dual_panes) == 1
            dual_vm = ctx.root_vm.content_host.current
            # The explicit S3 selection re-probes the remembered
            # connection, then falls back to local again because auth
            # is still missing.
            assert probe_calls >= 2
            assert app._chain_resolved_to_local is True
            assert app._chain_initial_conn == fake_conn
            assert (fake_conn.kind, fake_conn.name) in ctx.unreachable_connections
            assert isinstance(dual_vm.left._provider, LocalFS), (  # type: ignore[union-attr]
                f"expected LEFT pane provider to fall back to LocalFS after "
                f"the failed Settings → S3 retry; got "
                f"{type(dual_vm.left._provider).__name__}"  # type: ignore[union-attr]
            )
    finally:
        with _contextlib.suppress(Exception):
            _dispose(ctx)


@pytest.mark.asyncio
async def test_boot_chain_narrates_failure_then_local_fallback(tmp_path: Path) -> None:
    """The post-PR-70 boot-chain UX: when the only configured
    connection's offline probe says "no working session", the chain
    raises a failure WARNING toast (not silent), then the
    local-fallback WARNING toast, then mounts LocalFS on both panes.

    The user explicitly asked for this narration after PR #70:
    "show toast notifications when each source is about to be tried.
    And if that source turns out not available, we show another toast
    that it's not or that it failed, and then show another one about
    trying the next option and so on. This way the app and its UX
    becomes more usable and tolerable to the user."

    This test pins the WARNING-toast contract (a failure happened
    AND the local fallback fired) without depending on the
    transient pre-attempt INFO toast — the chain's grace window
    means a fast offline probe (AWS+MISSING) resolves before the
    pre-attempt toast is raised, which is intentional: we don't
    flash chrome at users on a fast-resolving boot.
    """
    import contextlib as _contextlib

    from aws_tui.infra.aws_session import TokenProbeResult, TokenState
    from aws_tui.infra.connection_resolver import Connection
    from aws_tui.ui.widgets.dual_pane import DualPane
    from aws_tui.vm.chrome.toast_vm import ToastLevel

    config_dir = _prep(tmp_path)
    ctx = build_app_context(config_dir=config_dir, cache_dir=tmp_path / "cache")

    fake_conn = Connection(
        name="dev-sso",
        kind="aws",
        region="us-east-1",
        source="auto-aws-profile",
        profile="dev-sso",
    )
    ctx.connection_resolver.list = lambda **_: [fake_conn]  # type: ignore[assignment,method-assign]
    ctx.aws_session.probe_token = lambda _c: TokenProbeResult(  # type: ignore[assignment,method-assign]
        state=TokenState.MISSING
    )

    app = AwsTuiApp(ctx)
    try:
        async with app.run_test() as pilot:
            # Drive boot WITHOUT the helper — the helper dismisses
            # boot-* toasts so test interactions aren't covered by
            # them, but here we want to inspect those exact toasts
            # before they're dismissed.
            await drain_workers(app)
            await pilot.pause()

            stack = ctx.root_vm.chrome.toast_stack
            ids = {t.model.id for t in stack.toasts}
            warning_levels = {
                t.model.level for t in stack.toasts if t.model.level is ToastLevel.WARNING
            }

            # Per-attempt failure toast raised AND chain's
            # local-fallback toast raised. Two WARNING entries with
            # distinct ids — the user sees "✗ dev-sso no AWS
            # credentials" then "All configured sources unavailable
            # — both panes fell back to local".
            assert any(i.startswith("boot-outcome-aws-dev-sso") for i in ids), ids
            assert "boot-fallback-local" in ids, ids
            assert warning_levels == {ToastLevel.WARNING}, warning_levels

            # And the panes are usable: both LocalFS.
            host = pilot.app.query_one("#content-host")
            assert len(host.query(DualPane)) == 1
            assert (fake_conn.kind, fake_conn.name) in ctx.unreachable_connections
    finally:
        with _contextlib.suppress(Exception):
            _dispose(ctx)


_ACTIVE_MINIO_TOML = (
    "[defaults]\n"
    'connection = "minio"\n\n'
    "[connections.minio]\n"
    'kind = "s3-compatible"\n'
    'endpoint_url = "http://127.0.0.1:9"\n'
    'region = "us-east-1"\n'
    'credentials = "env:SETTINGS_FLOW_MINIO_"\n'
)


def _active_minio_app(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, unreachable: str | None = None
) -> tuple[AwsTuiApp, object, list[str | None]]:
    """An app whose default source is ``minio``, with in-memory S3 storage.

    The returned list records the endpoint of every S3 provider the app builds.
    A provider for the ``unreachable`` endpoint fails every listing.
    """
    from aws_tui.demo.in_memory_fs import InMemoryFS
    from aws_tui.domain.filesystem import ProviderUnreachableError
    from aws_tui.infra.aws_session import TokenProbeResult

    class _Unreachable(InMemoryFS):
        async def list(self, path: object) -> object:
            raise ProviderUnreachableError("controlled unreachable endpoint")

    monkeypatch.setenv("SETTINGS_FLOW_MINIO_ACCESS_KEY_ID", "AKIATEST")
    monkeypatch.setenv("SETTINGS_FLOW_MINIO_SECRET_ACCESS_KEY", "SECRETTEST")
    config_dir = _prep(tmp_path, _ACTIVE_MINIO_TOML)
    ctx = build_app_context(config_dir=config_dir, cache_dir=tmp_path / "cache")
    ctx.aws_session.probe_token = lambda _c: TokenProbeResult(  # type: ignore[assignment,method-assign]
        state=TokenState.CONNECTED
    )
    endpoints: list[str | None] = []

    def _provider(connection: object) -> InMemoryFS:
        endpoint = getattr(connection, "endpoint_url", None)
        endpoints.append(endpoint)
        return _Unreachable() if endpoint == unreachable else InMemoryFS()

    service = ctx.registry.get("s3")
    service._s3_fs_factory = _provider  # type: ignore[attr-defined]
    local = tmp_path / "local"
    local.mkdir()
    service._local_root = local  # type: ignore[attr-defined]
    return AwsTuiApp(ctx), ctx, endpoints


@pytest.mark.asyncio
async def test_editing_the_active_connection_in_settings_applies_to_the_next_s3_view(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Settings replaces the file panes, so no pane rebinds after an edit there.

    The edit reached config.toml, but S3 rebuilt its panes from the connection
    that was active before the edit, so a new endpoint never took effect.
    """
    from dataclasses import replace

    from aws_tui.ui.widgets.dual_pane import DualPane
    from aws_tui.vm.nav_menu_vm import SETTINGS_NAV_ID

    app, ctx, endpoints = _active_minio_app(tmp_path, monkeypatch)
    try:
        async with app.run_test(size=(120, 40)) as pilot:
            await _await_boot(pilot, app)
            assert ctx.root_vm.active_connection.endpoint_url == "http://127.0.0.1:9"
            await pilot.press("comma")
            await _await_content_mount(app, SETTINGS_NAV_ID)

            entry = ctx.config_store.load().connections["minio"]
            await ctx.s3_connections_vm.update_async(
                "minio", replace(entry, endpoint_url="http://127.0.0.1:7777")
            )
            # The change message starts the reload worker before the save returns.
            await drain_workers(app)

            endpoints.clear()
            ctx.root_vm.services_menu.switch_service_command.execute("s3")
            await wait_until(
                lambda: (
                    ctx.root_vm.content_host.current_id == "s3"
                    and len(app.query_one("#content-host").query(DualPane)) == 1
                ),
                what="S3 to show the file panes again",
            )
            assert endpoints == ["http://127.0.0.1:7777"]
            assert ctx.root_vm.active_connection.endpoint_url == "http://127.0.0.1:7777"
    finally:
        _dispose(ctx)


@pytest.mark.asyncio
async def test_deleting_the_active_connection_in_settings_stops_s3_from_opening_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Settings delete of the active source must not leave S3 opening the deleted one."""
    from aws_tui.ui.widgets.first_run import FirstRunView
    from aws_tui.vm.nav_menu_vm import SETTINGS_NAV_ID

    app, ctx, endpoints = _active_minio_app(tmp_path, monkeypatch)
    try:
        async with app.run_test(size=(120, 40)) as pilot:
            await _await_boot(pilot, app)
            assert ctx.root_vm.active_connection.name == "minio"
            await pilot.press("comma")
            await _await_content_mount(app, SETTINGS_NAV_ID)

            await ctx.s3_connections_vm.remove_async("minio")
            await drain_workers(app)

            await wait_until(
                lambda: ctx.root_vm.active_connection is None,
                what="the deleted connection to stop being the active source",
            )
            endpoints.clear()
            # With no source left, S3 must not rebuild its panes from the deleted connection.
            ctx.root_vm.services_menu.switch_service_command.execute("s3")
            # S3 shows its setup screen, so a missing view cannot pass the endpoint check.
            await wait_until(
                lambda: len(app.query_one("#content-host").query(FirstRunView)) == 1,
                what="S3 to show its setup screen",
            )
            await drain_workers(app)
            assert "http://127.0.0.1:9" not in endpoints
    finally:
        _dispose(ctx)


@pytest.mark.asyncio
async def test_deleting_the_unreachable_default_source_in_settings_stops_the_s3_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After a local fallback, S3 retries the source that failed at startup.

    A Settings delete of that source must also stop the retry. Before, S3
    opened the deleted source again after the user chose another one.
    """
    from dataclasses import replace

    from aws_tui.ui.widgets.dual_pane import DualPane
    from aws_tui.ui.widgets.first_run import ConnectionChoice, FirstRunConnectionList
    from aws_tui.vm.nav_menu_vm import SETTINGS_NAV_ID

    app, ctx, endpoints = _active_minio_app(tmp_path, monkeypatch, unreachable="http://127.0.0.1:9")

    def s3_panes_from(endpoint: str) -> bool:
        return (
            ctx.root_vm.content_host.current_id == "s3"
            and len(app.query_one("#content-host").query(DualPane)) == 1
            and ctx.root_vm.active_connection is not None
            and ctx.root_vm.active_connection.endpoint_url == endpoint
        )

    try:
        async with app.run_test(size=(120, 40)) as pilot:
            await _await_boot(pilot, app)
            assert app.service_navigation.fallback_connection.name == "minio"
            await pilot.press("comma")
            await _await_content_mount(app, SETTINGS_NAV_ID)

            entry = ctx.config_store.load().connections["minio"]
            await ctx.s3_connections_vm.remove_async("minio")
            await drain_workers(app)
            assert app.service_navigation.fallback_connection is None

            # The user adds another source and opens it from the S3 setup screen.
            await ctx.s3_connections_vm.add_async(
                replace(entry, name="minio-b", endpoint_url="http://127.0.0.1:8")
            )
            ctx.root_vm.services_menu.switch_service_command.execute("s3")
            await wait_until(
                lambda: any(c.connection_name == "minio-b" for c in app.query(ConnectionChoice)),
                what="the S3 setup screen to offer the new source",
            )
            # The setup screen disables its choices until its discovery worker ends.
            await drain_workers(app)
            # Enter on the choice posts this message.
            app.query_one(FirstRunConnectionList).post_message(
                FirstRunConnectionList.ConnectionSelected("minio-b")
            )
            await wait_until(
                lambda: s3_panes_from("http://127.0.0.1:8"),
                what="S3 to open the new source",
            )

            await pilot.press("comma")
            await _await_content_mount(app, SETTINGS_NAV_ID)
            endpoints.clear()
            ctx.root_vm.services_menu.switch_service_command.execute("s3")
            await wait_until(
                lambda: s3_panes_from("http://127.0.0.1:8"),
                what="S3 to show the new source again",
            )
            await drain_workers(app)
            assert "http://127.0.0.1:9" not in endpoints
    finally:
        _dispose(ctx)


def _gate_settings_reads(
    monkeypatch: pytest.MonkeyPatch,
    ctx: object,
    *,
    error: Exception | None = None,
    release: threading.Event | None = None,
) -> threading.Event:
    """Control the read that carries a Settings edit of ``minio`` into the active source.

    That read runs off the event loop. It raises ``error``, or it waits for
    ``release``. Reads on the event loop are not changed. The returned event
    is set when the read starts.
    """
    resolver = ctx.connection_resolver  # type: ignore[attr-defined]
    original = resolver.resolve
    reading = threading.Event()

    def resolve(name: str) -> object:
        if name == "minio" and threading.current_thread() is not threading.main_thread():
            reading.set()
            if error is not None:
                raise error
            if release is not None:
                release.wait(EVENT_TIMEOUT_SECONDS)
        return original(name)

    monkeypatch.setattr(resolver, "resolve", resolve)
    return reading


async def _edit_minio_endpoint(ctx: object, endpoint: str) -> None:
    from dataclasses import replace

    vm = ctx.s3_connections_vm  # type: ignore[attr-defined]
    entry = ctx.config_store.load().connections["minio"]  # type: ignore[attr-defined]
    await vm.update_async("minio", replace(entry, endpoint_url=endpoint))


@pytest.mark.asyncio
async def test_a_settings_edit_whose_connection_cannot_be_read_says_so_and_keeps_the_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A locked keychain or a corrupt config.toml must not end the app after a Settings edit."""
    from aws_tui.vm.nav_menu_vm import SETTINGS_NAV_ID

    app, ctx, _endpoints = _active_minio_app(tmp_path, monkeypatch)
    try:
        async with app.run_test(size=(120, 40)) as pilot:
            await _await_boot(pilot, app)
            await pilot.press("comma")
            await _await_content_mount(app, SETTINGS_NAV_ID)
            before = ctx.root_vm.active_connection
            reading = _gate_settings_reads(
                monkeypatch, ctx, error=RuntimeError("keychain is locked")
            )

            await _edit_minio_endpoint(ctx, "http://127.0.0.1:7777")
            await drain_workers(app)

            assert reading.is_set()
            texts = {
                toast.model.id: toast.model.text for toast in ctx.root_vm.chrome.toast_stack.toasts
            }
            assert "could not read connection 'minio'" in texts.get("pane-rebind-minio", "")
            assert ctx.root_vm.active_connection is before
            assert app.is_running
    finally:
        _dispose(ctx)


@pytest.mark.asyncio
async def test_a_settings_edit_of_a_connection_deleted_before_its_read_changes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The delete that follows the edit owns the change, so the edit read stays silent."""
    from aws_tui.infra.connection_resolver import ConnectionNotFound
    from aws_tui.vm.nav_menu_vm import SETTINGS_NAV_ID

    app, ctx, _endpoints = _active_minio_app(tmp_path, monkeypatch)
    try:
        async with app.run_test(size=(120, 40)) as pilot:
            await _await_boot(pilot, app)
            await pilot.press("comma")
            await _await_content_mount(app, SETTINGS_NAV_ID)
            before = ctx.root_vm.active_connection
            reading = _gate_settings_reads(monkeypatch, ctx, error=ConnectionNotFound("minio"))

            await _edit_minio_endpoint(ctx, "http://127.0.0.1:7777")
            await drain_workers(app)

            assert reading.is_set()
            ids = {toast.model.id for toast in ctx.root_vm.chrome.toast_stack.toasts}
            assert "pane-rebind-minio" not in ids
            assert ctx.root_vm.active_connection is before
            assert app.is_running
    finally:
        _dispose(ctx)


@pytest.mark.asyncio
async def test_a_settings_edit_read_does_not_replace_a_source_chosen_during_the_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The edit read can wait for a keychain unlock. A newer source must win over its result."""
    from dataclasses import replace

    from aws_tui.vm.nav_menu_vm import SETTINGS_NAV_ID

    app, ctx, _endpoints = _active_minio_app(tmp_path, monkeypatch)
    release = threading.Event()
    try:
        async with app.run_test(size=(120, 40)) as pilot:
            await _await_boot(pilot, app)
            await pilot.press("comma")
            await _await_content_mount(app, SETTINGS_NAV_ID)
            reading = _gate_settings_reads(monkeypatch, ctx, release=release)

            await _edit_minio_endpoint(ctx, "http://127.0.0.1:7777")
            await wait_until(reading.is_set, what="the edit read to start")
            newer = replace(
                ctx.root_vm.active_connection, name="minio-b", endpoint_url="http://127.0.0.1:8"
            )
            ctx.root_vm.refresh_connection_state(newer, TokenState.CONNECTED)
            release.set()
            await drain_workers(app)

            assert ctx.root_vm.active_connection is newer
    finally:
        release.set()
        _dispose(ctx)


@pytest.mark.asyncio
async def test_a_settings_edit_read_does_not_change_the_source_of_panes_opened_during_the_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """S3 can open its panes while the edit read waits for a keychain unlock.

    The active source must then stay the one those panes use.
    """
    from aws_tui.ui.widgets.dual_pane import DualPane
    from aws_tui.vm.nav_menu_vm import SETTINGS_NAV_ID

    app, ctx, endpoints = _active_minio_app(tmp_path, monkeypatch)
    release = threading.Event()
    try:
        async with app.run_test(size=(120, 40)) as pilot:
            await _await_boot(pilot, app)
            await pilot.press("comma")
            await _await_content_mount(app, SETTINGS_NAV_ID)
            reading = _gate_settings_reads(monkeypatch, ctx, release=release)

            await _edit_minio_endpoint(ctx, "http://127.0.0.1:7777")
            await wait_until(reading.is_set, what="the edit read to start")
            endpoints.clear()
            ctx.root_vm.services_menu.switch_service_command.execute("s3")
            await wait_until(
                lambda: (
                    ctx.root_vm.content_host.current_id == "s3"
                    and len(app.query_one("#content-host").query(DualPane)) == 1
                    and bool(endpoints)
                ),
                what="S3 to open its panes during the edit read",
            )
            release.set()
            await drain_workers(app)

            assert ctx.root_vm.active_connection.endpoint_url == endpoints[-1]
    finally:
        release.set()
        _dispose(ctx)


@pytest.mark.asyncio
async def test_a_settings_fix_to_an_unreachable_default_source_applies_to_the_s3_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After a local fallback, S3 retries the source that failed at startup.

    The retry used the source as it was before the edit in Settings, so a
    corrected endpoint failed again and the panes stayed local.
    """
    from dataclasses import replace

    from aws_tui.ui.widgets.dual_pane import DualPane
    from aws_tui.vm.nav_menu_vm import SETTINGS_NAV_ID

    app, ctx, endpoints = _active_minio_app(tmp_path, monkeypatch, unreachable="http://127.0.0.1:9")
    try:
        async with app.run_test(size=(120, 40)) as pilot:
            await _await_boot(pilot, app)
            assert app.service_navigation.local_fallback
            await pilot.press("comma")
            await _await_content_mount(app, SETTINGS_NAV_ID)

            entry = ctx.config_store.load().connections["minio"]
            await ctx.s3_connections_vm.update_async(
                "minio", replace(entry, endpoint_url="http://127.0.0.1:7777")
            )
            # The change message starts the reload worker before the save returns.
            await drain_workers(app)

            endpoints.clear()
            ctx.root_vm.services_menu.switch_service_command.execute("s3")
            await wait_until(
                lambda: (
                    ctx.root_vm.content_host.current_id == "s3"
                    and len(app.query_one("#content-host").query(DualPane)) == 1
                ),
                what="S3 to show the file panes again",
            )
            await drain_workers(app)
            assert endpoints == ["http://127.0.0.1:7777"]
            assert not app.service_navigation.local_fallback
    finally:
        _dispose(ctx)
