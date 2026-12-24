"""ContentHostVM — holds the active service's VM tree.

``set_content(new_vm, service_id=...)`` constructs the candidate before
shutting down and disposing the previous content tree. Re-setting
with the identical non-null VM instance is a no-op. A different VM with
the same ``service_id`` is still a real replacement and runs the complete
shutdown, disposal, construction, and setup lifecycle.

``setup`` (if the hosted VM exposes one) is dispatched as a BACKGROUND
asyncio task by ``set_content`` rather than awaited inline. This is what
lets the chrome paint the new content immediately when the user clicks
a service even if its async ``setup()`` includes a slow listing call
(e.g. ``S3FS.list`` blocking on a 60-second botocore retry budget for an
unreachable endpoint). The pane VM still transitions LOADING → IDLE /
UNREACHABLE / FORBIDDEN through the existing reactive ``state`` property
once ``setup`` finishes — the host just doesn't gate the swap itself on
that completion any more. If a new ``set_content`` swaps the content out
before the prior setup finishes, the prior task is cancelled.
"""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Callable
from typing import Any

from vmx import (
    Dispatcher,
    Message,
    MessageHub,
)

from aws_tui.vm._component import IsolatedComponentVM


class ContentHostVM(IsolatedComponentVM):
    """Owns the currently active service VM and orchestrates the swap."""

    def __init__(
        self,
        *,
        hub: MessageHub[Message],
        dispatcher: Dispatcher,
        on_setup_error: Callable[[BaseException], None] | None = None,
        on_retire: Callable[[str | None, object], None] | None = None,
    ) -> None:
        super().__init__(name="content_host", hub=hub, dispatcher=dispatcher)

        self._current: Any | None = None
        self._current_id: str | None = None
        # Background setup task for ``self._current``. Cancelled by the
        # next ``set_content`` (or by ``dispose``) so a stale setup
        # doesn't outlive its VM.
        self._setup_task: asyncio.Task[None] | None = None
        self._on_setup_error = on_setup_error
        self._on_retire = on_retire
        self._swap_lock = asyncio.Lock()

    # ── Properties ──────────────────────────────────────────────────────────

    @property
    def current(self) -> Any | None:
        return self._current

    @property
    def current_id(self) -> str | None:
        return self._current_id

    # ── Lifecycle ───────────────────────────────────────────────────────────

    def _on_destruct(self) -> None:
        super()._on_destruct()
        self._cancel_pending_setup()
        # DualPaneVM and EmrServerlessPageVM implement destruct; the Glue and Athena
        # page VMs expose construct/setup/shutdown/dispose and no destruct. Calling it
        # unconditionally raised AttributeError for three of the four hosted
        # services, aborting RootVM.destruct mid-cascade and leaving the nav
        # menu, chrome and inner host un-destructed. Tolerate it the same way
        # this class already tolerates a missing `shutdown`.
        destruct = getattr(self._current, "destruct", None)
        if callable(destruct):
            destruct()

    def _on_dispose(self) -> None:
        self._cancel_pending_setup()
        self._dispose_current()

    def _dispose_current(self) -> None:
        if self._current is not None:
            if self._on_retire is not None:
                self._on_retire(self._current_id, self._current)
            self._current.dispose()
            self._current = None
            self._current_id = None

    # ── Public API ─────────────────────────────────────────────────────────

    async def set_content(
        self,
        vm: Any | None,
        *,
        service_id: str | None,
        prepare: Callable[[Any], None] | None = None,
        before_publish: Callable[[], None] | None = None,
        already_prepared: bool = False,
        ownership_is_current: Callable[[], bool] | None = None,
        claim_input: Callable[[], bool] | None = None,
    ) -> bool:
        """Adopt content, or leave a rejected candidate owned by its caller.

        Compare ownership after setup drains and again after shutdown. A
        rejection before shutdown preserves the outgoing tree and restarts
        the setup that the drain interrupted; a later loss leaves the host
        empty for its newer owner. The caller must drain and
        dispose a rejected candidate.
        """
        try:
            async with self._swap_lock:
                return await self._set_content_locked(
                    vm,
                    service_id=service_id,
                    prepare=prepare,
                    before_publish=before_publish,
                    already_prepared=already_prepared,
                    ownership_is_current=ownership_is_current,
                    claim_input=claim_input,
                )
        except BaseException:
            # On exceptional adoption, ownership transfers before lock
            # acquisition and the host disposes an unadopted candidate.
            if vm is not None and self._current is not vm:
                vm.dispose()
            raise

    async def _set_content_locked(
        self,
        vm: Any | None,
        *,
        service_id: str | None,
        prepare: Callable[[Any], None] | None,
        before_publish: Callable[[], None] | None,
        already_prepared: bool,
        ownership_is_current: Callable[[], bool] | None,
        claim_input: Callable[[], bool] | None,
    ) -> bool:
        """Swap the hosted VM. Idempotent only for the identical VM instance.

        Adoption + the ``"current"`` :class:`PropertyChangedMessage`
        fire synchronously inside the await — the View layer can mount
        the new widget tree as soon as this returns. If the hosted VM
        has handoff state, ``prepare`` applies it after construction but
        before outgoing teardown, publication, or background setup. A
        preparation failure therefore leaves the outgoing VM authoritative.
        A hosted ``setup`` callable is dispatched as a background
        ``asyncio.Task`` (not awaited inline); the pane VMs reflect
        its outcome through their reactive ``state`` so the View
        re-renders LOADING → IDLE / UNREACHABLE / FORBIDDEN without
        the host having to gate the swap on setup completion. A
        subsequent ``set_content`` cancels the prior setup task.
        """
        if self._current is vm and vm is not None:
            # Re-adopting the identical VM instance is a true no-op.
            return True
        if vm is not None and not already_prepared:
            # Construction is the only synchronous adoption step that can
            # fail. Complete it while the outgoing VM is still intact so a
            # bad replacement cannot empty the content host.
            vm.construct()
            if prepare is not None:
                prepare(vm)
        # Cancel any in-flight setup for the OUTGOING VM before we
        # dispose it (the task holds a reference to the VM; if we
        # dispose first the task may dereference disposed state).
        shutdown_cancelled = False
        # A rejection below keeps the outgoing VM, so its setup must not stay cancelled.
        setup_interrupted = self._setup_task is not None and not self._setup_task.done()
        try:
            await self._cancel_and_drain_setup()
            # Setup cleanup can yield while the outgoing page still accepts
            # input. Fence prepared recovery before shutting down that page.
            if ownership_is_current is not None and not ownership_is_current():
                self._resume_kept_setup(setup_interrupted)
                return False
            if claim_input is not None and not claim_input():
                self._resume_kept_setup(setup_interrupted)
                return False
            shutdown_cancelled = await self._shutdown_current_for_swap()
        except BaseException:
            raise
        # Dispose the previous content first so its subscriptions / tasks
        # tear down before the new one wires up.
        if self._current is not None:
            try:
                self._dispose_current()
            except BaseException:
                raise

        if shutdown_cancelled:
            self._publish("current")
            raise asyncio.CancelledError

        if ownership_is_current is not None and not ownership_is_current():
            self._publish("current")
            return False

        if vm is None:
            self._publish("current")
            return True

        # Adopt the already-constructed candidate before driving setup. Adopting
        # first means a setup failure (e.g. ``S3FS.list`` raising
        # ``NoCredentialsError``) still leaves the View layer with something
        # to mount — every pane renders its own error placeholder per spec
        # §7.7. If we adopted only on setup success, an auth failure would
        # leave the content host entirely blank instead.
        self._current = vm
        self._current_id = service_id
        if before_publish is not None:
            before_publish()
        self._publish("current")

        setup = None if already_prepared else getattr(vm, "setup", None)
        if callable(setup):
            # Dispatch as a background task so a slow ``setup``
            # (e.g. ``S3FS.list`` blocking on a 60-second botocore
            # retry budget) doesn't block the View from mounting
            # the freshly-adopted VM. The pane VMs surface progress
            # through their reactive ``state`` property.
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                # No running loop — caller is driving us from a
                # sync context (some tests). Fall back to awaiting
                # inline so behaviour is at least deterministic.
                result = setup()
                if inspect.isawaitable(result):
                    await result
            else:
                self._start_setup_task(loop, setup, service_id)
        return True

    def _resume_kept_setup(self, interrupted: bool) -> None:
        """Restart the kept VM's setup when a rejected swap cancelled it unfinished.

        Without this the kept page stayed in LOADING until a manual refresh.
        """
        setup = getattr(self._current, "setup", None) if interrupted else None
        if callable(setup):
            self._start_setup_task(asyncio.get_running_loop(), setup, self._current_id)

    def _start_setup_task(
        self, loop: asyncio.AbstractEventLoop, setup: Any, service_id: str | None
    ) -> None:
        self._setup_task = loop.create_task(
            self._run_setup(setup),
            name=f"content-host-setup-{service_id}",
        )
        # Drain exceptions so a non-cancel raise from the awaitable
        # (NoCredentialsError, ProviderError, botocore client error,
        # programmer bug) doesn't silently log "Task exception was never
        # retrieved" to stderr — invisible in a TUI. Same R36 / R37 shield
        # pattern as CommandPaletteVM._spawn_awaitable and ToastStackVM
        # auto-dismiss. Without this the task finishes with a non-cancel
        # exception, _cancel_pending_setup short-circuits at task.done()
        # and drops the reference, and asyncio's GC emits the warning.
        self._setup_task.add_done_callback(self._on_setup_done)

    async def shutdown(self) -> None:
        """Await the current VM's optional graceful-shutdown hook."""
        async with self._swap_lock:
            await self._cancel_and_drain_setup()
            await self._shutdown_current()

    async def _shutdown_current(self) -> None:
        if self._current is None:
            return
        shutdown = getattr(self._current, "shutdown", None)
        if not callable(shutdown):
            return
        result = shutdown()
        if inspect.isawaitable(result):
            await result

    async def _shutdown_current_for_swap(self) -> bool:
        """Drain outgoing shutdown before honoring caller cancellation."""
        if self._current is None:
            return False
        shutdown = getattr(self._current, "shutdown", None)
        if not callable(shutdown):
            return False
        result = shutdown()
        if not inspect.isawaitable(result):
            return False

        shutdown_task = asyncio.ensure_future(result)
        caller = asyncio.current_task()
        caller_cancellation_count = 0 if caller is None else caller.cancelling()
        cancellation_requested = False
        while not shutdown_task.done():
            try:
                await asyncio.shield(shutdown_task)
            except asyncio.CancelledError:
                current_count = 0 if caller is None else caller.cancelling()
                if current_count > caller_cancellation_count:
                    cancellation_requested = True
                    caller_cancellation_count = current_count
                elif shutdown_task.done():
                    break
            except Exception:
                break
        shutdown_task.result()
        return cancellation_requested

    async def _run_setup(self, setup: Any) -> None:
        """Drive ``setup``'s awaitable; swallow cancellation cleanly.

        Errors from the awaitable propagate out — the asyncio task
        result captures them so a test or supervisor can inspect them
        if needed. Pane VMs already surface user-visible failure
        states through their reactive ``state`` property, so the host
        doesn't need to publish anything extra here.
        """
        try:
            result = setup()
            if inspect.isawaitable(result):
                await result
        except asyncio.CancelledError:
            return

    def _cancel_pending_setup(self) -> None:
        task = self._setup_task
        self._setup_task = None
        if task is None or task.done():
            return
        task.cancel()

    async def _cancel_and_drain_setup(self) -> None:
        task = self._setup_task
        self._setup_task = None
        if task is None:
            return
        if not task.done():
            task.cancel()
        caller = asyncio.current_task()
        caller_cancellation_count = 0 if caller is None else caller.cancelling()
        cancellation_requested = caller_cancellation_count > 0
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                current_count = 0 if caller is None else caller.cancelling()
                if current_count > caller_cancellation_count:
                    # Keep draining setup cleanup even when this owner is
                    # cancelled repeatedly. Re-raise only after the stale task
                    # cannot touch the outgoing VM anymore.
                    cancellation_requested = True
                    caller_cancellation_count = current_count
                elif task.done():
                    # The shield surfaced cancellation of the setup task
                    # itself; the caller remains live and may complete its swap.
                    break
            except Exception:
                break
        if cancellation_requested:
            raise asyncio.CancelledError

    def _on_setup_done(self, task: asyncio.Task[None]) -> None:
        """Done-callback drain — see add_done_callback site for
        rationale. Pops the task reference if it's still the current
        one (a later set_content may have already replaced it)."""
        if self._setup_task is task:
            self._setup_task = None
        if task.cancelled():
            return
        error = task.exception()
        if error is not None and self._on_setup_error is not None:
            self._on_setup_error(error)


__all__ = ["ContentHostVM"]
