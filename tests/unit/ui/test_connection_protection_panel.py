import asyncio

import pytest
import reactivex
from textual.app import App, ComposeResult
from textual.widgets import Button
from vmx import MessageHub

from aws_tui.infra.config_store import ConfigStore, ConnectionEntry
from aws_tui.infra.connection_resolver import ConnectionResolver
from tests.helpers import drain_workers, focus_and_settle, wait_until


@pytest.mark.asyncio
async def test_settings_policy_control_persists_and_can_be_reversed(tmp_path):
    from aws_tui.ui.widgets.settings.connection_protection_panel import ConnectionProtectionPanel
    from aws_tui.vm.settings.connection_protection_vm import ConnectionProtectionVM

    store = ConfigStore(path=tmp_path / "config.toml")
    store.add_connection(ConnectionEntry(name="synthetic", kind="aws", region="us-east-1"))
    resolver = ConnectionResolver(
        config_store=store,
        aws_config_path=tmp_path / "absent",
        aws_credentials_path=tmp_path / "absent",
    )
    vm = ConnectionProtectionVM(config=store, resolver=resolver, hub=MessageHub())
    panel = ConnectionProtectionPanel(vm=vm)

    class Host(App):
        def compose(self) -> ComposeResult:
            yield panel

    async with Host().run_test() as pilot:
        await wait_until(lambda: len(panel.query(Button)) == 1, what="policy row")
        button = panel.query_one(Button)
        await wait_until(lambda: button.is_mounted, what="policy control mounted")
        await focus_and_settle(button, require_focusable=True)
        await pilot.press("enter")
        await wait_until(
            lambda: store.load().connections["synthetic"].protected, what="policy persisted"
        )
        await wait_until(lambda: not panel.disabled, what="policy save complete")
        assert panel.query_one(Button) is button
        await wait_until(
            lambda: not button.has_class("-active"), what="policy button ready for second press"
        )
        await pilot.pause()
        assert await pilot.click("#connection-protection-0")
        await wait_until(
            lambda: not store.load().connections["synthetic"].protected, what="policy disabled"
        )


@pytest.mark.asyncio
async def test_keyboard_toggle_keeps_the_focus_on_the_policy_button(tmp_path):
    """Enter toggles protection and Enter again reverses it, without the mouse."""
    from aws_tui.ui.widgets.settings.connection_protection_panel import ConnectionProtectionPanel
    from aws_tui.vm.settings.connection_protection_vm import ConnectionProtectionVM

    store = ConfigStore(path=tmp_path / "config.toml")
    store.add_connection(ConnectionEntry(name="synthetic", kind="aws", region="us-east-1"))
    resolver = ConnectionResolver(
        config_store=store,
        aws_config_path=tmp_path / "absent",
        aws_credentials_path=tmp_path / "absent",
    )
    vm = ConnectionProtectionVM(config=store, resolver=resolver, hub=MessageHub())
    panel = ConnectionProtectionPanel(vm=vm)

    class Host(App):
        def compose(self) -> ComposeResult:
            yield panel

    async with Host().run_test() as pilot:
        await wait_until(
            lambda: any(b.is_mounted for b in panel.query(Button)), what="policy row mounted"
        )
        button = panel.query_one(Button)
        await focus_and_settle(button, require_focusable=True)
        await pilot.press("enter")
        await wait_until(
            lambda: store.load().connections["synthetic"].protected, what="policy persisted"
        )
        await wait_until(lambda: not panel.disabled, what="policy save complete")
        await wait_until(lambda: button.has_focus, what="focus back on the policy button")
        # Textual ignores Enter on a button during its 0.2 s press animation.
        await wait_until(lambda: not button.has_class("-active"), what="press animation over")
        await pilot.press("enter")
        await wait_until(
            lambda: not store.load().connections["synthetic"].protected,
            what="second Enter reverses the policy",
        )
        await drain_workers(pilot.app)


@pytest.mark.asyncio
@pytest.mark.parametrize("fails", [False, True])
async def test_a_policy_read_that_outlives_the_panel_children_does_not_end_the_app(fails):
    """Leaving Settings removes the children before the panel's lifecycle flags
    change, so the late worker raised NoMatches and closed the app."""
    from aws_tui.ui.widgets.settings.connection_protection_panel import ConnectionProtectionPanel

    started, release, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()

    class SlowPolicies:
        read_only = False
        on_property_changed = reactivex.never()

        async def rows(self):
            started.set()
            await release.wait()
            finished.set()
            if fails:
                raise OSError("unreadable")
            return ()

    panel = ConnectionProtectionPanel(vm=SlowPolicies())

    class Host(App):
        def compose(self) -> ComposeResult:
            yield panel

    app = Host()
    async with app.run_test() as pilot:
        await wait_until(started.is_set, what="policy read started")
        await panel.remove_children()
        assert panel.is_mounted
        release.set()
        await wait_until(finished.is_set, what="late policy read")
        await drain_workers(app)
        await pilot.pause()


@pytest.mark.asyncio
async def test_a_connection_list_change_reloads_the_policy_rows(tmp_path):
    """The rows loaded only on mount and after the panel's own save, so a
    connection added, edited or removed elsewhere in Settings never showed."""
    from textual.widgets import Static

    from aws_tui.ui.widgets.settings.connection_protection_panel import ConnectionProtectionPanel
    from aws_tui.vm.messages import ConnectionListChangedMessage
    from aws_tui.vm.settings.connection_protection_vm import ConnectionProtectionVM

    store = ConfigStore(path=tmp_path / "config.toml")
    store.add_connection(ConnectionEntry(name="synthetic", kind="aws", region="us-east-1"))
    resolver = ConnectionResolver(
        config_store=store,
        aws_config_path=tmp_path / "absent",
        aws_credentials_path=tmp_path / "absent",
    )
    hub = MessageHub()
    panel = ConnectionProtectionPanel(
        vm=ConnectionProtectionVM(config=store, resolver=resolver, hub=hub)
    )

    class Host(App):
        def compose(self) -> ComposeResult:
            yield panel

    async with Host().run_test() as pilot:
        await wait_until(lambda: len(panel.query(Button)) == 1, what="policy row")
        store.add_connection(ConnectionEntry(name="second", kind="aws", region="eu-west-1"))
        hub.send(ConnectionListChangedMessage(names=("second",), change="added"))
        await wait_until(lambda: len(panel.query(Button)) == 2, what="added connection row")
        labels = " ".join(str(label.render()) for label in panel.query(Static))
        assert "second · aws · eu-west-1 · Unprotected" in labels
        await drain_workers(pilot.app)
