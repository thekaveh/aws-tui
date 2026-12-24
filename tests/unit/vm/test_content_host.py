"""Tests for the ContentHostVM."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import cast

import pytest
from vmx import NULL_DISPATCHER, ComponentVM, ConstructionStatus

from aws_tui.vm._component import IsolatedComponentVM
from aws_tui.vm.content_host_vm import ContentHostVM
from tests.helpers import EVENT_TIMEOUT_SECONDS, new_hub


def _component() -> ComponentVM:
    return ComponentVM.builder().name("test").with_null_services().build()


def _build() -> ContentHostVM:
    vm = ContentHostVM(hub=new_hub(), dispatcher=NULL_DISPATCHER)
    vm.construct()
    return vm


async def test_set_content_constructs_new_vm() -> None:
    host = _build()
    child = _component()
    await host.set_content(child, service_id="ec2")
    assert host.current is child
    assert host.current_id == "ec2"
    assert child.is_constructed
    host.dispose()


async def test_set_content_disposes_old_vm() -> None:
    host = _build()
    first = _component()
    second = _component()
    await host.set_content(first, service_id="ec2")
    await host.set_content(second, service_id="s3")
    assert first.status == ConstructionStatus.DISPOSED
    assert second.is_constructed
    assert host.current is second
    assert host.current_id == "s3"
    host.dispose()


async def test_set_content_awaits_shutdown_before_dispose() -> None:
    events: list[str] = []

    class _LifecycleVM:
        def __init__(self, name: str) -> None:
            self._name = name
            self.status = ConstructionStatus.DESTRUCTED

        def construct(self) -> None:
            self.status = ConstructionStatus.CONSTRUCTED

        def dispose(self) -> None:
            events.append(f"{self._name}.dispose")
            self.status = ConstructionStatus.DISPOSED

    class _AsyncShutdownVM(_LifecycleVM):
        async def shutdown(self) -> None:
            events.append(f"{self._name}.shutdown")

    host = _build()
    old = _AsyncShutdownVM("old")
    new = _LifecycleVM("new")
    await host.set_content(cast("ComponentVM", old), service_id="old")
    await host.set_content(cast("ComponentVM", new), service_id="new")

    assert events.index("old.shutdown") < events.index("old.dispose")
    host.dispose()


async def test_shutdown_awaits_current_vm_before_sync_dispose() -> None:
    events: list[str] = []

    class _AsyncShutdownVM:
        status = ConstructionStatus.DESTRUCTED

        def construct(self) -> None:
            self.status = ConstructionStatus.CONSTRUCTED

        async def shutdown(self) -> None:
            events.append("shutdown")

        def dispose(self) -> None:
            events.append("dispose")
            self.status = ConstructionStatus.DISPOSED

    host = _build()
    current = _AsyncShutdownVM()
    await host.set_content(cast("ComponentVM", current), service_id="current")

    await host.shutdown()
    host.dispose()

    assert events == ["shutdown", "dispose"]


async def test_shutdown_waits_for_in_flight_content_swap() -> None:
    host = _build()
    await host._swap_lock.acquire()
    shutdown = asyncio.create_task(host.shutdown())
    await asyncio.sleep(0)
    assert not shutdown.done()

    host._swap_lock.release()
    await shutdown
    host.dispose()


async def test_set_content_same_service_replaces_different_vm() -> None:
    host = _build()
    first = _component()
    second = _component()
    await host.set_content(first, service_id="ec2")
    await host.set_content(second, service_id="ec2")
    assert host.current is second
    assert first.status == ConstructionStatus.DISPOSED
    assert second.is_constructed
    host.dispose()


async def test_set_content_identical_instance_is_a_lifecycle_noop() -> None:
    events: list[str] = []

    class _LifecycleVM:
        def construct(self) -> None:
            events.append("construct")

        async def setup(self) -> None:
            events.append("setup")

        async def shutdown(self) -> None:
            events.append("shutdown")

        def dispose(self) -> None:
            events.append("dispose")

    host = _build()
    child = _LifecycleVM()
    await host.set_content(cast("ComponentVM", child), service_id="s3")
    setup_task = host._setup_task
    assert setup_task is not None
    await setup_task

    await host.set_content(cast("ComponentVM", child), service_id="renamed-s3")

    assert host.current is child
    assert host.current_id == "s3"
    assert events == ["construct", "setup"]
    host.dispose()
    assert events == ["construct", "setup", "dispose"]


async def test_dispose_disposes_current_content() -> None:
    host = _build()
    child = _component()
    await host.set_content(child, service_id="ec2")
    host.dispose()
    assert child.status == ConstructionStatus.DISPOSED


async def test_set_content_awaits_setup_when_vm_defines_one() -> None:
    """Regression: production-path `DualPaneVM` exposes async `setup()` that
    runs `provider.list()` on each pane. The host must await it after
    `construct()` or the panes render empty. Cf. `S3Service.build_vm`'s
    docstring requiring this contract.
    """

    class _SetupVM:
        def __init__(self) -> None:
            self.constructed = False
            self.setup_called = False
            self.is_constructed = False
            self.status = ConstructionStatus.DESTRUCTED

        def construct(self) -> None:
            self.constructed = True
            self.is_constructed = True
            self.status = ConstructionStatus.CONSTRUCTED

        async def setup(self) -> None:
            assert self.constructed, "setup must run after construct"
            self.setup_called = True

        def dispose(self) -> None:
            self.status = ConstructionStatus.DISPOSED

    host = _build()
    vm = _SetupVM()
    await host.set_content(cast("ComponentVM", vm), service_id="s3")
    # ``set_content`` returns as soon as the VM is constructed and
    # adopted — ``setup`` runs as a background asyncio task so a slow
    # listing (e.g. ``S3FS.list`` on an unreachable endpoint, blocking
    # botocore's 60-second retry budget) can't gate the view from
    # mounting the freshly-adopted VM. ``construct`` must already have
    # run synchronously inside the await; ``setup_called`` flips once
    # the background task gets event-loop time.
    assert vm.constructed
    assert host._setup_task is not None  # task was scheduled
    await host._setup_task  # wait for it to complete
    assert vm.setup_called
    host.dispose()


async def test_set_content_adopts_prepared_vm_without_repeating_lifecycle() -> None:
    events: list[str] = []

    class _PreparedVM:
        def construct(self) -> None:
            events.append("construct")

        async def setup(self) -> None:
            events.append("setup")

        def dispose(self) -> None:
            events.append("dispose")

    host = _build()
    vm = _PreparedVM()
    vm.construct()
    await vm.setup()

    await host.set_content(
        cast("ComponentVM", vm),
        service_id="athena",
        already_prepared=True,
    )

    assert host.current is vm
    assert host._setup_task is None
    assert events == ["construct", "setup"]
    host.dispose()
    assert events == ["construct", "setup", "dispose"]


async def test_set_content_does_not_block_on_slow_setup() -> None:
    """Adoption + ``"current"`` message fire before ``setup`` awaits a
    slow operation — the user-perceptible regression that motivated the
    refactor was a 60-second blank screen at startup when the resolved
    s3-compatible endpoint was unreachable. Verify the await returns
    promptly even when ``setup`` would block forever.
    """

    setup_started = asyncio.Event()
    release_setup = asyncio.Event()

    class _SlowSetupVM:
        def __init__(self) -> None:
            self.is_constructed = False
            self.status = ConstructionStatus.DESTRUCTED

        def construct(self) -> None:
            self.is_constructed = True
            self.status = ConstructionStatus.CONSTRUCTED

        async def setup(self) -> None:
            setup_started.set()
            await release_setup.wait()

        def dispose(self) -> None:
            self.status = ConstructionStatus.DISPOSED

    host = _build()
    vm = _SlowSetupVM()
    # If ``set_content`` were still awaiting setup inline, this await
    # would hang forever because ``release_setup`` is never set.
    await asyncio.wait_for(
        host.set_content(cast("ComponentVM", vm), service_id="s3"),
        timeout=2.0,
    )
    assert host.current is vm
    assert host.current_id == "s3"
    # The setup task is scheduled and has started running.
    await asyncio.wait_for(setup_started.wait(), timeout=EVENT_TIMEOUT_SECONDS)
    # Release the task so dispose cleans up cleanly.
    release_setup.set()
    if host._setup_task is not None:
        await host._setup_task
    host.dispose()


async def test_set_content_prepares_constructed_vm_before_setup() -> None:
    events: list[str] = []

    class _PreparedSetupVM:
        status = ConstructionStatus.DESTRUCTED

        def construct(self) -> None:
            events.append("construct")
            self.status = ConstructionStatus.CONSTRUCTED

        async def setup(self) -> None:
            events.append("setup")

        def dispose(self) -> None:
            self.status = ConstructionStatus.DISPOSED

    host = _build()
    vm = _PreparedSetupVM()

    await host.set_content(
        cast("ComponentVM", vm),
        service_id="athena",
        prepare=lambda candidate: events.append(
            "prepare" if candidate is vm else "wrong candidate"
        ),
    )
    assert host._setup_task is not None
    await host._setup_task

    assert events == ["construct", "prepare", "setup"]
    host.dispose()


async def test_failed_content_preparation_preserves_current_vm() -> None:
    host = _build()
    current = _component()
    candidate = _component()
    await host.set_content(current, service_id="current")

    def fail_preparation(_candidate: object) -> None:
        raise RuntimeError("preparation failed")

    with pytest.raises(RuntimeError, match="preparation failed"):
        await host.set_content(
            candidate,
            service_id="candidate",
            prepare=fail_preparation,
        )

    assert host.current is current
    assert current.status is ConstructionStatus.CONSTRUCTED
    assert candidate.status is ConstructionStatus.DISPOSED
    host.dispose()


async def test_concurrent_content_swaps_are_last_request_wins() -> None:
    first_shutdown_started = asyncio.Event()
    second_shutdown_started = asyncio.Event()
    release_first = asyncio.Event()
    release_second = asyncio.Event()

    class _OldVM:
        status = ConstructionStatus.DESTRUCTED
        shutdown_calls = 0

        def construct(self) -> None:
            self.status = ConstructionStatus.CONSTRUCTED

        async def shutdown(self) -> None:
            self.shutdown_calls += 1
            if self.shutdown_calls == 1:
                first_shutdown_started.set()
                await release_first.wait()
            else:
                second_shutdown_started.set()
                await release_second.wait()

        def dispose(self) -> None:
            self.status = ConstructionStatus.DISPOSED

    host = _build()
    old = _OldVM()
    await host.set_content(cast("ComponentVM", old), service_id="old")
    first = _component()
    second = _component()
    first_swap = asyncio.create_task(host.set_content(first, service_id="first"))
    await asyncio.wait_for(first_shutdown_started.wait(), timeout=EVENT_TIMEOUT_SECONDS)
    second_swap = asyncio.create_task(host.set_content(second, service_id="second"))

    try:
        await asyncio.wait_for(second_shutdown_started.wait(), timeout=0.05)
    except TimeoutError:
        release_first.set()
        await first_swap
        await second_swap
    else:
        release_second.set()
        await second_swap
        release_first.set()
        await first_swap

    assert host.current is second
    assert host.current_id == "second"
    host.dispose()


async def test_setup_failure_is_reported() -> None:
    reported: list[BaseException] = []

    class _FailingSetupVM:
        status = ConstructionStatus.DESTRUCTED

        def construct(self) -> None:
            self.status = ConstructionStatus.CONSTRUCTED

        async def setup(self) -> None:
            raise RuntimeError("setup failed")

        def dispose(self) -> None:
            self.status = ConstructionStatus.DISPOSED

    host = ContentHostVM(
        hub=new_hub(),
        dispatcher=NULL_DISPATCHER,
        on_setup_error=reported.append,
    )
    host.construct()
    await host.set_content(cast("ComponentVM", _FailingSetupVM()), service_id="bad")
    assert host._setup_task is not None
    task = host._setup_task
    with pytest.raises(RuntimeError, match="setup failed"):
        await task
    await asyncio.sleep(0)

    assert len(reported) == 1
    assert isinstance(reported[0], RuntimeError)
    host.dispose()


async def test_dispose_before_setup_task_runs_cancels_without_creating_coroutine() -> None:
    """Immediate teardown must not leak an unawaited setup coroutine.

    ``set_content`` returns after adoption, before the background task
    necessarily gets a loop turn. If ``dispose`` cancels that task
    immediately, ``setup()`` should not have created an inner coroutine
    object that no task owns.
    """

    setup_called = False

    class _DeferredSetupVM:
        def __init__(self) -> None:
            self.is_constructed = False
            self.status = ConstructionStatus.DESTRUCTED

        def construct(self) -> None:
            self.is_constructed = True
            self.status = ConstructionStatus.CONSTRUCTED

        def setup(self) -> object:
            nonlocal setup_called
            setup_called = True

            async def _inner() -> None:
                await asyncio.sleep(0)

            return _inner()

        def dispose(self) -> None:
            self.status = ConstructionStatus.DISPOSED

    host = _build()
    vm = _DeferredSetupVM()
    await host.set_content(cast("ComponentVM", vm), service_id="s3")

    assert host.current is vm
    assert host._setup_task is not None
    assert not setup_called

    host.dispose()
    await asyncio.sleep(0)

    assert not setup_called
    assert vm.status == ConstructionStatus.DISPOSED


async def test_destruct_cancels_pending_setup_task() -> None:
    """Destruct mirrors dispose for pending setup ownership.

    A public RootVM.destruct() cascade should not leave the current
    content's background setup task running against a destructed VM.
    """

    setup_started = asyncio.Event()
    setup_cancelled = asyncio.Event()

    class _SlowSetupVM:
        def __init__(self) -> None:
            self.is_constructed = False
            self.status = ConstructionStatus.DESTRUCTED

        def construct(self) -> None:
            self.is_constructed = True
            self.status = ConstructionStatus.CONSTRUCTED

        async def setup(self) -> None:
            setup_started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                setup_cancelled.set()
                raise

        def destruct(self) -> None:
            self.status = ConstructionStatus.DESTRUCTED

        def dispose(self) -> None:
            self.status = ConstructionStatus.DISPOSED

    host = _build()
    vm = _SlowSetupVM()
    await host.set_content(cast("ComponentVM", vm), service_id="s3")
    await asyncio.wait_for(setup_started.wait(), timeout=EVENT_TIMEOUT_SECONDS)

    host.destruct()
    await asyncio.wait_for(setup_cancelled.wait(), timeout=EVENT_TIMEOUT_SECONDS)

    assert host._setup_task is None
    assert vm.status == ConstructionStatus.DESTRUCTED
    host.dispose()


async def test_set_content_cancels_prior_setup_task_on_swap() -> None:
    """Re-entering ``set_content`` with a different service id must
    cancel the prior VM's setup task — otherwise the cancelled VM's
    setup keeps running against the now-disposed state.
    """

    release_first = asyncio.Event()
    first_was_cancelled = asyncio.Event()

    class _FirstVM:
        def __init__(self) -> None:
            self.is_constructed = False
            self.status = ConstructionStatus.DESTRUCTED

        def construct(self) -> None:
            self.is_constructed = True
            self.status = ConstructionStatus.CONSTRUCTED

        async def setup(self) -> None:
            try:
                await release_first.wait()
            except asyncio.CancelledError:
                first_was_cancelled.set()
                raise

        def dispose(self) -> None:
            self.status = ConstructionStatus.DISPOSED

    host = _build()
    first = _FirstVM()
    await host.set_content(cast("ComponentVM", first), service_id="s3")
    # Yield once so the first setup task actually starts running
    # (otherwise the cancel below pre-empts it before its first
    # ``await`` ever runs and the ``except CancelledError`` block
    # never executes).
    await asyncio.sleep(0)
    second = _component()
    await host.set_content(second, service_id="ec2")
    await asyncio.wait_for(first_was_cancelled.wait(), timeout=EVENT_TIMEOUT_SECONDS)
    assert host.current is second
    host.dispose()


@pytest.mark.parametrize("fence", ["ownership", "input"])
async def test_a_rejected_swap_restarts_the_setup_it_interrupted(fence: str) -> None:
    """The kept page's setup was cancelled by the drain and never restarted.

    The page then stayed in LOADING until a manual refresh.
    """
    release = asyncio.Event()
    started: list[int] = []
    finished = asyncio.Event()

    class _SlowSetupVM:
        def __init__(self) -> None:
            self.status = ConstructionStatus.DESTRUCTED

        def construct(self) -> None:
            self.status = ConstructionStatus.CONSTRUCTED

        async def setup(self) -> None:
            started.append(len(started) + 1)
            await release.wait()
            finished.set()

        def dispose(self) -> None:
            self.status = ConstructionStatus.DISPOSED

    host = _build()
    kept = _SlowSetupVM()
    await host.set_content(cast("ComponentVM", kept), service_id="athena")
    await asyncio.sleep(0)
    assert started == [1]
    candidate = _component()
    rejected = await host.set_content(
        candidate,
        service_id="glue",
        ownership_is_current=(lambda: False) if fence == "ownership" else None,
        claim_input=(lambda: False) if fence == "input" else None,
    )

    assert rejected is False
    assert host.current is kept
    await asyncio.sleep(0)
    assert started == [1, 2], "the interrupted setup runs again"
    release.set()
    await asyncio.wait_for(finished.wait(), timeout=EVENT_TIMEOUT_SECONDS)
    candidate.dispose()
    host.dispose()


async def test_set_content_immediate_swap_drains_unstarted_setup_without_cancelling_caller() -> (
    None
):
    setup_called = False

    class _VM:
        status = ConstructionStatus.DESTRUCTED

        def construct(self) -> None:
            self.status = ConstructionStatus.CONSTRUCTED

        async def setup(self) -> None:
            nonlocal setup_called
            setup_called = True

        def dispose(self) -> None:
            self.status = ConstructionStatus.DISPOSED

    host = _build()
    first = _VM()
    second = _component()
    await host.set_content(cast("ComponentVM", first), service_id="first")
    assert not setup_called

    await host.set_content(second, service_id="second")

    assert not setup_called
    assert first.status == ConstructionStatus.DISPOSED
    assert host.current is second
    host.dispose()


async def test_set_content_drains_cancelled_setup_before_shutdown_and_dispose() -> None:
    events: list[str] = []
    setup_started = asyncio.Event()

    class _VM:
        status = ConstructionStatus.DESTRUCTED

        def construct(self) -> None:
            self.status = ConstructionStatus.CONSTRUCTED

        async def setup(self) -> None:
            setup_started.set()
            try:
                await asyncio.Event().wait()
            finally:
                await asyncio.sleep(0)
                events.append("setup-drained")

        async def shutdown(self) -> None:
            events.append("shutdown")

        def dispose(self) -> None:
            events.append("dispose")
            self.status = ConstructionStatus.DISPOSED

    host = _build()
    vm = _VM()
    await host.set_content(cast("ComponentVM", vm), service_id="old")
    await setup_started.wait()

    await host.set_content(_component(), service_id="new")

    assert events[:3] == ["setup-drained", "shutdown", "dispose"]
    host.dispose()


async def test_set_content_preserves_caller_cancellation_after_setup_cleanup() -> None:
    setup_started = asyncio.Event()
    cleanup_started = asyncio.Event()
    release_cleanup = asyncio.Event()
    cleanup_finished = asyncio.Event()

    class _VM:
        status = ConstructionStatus.DESTRUCTED

        def construct(self) -> None:
            self.status = ConstructionStatus.CONSTRUCTED

        async def setup(self) -> None:
            setup_started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cleanup_started.set()
                await release_cleanup.wait()
                cleanup_finished.set()

        def dispose(self) -> None:
            self.status = ConstructionStatus.DISPOSED

    host = _build()
    current = _VM()
    replacement = _component()
    await host.set_content(cast("ComponentVM", current), service_id="old")
    await setup_started.wait()

    swap = asyncio.create_task(host.set_content(replacement, service_id="new"))
    await cleanup_started.wait()
    swap.cancel()
    await asyncio.sleep(0)

    assert not swap.done()
    assert host.current is current

    release_cleanup.set()
    with pytest.raises(asyncio.CancelledError):
        await swap

    assert cleanup_finished.is_set()
    assert host.current is current
    assert replacement.status == ConstructionStatus.DISPOSED
    host.dispose()


async def test_set_content_propagates_cancellation_already_pending_before_swap() -> None:
    setup_started = asyncio.Event()
    cleanup_started = asyncio.Event()
    release_cleanup = asyncio.Event()
    cleanup_finished = asyncio.Event()

    class _VM:
        status = ConstructionStatus.DESTRUCTED

        def construct(self) -> None:
            self.status = ConstructionStatus.CONSTRUCTED

        async def setup(self) -> None:
            setup_started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cleanup_started.set()
                await release_cleanup.wait()
                cleanup_finished.set()

        def dispose(self) -> None:
            self.status = ConstructionStatus.DISPOSED

    async def swap_with_pending_cancellation(host: ContentHostVM, replacement: ComponentVM) -> None:
        task = asyncio.current_task()
        assert task is not None
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.sleep(0)
        await host.set_content(replacement, service_id="new")

    host = _build()
    current = _VM()
    replacement = _component()
    await host.set_content(cast("ComponentVM", current), service_id="old")
    await setup_started.wait()

    swap = asyncio.create_task(swap_with_pending_cancellation(host, replacement))
    await cleanup_started.wait()
    assert not swap.done()
    assert host.current is current

    release_cleanup.set()
    with pytest.raises(asyncio.CancelledError):
        await swap

    assert cleanup_finished.is_set()
    assert host.current is current
    assert replacement.status == ConstructionStatus.DISPOSED
    host.dispose()


async def test_set_content_drains_setup_cleanup_through_repeated_cancellation() -> None:
    setup_started = asyncio.Event()
    cleanup_started = asyncio.Event()
    release_cleanup = asyncio.Event()
    cleanup_finished = asyncio.Event()

    class _VM:
        status = ConstructionStatus.DESTRUCTED

        def construct(self) -> None:
            self.status = ConstructionStatus.CONSTRUCTED

        async def setup(self) -> None:
            setup_started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cleanup_started.set()
                await release_cleanup.wait()
                cleanup_finished.set()

        def dispose(self) -> None:
            self.status = ConstructionStatus.DISPOSED

    host = _build()
    current = _VM()
    replacement = _component()
    await host.set_content(cast("ComponentVM", current), service_id="old")
    await setup_started.wait()

    swap = asyncio.create_task(host.set_content(replacement, service_id="new"))
    await cleanup_started.wait()
    swap.cancel()
    await asyncio.sleep(0)
    swap.cancel()
    await asyncio.sleep(0)

    assert not swap.done()
    assert host.current is current

    release_cleanup.set()
    with pytest.raises(asyncio.CancelledError):
        await swap

    assert cleanup_finished.is_set()
    assert host.current is current
    assert replacement.status == ConstructionStatus.DISPOSED
    host.dispose()


async def test_cancelled_swap_retires_outgoing_vm_after_shutdown_begins() -> None:
    shutdown_started = asyncio.Event()
    release_shutdown = asyncio.Event()

    class _VM:
        status = ConstructionStatus.DESTRUCTED

        def construct(self) -> None:
            self.status = ConstructionStatus.CONSTRUCTED

        async def shutdown(self) -> None:
            shutdown_started.set()
            await release_shutdown.wait()

        def dispose(self) -> None:
            self.status = ConstructionStatus.DISPOSED

    host = _build()
    current = _VM()
    replacement = _component()
    await host.set_content(cast("ComponentVM", current), service_id="service")

    swap = asyncio.create_task(host.set_content(replacement, service_id="replacement"))
    await shutdown_started.wait()
    swap.cancel()
    await asyncio.sleep(0)

    assert not swap.done()
    release_shutdown.set()
    with pytest.raises(asyncio.CancelledError):
        await swap

    assert current.status is ConstructionStatus.DISPOSED
    assert replacement.status is ConstructionStatus.DISPOSED
    assert host.current is None
    assert host.current_id is None

    fresh = _component()
    await host.set_content(fresh, service_id="service")
    assert host.current is fresh
    host.dispose()


async def test_set_content_none_clears_current() -> None:
    host = _build()
    child = _component()
    await host.set_content(child, service_id="ec2")
    await host.set_content(None, service_id=None)
    assert host.current is None
    assert host.current_id is None
    assert child.status == ConstructionStatus.DISPOSED
    host.dispose()


def test_initial_state() -> None:
    host = _build()
    assert host.current is None
    assert host.current_id is None
    host.dispose()


async def test_destruct_tolerates_a_hosted_vm_without_destruct() -> None:
    """Only ``DualPaneVM`` implements ``destruct``.

    The EMR, Glue and Athena page VMs expose construct/setup/shutdown/dispose
    and no ``destruct``, so calling it unconditionally raised ``AttributeError``
    for three of the four hosted services — aborting the ``RootVM.destruct``
    cascade mid-way and leaving later children un-destructed.
    """

    class _NoDestructVM:
        def __init__(self) -> None:
            self.status = ConstructionStatus.DESTRUCTED
            self.disposed = False

        def construct(self) -> None:
            self.status = ConstructionStatus.CONSTRUCTED

        async def setup(self) -> None:
            return

        def dispose(self) -> None:
            self.disposed = True

    host = _build()
    vm = _NoDestructVM()
    await host.set_content(cast("ComponentVM", vm), service_id="emr")

    host.destruct()

    host.dispose()
    assert vm.disposed


async def test_content_host_lifecycle_drives_members() -> None:
    host = _build()
    assert isinstance(host, IsolatedComponentVM)
    hosted = _component()
    await host.set_content(hosted, service_id="ec2")
    assert hosted.status is ConstructionStatus.CONSTRUCTED
    host.destruct()
    assert host.status is ConstructionStatus.DESTRUCTED
    assert hosted.status is ConstructionStatus.DESTRUCTED
    host.construct()
    host.dispose()
    assert host.status is ConstructionStatus.DISPOSED
    assert hosted.status is ConstructionStatus.DISPOSED

    # A hosted VM without ``destruct`` (the EMR, Glue and Athena pages) must not
    # make the host's destruct raise.
    bare = _build()
    await bare.set_content(
        SimpleNamespace(construct=lambda: None, dispose=lambda: None), service_id="emr"
    )
    bare.destruct()
    assert bare.status is ConstructionStatus.DESTRUCTED
    bare.dispose()
