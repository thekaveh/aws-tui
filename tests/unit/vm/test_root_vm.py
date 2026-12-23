"""Tests for the RootVM."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from types import SimpleNamespace

import pytest
from vmx import NULL_DISPATCHER, ComponentVM, ConstructionStatus

from aws_tui.infra.aws_session import TokenState
from aws_tui.infra.connection_resolver import Connection
from aws_tui.infra.keymap_store import KeymapStore
from aws_tui.infra.log_sink import LogSink
from aws_tui.infra.theme_store import ThemeStore
from aws_tui.vm.messages import ConnectionChangedMessage
from aws_tui.vm.root_vm import RootVM
from aws_tui.vm.services_protocol import ServiceDescriptor, ServiceRegistry
from tests.helpers import EVENT_TIMEOUT_SECONDS, temporary_directory


class _FakeService:
    def __init__(self, id_: str, *, accepts_aws: bool = True, accepts_s3: bool = True) -> None:
        self.descriptor = ServiceDescriptor(id=id_, label=id_.upper(), icon="x")
        self.constructed: list[ComponentVM] = []
        self._accepts_aws = accepts_aws
        self._accepts_s3 = accepts_s3

    def supports(self, connection: Connection) -> bool:
        if connection.kind == "aws":
            return self._accepts_aws
        if connection.kind == "s3-compatible":
            return self._accepts_s3
        return False

    def build_vm(self, connection: Connection) -> ComponentVM:
        vm = (
            ComponentVM.builder().name(f"content.{self.descriptor.id}").with_null_services().build()
        )
        self.constructed.append(vm)
        return vm


class _FailingVM:
    def __init__(self) -> None:
        self.disposed = False

    def construct(self) -> None:
        raise RuntimeError("candidate construction failed")

    def dispose(self) -> None:
        self.disposed = True


class _FailingService(_FakeService):
    def __init__(self, id_: str, *, fail_during: str) -> None:
        super().__init__(id_)
        self._fail_during = fail_during
        self.failed_vm: _FailingVM | None = None

    def build_vm(self, connection: Connection) -> ComponentVM | _FailingVM:
        if self._fail_during == "build":
            raise RuntimeError("candidate build failed")
        self.failed_vm = _FailingVM()
        return self.failed_vm


def _aws_conn(name: str = "kaveh-dev") -> Connection:
    return Connection(
        name=name,
        kind="aws",
        region="us-east-1",
        source="config",
        profile=name,
    )


def _minio_conn() -> Connection:
    return Connection(
        name="minio-local",
        kind="s3-compatible",
        region="us-east-1",
        source="config",
        endpoint_url="http://localhost:9000",
    )


def _build_root(*services: _FakeService, tmp_path_factory: object = None) -> RootVM:

    registry = ServiceRegistry()
    for s in services:
        registry.register(s)
    log_dir = temporary_directory("awsTuiTest-log-")
    from pathlib import Path

    root = RootVM(
        registry=registry,
        keymap=KeymapStore(),
        theme=ThemeStore(),
        log=LogSink(base_dir=Path(log_dir)),
        dispatcher=NULL_DISPATCHER,
    )
    root.construct()
    return root


def test_root_constructs_three_aggregates() -> None:
    root = _build_root()
    assert root.services_menu is not None
    assert root.content_host is not None
    assert root.chrome is not None
    root.dispose()


async def test_switch_connection_updates_connection_and_menu() -> None:
    s3 = _FakeService("s3")
    ec2 = _FakeService("ec2", accepts_s3=False)
    root = _build_root(s3, ec2)
    await root.switch_connection_with(_aws_conn(), TokenState.CONNECTED)
    assert root.active_connection == _aws_conn()
    ids = {item.model.id for item in root.services_menu.items}
    assert ids == {"s3", "ec2", "settings"}
    root.dispose()


async def test_refresh_connection_state_preserves_hosted_content() -> None:
    s3 = _FakeService("s3")
    root = _build_root(s3)
    original = _aws_conn("engineering")
    await root.switch_connection_with(original, TokenState.EXPIRED)
    await root.switch_service("s3")
    hosted = root.content_host.current
    assert isinstance(hosted, ComponentVM)

    messages: list[ConnectionChangedMessage] = []

    def capture(message: object) -> None:
        if isinstance(message, ConnectionChangedMessage):
            messages.append(message)

    subscription = root.message_hub.messages.subscribe(on_next=capture)
    refreshed = Connection(
        name=original.name,
        kind=original.kind,
        region=original.region,
        source=original.source,
        profile=original.profile,
        session_token="refreshed-session-token",
    )

    root.refresh_connection_state(refreshed, TokenState.CONNECTED)

    assert root.active_connection is refreshed
    assert root.active_auth_state is TokenState.CONNECTED
    assert root.content_host.current is hosted
    assert root.content_host.current_id == "s3"
    assert hosted.status is ConstructionStatus.CONSTRUCTED
    assert root.services_menu.selected_id == "s3"
    assert messages == [
        ConnectionChangedMessage(connection=refreshed, auth_state=TokenState.CONNECTED)
    ]
    subscription.dispose()
    root.dispose()


async def test_switch_connection_to_s3_collapses_menu() -> None:
    s3 = _FakeService("s3")
    ec2 = _FakeService("ec2", accepts_s3=False)
    root = _build_root(s3, ec2)
    await root.switch_connection_with(_minio_conn(), TokenState.CONNECTED)
    ids = {item.model.id for item in root.services_menu.items}
    assert ids == {"s3", "settings"}
    root.dispose()


async def test_switch_service_builds_and_hosts() -> None:
    s3 = _FakeService("s3")
    ec2 = _FakeService("ec2", accepts_s3=False)
    root = _build_root(s3, ec2)
    await root.switch_connection_with(_aws_conn(), TokenState.CONNECTED)
    await root.switch_service("ec2")
    assert root.content_host.current_id == "ec2"
    assert ec2.constructed
    assert ec2.constructed[0].is_constructed
    root.dispose()


async def test_adopt_prepared_service_vm_updates_connection_without_rebuilding() -> None:
    service = _FakeService("athena", accepts_s3=False)
    root = _build_root(service)
    original = _aws_conn("engineering")
    refreshed = Connection(
        name=original.name,
        kind=original.kind,
        region=original.region,
        source=original.source,
        profile=original.profile,
        session_token="rotated",
    )
    await root.switch_connection_with(original, TokenState.EXPIRED)
    await root.switch_service("athena")
    candidate = root.build_service_vm("athena", refreshed)
    candidate.construct()  # type: ignore[attr-defined]

    await root.adopt_prepared_service_vm(
        refreshed,
        TokenState.CONNECTED,
        "athena",
        candidate,
    )

    assert root.active_connection is refreshed
    assert root.active_auth_state is TokenState.CONNECTED
    assert root.content_host.current is candidate
    assert root.content_host.current_id == "athena"
    assert len(service.constructed) == 2
    root.dispose()


async def test_cancelled_switch_disposes_unadopted_vm() -> None:
    s3 = _FakeService("s3")
    root = _build_root(s3)
    await root.switch_connection_with(_aws_conn(), TokenState.CONNECTED)
    await root.content_host._swap_lock.acquire()  # type: ignore[attr-defined]
    switch = asyncio.create_task(root.switch_service("s3"))
    await asyncio.sleep(0)
    switch.cancel()
    with pytest.raises(asyncio.CancelledError):
        await switch
    root.content_host._swap_lock.release()  # type: ignore[attr-defined]

    assert s3.constructed[0].status is ConstructionStatus.DISPOSED
    root.dispose()


async def test_shutdown_failure_disposes_candidate_exactly_once() -> None:
    class _LifecycleVM:
        def __init__(self, *, shutdown_error: bool = False) -> None:
            self.shutdown_error = shutdown_error
            self.dispose_calls = 0

        def construct(self) -> None:
            pass

        async def shutdown(self) -> None:
            if self.shutdown_error:
                raise RuntimeError("outgoing shutdown failed")

        def dispose(self) -> None:
            self.dispose_calls += 1

    class _LifecycleService(_FakeService):
        def __init__(self, id_: str, vm: _LifecycleVM) -> None:
            super().__init__(id_)
            self.vm = vm

        def build_vm(self, connection: Connection) -> _LifecycleVM:
            del connection
            return self.vm

    outgoing = _LifecycleVM(shutdown_error=True)
    candidate = _LifecycleVM()
    old_service = _LifecycleService("old", outgoing)
    new_service = _LifecycleService("new", candidate)
    root = _build_root(old_service, new_service)
    await root.switch_connection_with(_aws_conn(), TokenState.CONNECTED)
    await root.switch_service("old")

    with pytest.raises(RuntimeError, match="outgoing shutdown failed"):
        await root.switch_service("new")

    assert root.content_host.current is outgoing
    assert root.services_menu.selected_id == "old"
    assert candidate.dispose_calls == 1
    root.dispose()


async def test_switch_service_same_id_is_noop() -> None:
    s3 = _FakeService("s3")
    root = _build_root(s3)
    await root.switch_connection_with(_aws_conn(), TokenState.CONNECTED)
    await root.switch_service("s3")
    first_vm = root.content_host.current
    await root.switch_service("s3")
    assert root.content_host.current is first_vm
    # Service is asked to build_vm only once.
    assert len(s3.constructed) == 1
    root.dispose()


async def test_switch_service_replaces_old_content() -> None:
    s3 = _FakeService("s3")
    ec2 = _FakeService("ec2")
    root = _build_root(s3, ec2)
    await root.switch_connection_with(_aws_conn(), TokenState.CONNECTED)
    await root.switch_service("s3")
    s3_vm = s3.constructed[0]
    await root.switch_service("ec2")
    assert s3_vm.status == ConstructionStatus.DISPOSED
    assert root.content_host.current_id == "ec2"
    root.dispose()


async def test_switch_connection_disposes_active_service_content() -> None:
    s3 = _FakeService("s3")
    root = _build_root(s3)
    await root.switch_connection_with(_aws_conn(), TokenState.CONNECTED)
    await root.switch_service("s3")
    first_vm = s3.constructed[0]
    await root.switch_connection_with(_aws_conn("kaveh-prod"), TokenState.CONNECTED)
    assert first_vm.status == ConstructionStatus.DISPOSED
    assert root.content_host.current is None
    root.dispose()


async def test_switch_connection_and_service_rebuilds_same_service() -> None:
    emr = _FakeService("emr-serverless", accepts_s3=False)
    root = _build_root(emr)
    dev = _aws_conn("dev")
    prod = _aws_conn("prod")

    await root.switch_connection_with(dev, TokenState.CONNECTED)
    await root.switch_service("emr-serverless")
    old_vm = root.content_host.current

    await root.switch_connection_and_service(
        prod,
        TokenState.CONNECTED,
        "emr-serverless",
    )

    assert old_vm is not None
    assert old_vm.status == ConstructionStatus.DISPOSED
    assert root.active_connection == prod
    assert root.active_auth_state is TokenState.CONNECTED
    assert root.content_host.current_id == "emr-serverless"
    assert len(emr.constructed) == 2
    root.dispose()


async def test_switch_connection_and_service_prepares_constructed_candidate() -> None:
    target = _FakeService("target")
    root = _build_root(target)
    prepared: list[object] = []

    await root.switch_connection_and_service(
        _aws_conn("prod"),
        TokenState.CONNECTED,
        "target",
        prepare_vm=prepared.append,
    )

    assert prepared == [root.content_host.current]
    candidate = prepared[0]
    assert isinstance(candidate, ComponentVM)
    assert candidate.is_constructed
    root.dispose()


async def test_atomic_switch_never_publishes_new_content_with_old_connection() -> None:
    stable = _FakeService("stable")
    target = _FakeService("target")
    root = _build_root(stable, target)
    dev = _aws_conn("dev")
    prod = _aws_conn("prod")
    await root.switch_connection_with(dev, TokenState.CONNECTED)
    await root.switch_service("stable")

    observed: list[tuple[Connection | None, TokenState | None]] = []

    def capture_state(_message: object) -> None:
        if root.content_host.current_id == "target":
            observed.append((root.active_connection, root.active_auth_state))

    subscription = root.message_hub.messages.subscribe(on_next=capture_state)
    await root.switch_connection_and_service(prod, TokenState.EXPIRED, "target")
    subscription.dispose()

    assert observed
    assert observed == [(prod, TokenState.EXPIRED)] * len(observed)
    root.dispose()


async def test_atomic_switch_rejects_unsupported_connection_before_disposal() -> None:
    emr = _FakeService("emr-serverless", accepts_s3=False)
    root = _build_root(emr)
    await root.switch_connection_with(_aws_conn(), TokenState.CONNECTED)
    await root.switch_service("emr-serverless")
    old_vm = root.content_host.current

    with pytest.raises(RuntimeError, match="does not support"):
        await root.switch_connection_and_service(
            _minio_conn(),
            TokenState.CONNECTED,
            "emr-serverless",
        )

    assert root.content_host.current is old_vm
    root.dispose()


@pytest.mark.parametrize("fail_during", ["build", "construct"])
async def test_atomic_switch_preserves_state_on_candidate_failure(fail_during: str) -> None:
    stable = _FakeService("stable")
    failing = _FailingService("failing", fail_during=fail_during)
    root = _build_root(stable, failing)
    original_connection = _aws_conn("dev")
    original_auth = TokenState.CONNECTED
    await root.switch_connection_with(original_connection, original_auth)
    await root.switch_service("stable")
    original_content = root.content_host.current

    expected = (
        "candidate build failed" if fail_during == "build" else "candidate construction failed"
    )
    with pytest.raises(RuntimeError, match=expected):
        await root.switch_connection_and_service(
            _aws_conn("prod"),
            TokenState.EXPIRED,
            "failing",
        )

    assert root.active_connection == original_connection
    assert root.active_auth_state is original_auth
    assert root.content_host.current is original_content
    assert root.services_menu.selected_id == "stable"
    if failing.failed_vm is not None:
        assert failing.failed_vm.disposed
    root.dispose()


async def test_failed_initial_service_adoption_clears_tentative_selection() -> None:
    failing = _FailingService("failing", fail_during="construct")
    root = _build_root(failing)
    await root.switch_connection_with(_aws_conn(), TokenState.CONNECTED)

    with pytest.raises(RuntimeError, match="candidate construction failed"):
        await root.switch_service("failing")

    assert root.content_host.current is None
    assert root.services_menu.selected_id is None
    assert failing.failed_vm is not None
    assert failing.failed_vm.disposed
    root.dispose()


async def test_switch_service_unknown_id_raises() -> None:
    from aws_tui.vm.services_protocol import ServiceNotFound

    root = _build_root(_FakeService("s3"))
    await root.switch_connection_with(_aws_conn(), TokenState.CONNECTED)
    with pytest.raises(ServiceNotFound):
        await root.switch_service("does-not-exist")
    root.dispose()


async def test_switch_theme_publishes_message() -> None:
    root = _build_root()
    seen: list[str] = []
    from aws_tui.vm.messages import ThemeChangedMessage

    sub = root.message_hub.messages.subscribe(
        on_next=lambda m: seen.append(m.name) if isinstance(m, ThemeChangedMessage) else None
    )
    await root.switch_theme("voidline")
    sub.dispose()
    assert "voidline" in seen
    root.dispose()


def test_unexpected_service_failure_is_logged_with_active_source() -> None:
    from aws_tui.vm.messages import ServiceOperationFailedMessage

    root = _build_root()
    entries: list[tuple[str, dict[str, object]]] = []
    root._connection = _aws_conn("prod")  # type: ignore[attr-defined]
    root._log = SimpleNamespace(  # type: ignore[attr-defined]
        error=lambda event, **fields: entries.append((event, fields))
    )

    root.message_hub.send(
        ServiceOperationFailedMessage.from_error(
            service="athena",
            operation="list_catalogs",
            error=RuntimeError("Authorization: Bearer TOP_SECRET"),
        )
    )

    assert entries == [
        (
            "service.operation.unexpected_failure",
            {
                "service": "athena",
                "operation": "list_catalogs",
                "source": "prod",
                "region": "us-east-1",
                "error_type": "RuntimeError",
                "error": "Authorization: Bearer [REDACTED]",
                "traceback": "RuntimeError: Authorization: Bearer [REDACTED]",
            },
        )
    ]
    root.dispose()


def test_service_failure_logging_tracks_root_lifecycle() -> None:
    from aws_tui.vm.messages import ServiceOperationFailedMessage

    root = _build_root()
    entries: list[str] = []
    root._log = SimpleNamespace(  # type: ignore[attr-defined]
        error=lambda event, **_fields: entries.append(event)
    )
    message = ServiceOperationFailedMessage.from_error(
        service="localfs",
        operation="list",
        error=RuntimeError("disk failed"),
        source="local",
    )

    root.destruct()
    root.message_hub.send(message)
    assert entries == []

    root.construct()
    root.message_hub.send(message)
    assert entries == ["service.operation.unexpected_failure"]
    root.dispose()


def test_explicit_service_source_does_not_inherit_another_connections_region() -> None:
    from aws_tui.vm.messages import ServiceOperationFailedMessage

    root = _build_root()
    entries: list[dict[str, object]] = []
    root._connection = _aws_conn("account-a")  # type: ignore[attr-defined]
    root._log = SimpleNamespace(  # type: ignore[attr-defined]
        error=lambda _event, **fields: entries.append(fields)
    )

    root.message_hub.send(
        ServiceOperationFailedMessage.from_error(
            service="s3",
            operation="list",
            error=RuntimeError("request failed"),
            source="account-b",
        )
    )

    assert entries[0]["source"] == "account-b"
    assert entries[0]["region"] is None
    root.dispose()


async def test_shutdown_disposes_full_tree() -> None:
    s3 = _FakeService("s3")
    root = _build_root(s3)
    await root.switch_connection_with(_aws_conn(), TokenState.CONNECTED)
    await root.switch_service("s3")
    content_vm = root.content_host.current
    root.shutdown()
    assert root.status == ConstructionStatus.DISPOSED
    assert content_vm is not None
    assert content_vm.status == ConstructionStatus.DISPOSED


async def test_switch_service_reverts_menu_when_content_host_raises() -> None:
    """Pin the H7 contract from the overnight loop: when
    ``ContentHostVM.set_content`` raises, ``RootVM.switch_service``
    must revert the nav-rail ribbon back to the prior selection so
    the UI doesn't lie about which service is hosted. Without the
    revert, a construct-time failure left the ribbon advanced to a
    service that was never actually adopted."""

    class _BoomService:
        def __init__(self) -> None:
            self.descriptor = ServiceDescriptor(id="boom", label="BOOM", icon="x")

        def supports(self, connection: Connection) -> bool:
            return True

        def build_vm(self, connection: Connection) -> ComponentVM:
            raise RuntimeError("construct-time boom")

    s3 = _FakeService("s3")
    root = _build_root(s3, _BoomService())  # type: ignore[arg-type]
    await root.switch_connection_with(_aws_conn(), TokenState.CONNECTED)
    await root.switch_service("s3")
    assert root.services_menu.selected_id == "s3"

    with pytest.raises(RuntimeError, match="boom"):
        await root.switch_service("boom")

    # Ribbon reverted; nav-rail still reflects the live host.
    assert root.services_menu.selected_id == "s3"
    root.dispose()


@pytest.mark.parametrize("decision", ["ownership", "claim", "accept"])
async def test_source_adoption_rejection_keeps_connection_and_drains_candidate(
    monkeypatch, decision
):
    service = _FakeService("athena")
    root = _build_root(service)
    prior = _aws_conn("dev")
    await root.switch_connection_with(prior, TokenState.CONNECTED)
    await root.switch_service("athena")
    outgoing = root.content_host.current
    calls = []
    messages = []

    class Candidate:
        constructed = False
        shutdown_complete = False
        disposed = False

        def construct(self):
            self.constructed = True

        async def shutdown(self):
            await asyncio.sleep(0)
            self.shutdown_complete = True

        def dispose(self):
            self.disposed = True

    candidate = Candidate()
    monkeypatch.setattr(service, "build_vm", lambda _connection: candidate)

    def owns():
        assert root.content_host.current is (outgoing if not calls else None)
        assert root.active_connection == prior
        calls.append("ownership")
        return decision != "ownership"

    def claim():
        assert root.content_host.current is outgoing
        assert root.active_connection == prior
        calls.append("claim")
        return decision != "claim"

    subscription = root.message_hub.messages.subscribe(
        lambda message: (
            messages.append(message) if isinstance(message, ConnectionChangedMessage) else None
        )
    )
    try:
        accepted = await root.switch_connection_and_service(
            _aws_conn("prod"),
            TokenState.CONNECTED,
            "athena",
            ownership_is_current=owns,
            claim_input=claim,
        )
        assert accepted is (decision == "accept")
        assert candidate.constructed
        assert calls == (
            ["ownership"]
            if decision == "ownership"
            else ["ownership", "claim", "ownership"]
            if decision == "accept"
            else ["ownership", "claim"]
        )
        if accepted:
            assert root.content_host.current is candidate
            assert root.active_connection == _aws_conn("prod")
            assert len(messages) == 1
            assert not candidate.shutdown_complete
            assert not candidate.disposed
        else:
            assert root.content_host.current is outgoing
            assert root.active_connection == prior
            assert messages == []
            assert candidate.shutdown_complete
            assert candidate.disposed
    finally:
        subscription.dispose()
        root.dispose()


async def test_source_adoption_rechecks_owner_after_outgoing_shutdown(monkeypatch):
    service = _FakeService("athena")
    root = _build_root(service)
    prior = _aws_conn("dev")
    await root.switch_connection_with(prior, TokenState.CONNECTED)
    await root.switch_service("athena")
    outgoing = root.content_host.current
    entered = asyncio.Event()
    release = asyncio.Event()
    owns = True
    messages = []

    async def shutdown():
        entered.set()
        await release.wait()

    monkeypatch.setattr(outgoing, "shutdown", shutdown, raising=False)

    class Candidate:
        drained = False
        disposed = False

        def construct(self):
            pass

        async def shutdown(self):
            self.drained = True

        def dispose(self):
            self.disposed = True

    candidate = Candidate()
    monkeypatch.setattr(service, "build_vm", lambda _connection: candidate)
    subscription = root.message_hub.messages.subscribe(
        lambda message: (
            messages.append(message) if isinstance(message, ConnectionChangedMessage) else None
        )
    )
    swap = asyncio.create_task(
        root.switch_connection_and_service(
            _aws_conn("prod"),
            TokenState.CONNECTED,
            "athena",
            ownership_is_current=lambda: owns,
        )
    )
    try:
        await asyncio.wait_for(entered.wait(), timeout=EVENT_TIMEOUT_SECONDS)
        owns = False
        release.set()
        assert await asyncio.wait_for(swap, timeout=2) is False
        assert root.content_host.current is None
        assert root.active_connection == prior
        assert not messages
        assert candidate.drained
        assert candidate.disposed
    finally:
        release.set()
        await asyncio.gather(swap, return_exceptions=True)
        subscription.dispose()
        root.dispose()


def test_root_vm_derives_from_component_vm() -> None:
    root = _build_root()
    assert isinstance(root, ComponentVM)
    assert root.name == "root"
    assert root.status is ConstructionStatus.CONSTRUCTED
    assert root.is_constructed
    root.dispose()


def test_dispose_leaves_the_children_and_the_hub_disposed() -> None:
    root = _build_root()
    completed: list[bool] = []
    root.message_hub.messages.subscribe(on_completed=lambda: completed.append(True))
    root.dispose()
    assert completed == [True]
    assert root.status is ConstructionStatus.DISPOSED
    assert root.chrome.status is ConstructionStatus.DISPOSED
    assert root.services_menu.status is ConstructionStatus.DISPOSED
    assert root.content_host.status is ConstructionStatus.DISPOSED


def _recording(label: str, original: Callable[[], None], order: list[str]) -> Callable[[], None]:
    def dispose() -> None:
        order.append(label)
        original()

    return dispose


def test_dispose_releases_in_the_documented_order(monkeypatch: pytest.MonkeyPatch) -> None:
    root = _build_root()
    order: list[str] = []
    monkeypatch.setattr(
        root.content_host, "dispose", _recording("content_host", root.content_host.dispose, order)
    )
    monkeypatch.setattr(
        root.services_menu, "dispose", _recording("menu", root.services_menu.dispose, order)
    )
    monkeypatch.setattr(root.chrome, "dispose", _recording("chrome", root.chrome.dispose, order))
    root.message_hub.messages.subscribe(on_completed=lambda: order.append("hub"))
    root.dispose()
    assert order == ["content_host", "menu", "chrome", "hub"]


def test_dispose_continues_after_a_child_dispose_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    root = _build_root()
    completed: list[bool] = []
    root.message_hub.messages.subscribe(on_completed=lambda: completed.append(True))

    def failing_dispose() -> None:
        raise RuntimeError("chrome dispose failed")

    monkeypatch.setattr(root.chrome, "dispose", failing_dispose)
    root.dispose()
    assert completed == [True]
    assert root.services_menu.status is ConstructionStatus.DISPOSED
    assert root.content_host.status is ConstructionStatus.DISPOSED


async def test_rollback_after_the_prior_content_was_shut_down_clears_the_selection() -> None:
    """A cancelled swap can shut the prior service down before its rollback runs.

    The rollback then re-selected the shut-down service, so the nav showed a selection and the
    content area stayed blank. With no content hosted, the selection is cleared instead.
    """
    s3 = _FakeService("s3")
    root = _build_root(s3)
    await root.switch_connection_with(_aws_conn(), TokenState.CONNECTED)
    await root.switch_service("s3")
    assert root.services_menu.selected_id == "s3"

    # The swap disposes the outgoing service and leaves the host empty; that is the state a
    # cancelled swap leaves behind.
    root.content_host._dispose_current()  # type: ignore[attr-defined]
    assert root.content_host.current is None
    root._restore_prior_selection("s3")  # type: ignore[attr-defined]

    assert root.services_menu.selected_id is None
    root.dispose()
