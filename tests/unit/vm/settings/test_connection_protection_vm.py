from dataclasses import replace

import pytest
from vmx import NULL_DISPATCHER, MessageHub

from aws_tui.infra.config_store import ConfigStore, ConnectionEntry
from aws_tui.infra.connection_resolver import ConnectionResolver
from aws_tui.vm.settings.s3_connections_vm import S3ConnectionsVM


@pytest.mark.asyncio
async def test_all_connection_policies_can_be_saved_without_reading_secrets(tmp_path):
    from aws_tui.vm.settings.connection_protection_vm import ConnectionProtectionVM

    store = ConfigStore(path=tmp_path / "config.toml")
    store.add_connection(
        ConnectionEntry(
            name="objects",
            kind="s3-compatible",
            endpoint_url="https://objects.example.test",
            credentials="env:SYNTHETIC_",
        )
    )
    aws_config = tmp_path / "aws-config"
    aws_config.write_text("[profile discovered]\nregion=us-west-2\n")
    resolver = ConnectionResolver(
        config_store=store, aws_config_path=aws_config, aws_credentials_path=tmp_path / "absent"
    )
    hub = MessageHub()
    vm = ConnectionProtectionVM(config=store, resolver=resolver, hub=hub)
    rows = await vm.rows()
    assert [c.name for c in rows] == ["objects", "discovered"]
    for row in rows:
        await vm.set_protected(row, True)
    assert all(c.protected for c in await vm.rows())
    entries = store.load().connections
    assert entries["objects"].credentials == "env:SYNTHETIC_"
    assert entries["discovered"].profile == "discovered"


@pytest.mark.asyncio
async def test_policy_edit_rejects_stale_source_and_demo_writes(tmp_path):
    from aws_tui.vm.settings.connection_protection_vm import ConnectionProtectionVM

    store = ConfigStore(path=tmp_path / "config.toml")
    store.add_connection(ConnectionEntry(name="saved", kind="aws", region="us-east-1"))
    resolver = ConnectionResolver(
        config_store=store,
        aws_config_path=tmp_path / "absent",
        aws_credentials_path=tmp_path / "absent",
    )
    vm = ConnectionProtectionVM(config=store, resolver=resolver, hub=MessageHub())
    row = (await vm.rows())[0]
    store.update_connection("saved", replace(store.load().connections["saved"], region="eu-west-1"))
    with pytest.raises(ValueError, match="changed"):
        await vm.set_protected(row, True)
    readonly = ConnectionProtectionVM(
        config=ConfigStore(path=store.path, read_only=True), resolver=resolver, hub=MessageHub()
    )
    with pytest.raises(ValueError, match="demo"):
        await readonly.set_protected((await readonly.rows())[0], True)
    assert store.load().connections["saved"].protected is False


def test_credential_edit_preserves_separately_managed_protection(tmp_path):
    store = ConfigStore(path=tmp_path / "config.toml")
    original = ConnectionEntry(
        name="objects",
        kind="s3-compatible",
        endpoint_url="https://objects.example.test",
        credentials="static",
        access_key_id="synthetic",
        secret_access_key="synthetic",
        protected=True,
    )
    store.add_connection(original)
    resolver = ConnectionResolver(
        config_store=store,
        aws_config_path=tmp_path / "absent",
        aws_credentials_path=tmp_path / "absent",
    )
    vm = S3ConnectionsVM(
        config_store=store, resolver=resolver, hub=MessageHub(), dispatcher=NULL_DISPATCHER
    )
    vm.update(
        "objects", replace(original, endpoint_url="https://other.example.test", protected=False)
    )
    assert store.load().connections["objects"].protected is True


async def test_cancelled_protection_write_still_publishes_the_change_that_landed(tmp_path):
    """A worker thread cannot be stopped, so a cancelled caller lets the write land.

    Before, the cancellation skipped the publish, so protection stayed stale in
    the panes. Now the VM waits for the write, publishes it, then passes the
    cancellation on.
    """
    import asyncio
    import threading

    from aws_tui.vm.messages import ConnectionProtectionChangedMessage
    from aws_tui.vm.settings.connection_protection_vm import ConnectionProtectionVM
    from tests.helpers import wait_until

    started = threading.Event()
    release = threading.Event()

    class _GatedStore(ConfigStore):
        gated = False

        def update_connection(self, name, entry):
            if self.gated:
                started.set()
                assert release.wait(10), "the test never released the write"
            super().update_connection(name, entry)

    store = _GatedStore(path=tmp_path / "config.toml")
    store.add_connection(ConnectionEntry(name="saved", kind="aws", region="us-east-1"))
    resolver = ConnectionResolver(
        config_store=store,
        aws_config_path=tmp_path / "absent",
        aws_credentials_path=tmp_path / "absent",
    )
    hub = MessageHub()
    published = []
    hub.messages.subscribe(published.append)
    vm = ConnectionProtectionVM(config=store, resolver=resolver, hub=hub)
    row = (await vm.rows())[0]
    store.gated = True
    try:
        task = asyncio.create_task(vm.set_protected(row, True))
        await wait_until(started.is_set, what="the config write started")

        task.cancel()
        await asyncio.sleep(0)
        release.set()

        with pytest.raises(asyncio.CancelledError):
            await task
        changes = [m for m in published if isinstance(m, ConnectionProtectionChangedMessage)]
        assert [(m.connection.name, m.connection.protected) for m in changes] == [("saved", True)]
        assert store.load().connections["saved"].protected is True
    finally:
        release.set()


async def test_a_connection_list_change_asks_the_protection_view_for_new_rows(tmp_path):
    """A connection added in the S3 section of Settings never reached the protection list."""
    from aws_tui.vm.settings.connection_protection_vm import ConnectionProtectionVM
    from tests.helpers import record_properties

    store = ConfigStore(path=tmp_path / "config.toml")
    store.add_connection(ConnectionEntry(name="saved", kind="aws", region="us-east-1"))
    resolver = ConnectionResolver(
        config_store=store,
        aws_config_path=tmp_path / "absent",
        aws_credentials_path=tmp_path / "absent",
    )
    hub = MessageHub()
    protection = ConnectionProtectionVM(config=store, resolver=resolver, hub=hub)
    connections = S3ConnectionsVM(
        config_store=store, resolver=resolver, hub=hub, dispatcher=NULL_DISPATCHER
    )

    with record_properties(protection) as events:
        connections.add(
            ConnectionEntry(
                name="objects",
                kind="s3-compatible",
                endpoint_url="https://objects.example.test",
                credentials="env:SYNTHETIC_",
            )
        )

    assert events == ["rows"]
    assert [row.name for row in await protection.rows()] == ["saved", "objects"]
