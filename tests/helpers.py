"""Shared test helpers.

Tier-specific fixtures live in ``tests/<tier>/conftest.py``; this module holds
plain helpers that more than one tier imports directly.
"""

from __future__ import annotations

import asyncio
import atexit
import os
import shutil
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from vmx import Message, MessageHub

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping

    from reactivex import Observable
    from textual.app import App
    from textual.widget import Widget
    from textual.widgets import TextArea

    from aws_tui.domain.transfer_journal import TransferJournal

DEFAULT_DRAIN_TIMEOUT_SECONDS = 30.0

HOST_AWS_ENVIRONMENT_VARIABLES = (
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_SESSION_TOKEN",
    "AWS_SECURITY_TOKEN",
    "AWS_PROFILE",
    "AWS_DEFAULT_PROFILE",
    "AWS_REGION",
    "AWS_DEFAULT_REGION",
    "AWS_ROLE_ARN",
    "AWS_WEB_IDENTITY_TOKEN_FILE",
    "AWS_ROLE_SESSION_NAME",
    "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI",
    "AWS_CONTAINER_CREDENTIALS_FULL_URI",
    "AWS_CONTAINER_AUTHORIZATION_TOKEN",
    "AWS_CONTAINER_AUTHORIZATION_TOKEN_FILE",
    "AWS_CREDENTIAL_FILE",
    "AWS_CA_BUNDLE",
    "REQUESTS_CA_BUNDLE",
    "AWS_ENDPOINT_URL",
    "AWS_IGNORE_CONFIGURED_ENDPOINT_URLS",
    "AWS_USE_FIPS_ENDPOINT",
    "AWS_USE_DUALSTACK_ENDPOINT",
    "AWS_MAX_ATTEMPTS",
    "AWS_RETRY_MODE",
)
"""Host AWS variables that ``tests/conftest.py`` removes before every test.

Credentials, profile, region, endpoints, retries and the TLS trust store all
change what the app resolves, so a test that passes on one developer's
machine could fail on another's. botocore reads ``REQUESTS_CA_BUNDLE`` when
``AWS_CA_BUNDLE`` is not set.
"""

HOST_AWS_ENVIRONMENT_PREFIXES = ("AWS_ENDPOINT_URL_",)
"""Prefixes of host AWS variables that ``tests/conftest.py`` also removes,
such as the service endpoint ``AWS_ENDPOINT_URL_S3``.
"""

HOST_APP_ENVIRONMENT_VARIABLES = (
    "AWS_TUI_DEMO",
    "AWS_TUI_TRANSFER_LINGER",
)
"""Host aws-tui variables that ``tests/conftest.py`` removes.

``AWS_TUI_DEMO`` starts every launch in demo mode. The transfers overlay reads
``AWS_TUI_TRANSFER_LINGER`` once, when it is imported, so the conftest removes
both names when it loads and again before every test.
"""


def host_aws_environment(environ: Mapping[str, str]) -> set[str]:
    """Return the names in *environ* that ``tests/conftest.py`` removes before every test."""
    return {
        name
        for name in environ
        if name in HOST_AWS_ENVIRONMENT_VARIABLES or name.startswith(HOST_AWS_ENVIRONMENT_PREFIXES)
    }


def new_hub() -> MessageHub[Message]:
    """Return a fresh message hub for one test."""
    hub: MessageHub[Message] = MessageHub()
    return hub


class HasPropertyChanged(Protocol):
    @property
    def on_property_changed(self) -> Observable[str]: ...


@contextmanager
def record_hub(hub: MessageHub[Message]) -> Iterator[list[Message]]:
    """Collect every hub message sent inside the ``with`` block."""
    seen: list[Message] = []
    subscription = hub.messages.subscribe(on_next=seen.append)
    try:
        yield seen
    finally:
        subscription.dispose()


@contextmanager
def record_properties(vm: HasPropertyChanged) -> Iterator[list[str]]:
    """Collect every property name ``vm`` publishes inside the ``with`` block."""
    seen: list[str] = []
    subscription = vm.on_property_changed.subscribe(on_next=seen.append)
    try:
        yield seen
    finally:
        subscription.dispose()


def active_journals(journal: TransferJournal) -> list[Path]:
    """Return the journal files of transfers that have not settled.

    A settled transfer saves its summary and removes its journal, so an empty
    list means every transfer reached a terminal record.
    """
    return sorted(journal._dir.glob("*.jsonl"))


def local_transfer_filename(*, platform: str = sys.platform) -> str:
    """Keep literal punctuation in real LocalFS fixtures on each platform.

    Windows reserves question marks in ordinary filenames. POSIX continues to
    exercise them physically; Windows retains literal hash/percent characters.
    """
    return "a#%.txt" if platform == "win32" else "a?#%.txt"


# A worker that finishes may spawn further workers before it is removed from the
# manager, so a bounded number of rounds is required rather than a single wait.
# The cap only exists to turn a runaway spawn loop into a named failure instead
# of a hang; healthy drains settle in one or two rounds.
_MAX_DRAIN_ROUNDS = 20


async def drain_workers(
    # ``App`` is invariant in its return type, so ``App[object]`` rejects the
    # concrete ``AwsTuiApp`` (an ``App[None]``). Only ``app.workers`` is touched
    # here, so the parameter is deliberately unconstrained.
    app: App[Any],
    *,
    timeout: float = DEFAULT_DRAIN_TIMEOUT_SECONDS,
) -> None:
    """Await every Textual worker, including ones spawned while draining.

    ``WorkerManager.wait_for_complete`` and the ``list(app.workers._workers)``
    idiom both snapshot the worker set once. A worker that itself calls
    ``run_worker`` — which is what a service switch or a handoff dispatch does —
    therefore escapes the wait, and the caller's assertions race it. Loop until
    the manager reports no unfinished workers so those descendants are covered.
    """
    workers = app.workers
    # ``timeout`` budgets the WHOLE drain, not each round. Per-round timeouts
    # summed past the 60s pytest-timeout ceiling, so a runaway spawn loop died
    # as an opaque pytest timeout and the diagnostic below was unreachable.
    deadline = asyncio.get_running_loop().time() + timeout
    for _ in range(_MAX_DRAIN_ROUNDS):
        pending = [worker for worker in list(workers._workers) if not worker.is_finished]
        if not pending:
            return
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            break
        await asyncio.wait_for(
            asyncio.gather(*(worker.wait() for worker in pending), return_exceptions=True),
            timeout=remaining,
        )
        # ``Worker._run`` sets its terminal state inside the task, so
        # ``is_finished`` is already true when ``wait()`` returns; this yield is
        # only so the manager has dropped them before the diagnostic below.
        await asyncio.sleep(0)
    raise AssertionError(
        f"workers still pending after {_MAX_DRAIN_ROUNDS} drain rounds: "
        f"{sorted(worker.name for worker in workers._workers)}"
    )


WAIT_UNTIL_TIMEOUT_SECONDS = 15.0
"""Default bound for :func:`wait_until`.

Five seconds was enough locally but not on windows-latest under a loaded
three-Python matrix. 15s is three times that, and -- unlike the 30s
:data:`DEFAULT_DRAIN_TIMEOUT_SECONDS` used for worker drains -- two sequential
waits still fit inside pytest's own 60s per-test kill (``timeout = 60`` in
pyproject), so this helper's named diagnostic wins the race instead of losing
it to a bare ``Failed: Timeout``.
"""

EVENT_TIMEOUT_SECONDS = WAIT_UNTIL_TIMEOUT_SECONDS
"""Bound for ``asyncio.wait_for`` on an event that the test expects to be set.

Such an event (``started``, ``entered``, ``cancelled`` ...) is normally set
within milliseconds. The bound only turns a missing event into a named
``TimeoutError`` instead of a hang, so it can be generous: one to three
seconds was too short on a loaded machine. It is the :func:`wait_until` bound
for the same reason -- two failed waits still fit in pytest's 60s limit.

Do not use it where the test proves that something does NOT happen. There the
timeout is how long the test watches, and it stays a short literal.
"""


async def wait_until(
    predicate: Callable[[], bool],
    *,
    what: str,
    timeout: float = WAIT_UNTIL_TIMEOUT_SECONDS,
) -> None:
    """Poll ``predicate`` until it holds, then return.

    ``what`` names the condition in the failure, so a test that never settles
    says which thing never settled instead of pointing at a bare timeout.

    A predicate that is already true returns without awaiting. That is correct
    for a genuine post-condition check, but it makes a MISTAKEN predicate a
    silent no-op rather than a failure -- so when the point of the call is to
    wait for something in flight, assert the pending state just before it.
    """
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() >= deadline:
            raise AssertionError(f"never settled within {timeout}s: {what}")
        await asyncio.sleep(0.01)


async def wait_for_queued_callbacks(
    widget: Widget,
    *,
    timeout: float = EVENT_TIMEOUT_SECONDS,
) -> None:
    """Return after the callbacks that ``widget`` queued with ``call_after_refresh`` have run.

    Textual runs one widget's after-refresh callbacks in the order the widget queued
    them, so this queues one more and waits for it. Use it where a test proves what a
    queued refresh does, or that it does nothing: ``pilot.pause()`` does not wait for
    such a refresh. The new callback goes through the widget's message queue, so the
    messages already posted to that widget are handled first as well. Callbacks that
    other widgets queued are not covered, and neither are callbacks queued while a
    different screen was active.
    """
    await asyncio.wait_for(widget.wait_for_refresh(), timeout=timeout)


async def settled_screenshot(app: Any, *, timeout: float = EVENT_TIMEOUT_SECONDS) -> str:
    """Return a screenshot once two frames, one screen refresh apart, are the same.

    A counted ``pilot.pause()`` is not a wait: under load a dialog's controls can still
    be mounting when the screenshot is taken, and the frame differs from the golden.
    """
    previous = app.export_screenshot()
    for _ in range(100):
        await asyncio.wait_for(app.screen.wait_for_refresh(), timeout=timeout)
        current = app.export_screenshot()
        if current == previous:
            return str(current)
        previous = current
    raise AssertionError("the screen never rendered the same frame twice")


async def focus_and_settle(
    widget: Widget,
    *,
    timeout: float = DEFAULT_DRAIN_TIMEOUT_SECONDS,
    require_focusable: bool = False,
) -> None:
    """Retry deferred focus, with readiness checks for known-ready targets.

    Textual can drop a deferred request while visibility or enabled state is
    changing. The default therefore allows temporary unavailability. Callers
    that have established readiness can use ``require_focusable=True`` to fail
    immediately when that precondition is false. Ancestor display is checked
    separately because Textual's ``focusable`` excludes CSS display.

    Detached or unmounted targets always fail promptly. Failure messages name
    the target and current preconditions instead of only reporting elapsed time.
    """
    deadline = asyncio.get_running_loop().time() + timeout

    while True:
        displayed = all(node.display for node in widget.ancestors_with_self)
        disabled = any(getattr(node, "disabled", False) for node in widget.ancestors_with_self)
        target = f"{type(widget).__name__}(id={widget.id!r})"
        state = (
            f"is_attached={widget.is_attached}, is_mounted={widget.is_mounted}, "
            f"focusable={widget.focusable}, visible={widget.visible}, "
            f"displayed={displayed}, disabled={disabled}, loading={widget.loading}"
        )
        if not widget.is_attached or not widget.is_mounted:
            raise AssertionError(f"{target} cannot take focus: {state}")
        ready = widget.focusable and displayed
        if require_focusable and not ready:
            raise AssertionError(f"{target} failed focus precondition: {state}")
        if ready and widget.has_focus:
            return
        if asyncio.get_running_loop().time() >= deadline:
            raise AssertionError(f"{target} never took focus within {timeout}s: {state}")
        if ready:
            widget.focus()
        await asyncio.sleep(0.01)


async def resize_and_settle(
    pilot: Any,
    width: int,
    height: int,
    *,
    edge: Widget,
    settled: Callable[[], bool],
    what: str,
) -> None:
    """Resize the terminal, then wait until the layout for the new size is in place.

    Textual lays the screen out on its refresh timer, not on each loop turn, and a widget
    that reacts to its own resize (a compact class, a scroll to the selection) needs one more
    layout pass after that. One ``pilot.pause()`` covered all of this only on an idle machine.

    ``edge`` is a widget whose right edge keeps the same distance from the terminal's right
    edge at every size. The wait first requires that it has moved with the terminal, so that
    ``settled`` is not satisfied by the layout of the previous size.
    """
    margin = pilot.app.size.width - edge.region.right
    await pilot.resize_terminal(width, height)
    await wait_until(
        lambda: edge.region.right == width - margin and settled(),
        what=f"{what} at {width}x{height}",
    )


async def seed_athena_sql(pilot: object, query_vm: object, editor: TextArea, sql: str) -> None:
    """Put ``sql`` in the editor without racing the MVVM binding.

    Assigning ``editor.text`` reaches the view model through a queued Textual
    ``Changed`` message, while ``AthenaQueryView._refresh`` -- scheduled by any
    VM notification through ``call_after_refresh`` -- rewrites the editor from
    ``vm.sql``. Whichever callback lands first wins. A widget-seeded editor can
    therefore be blanked again before the assertion runs, and assertions on
    VM-derived state (command admission, hint enablement) can read the previous
    value. Reproduced deterministically by running ``_refresh`` before the
    ``Changed`` message: the editor comes back empty, which is the
    ``assert '' == 'SELECT 1'`` seen on windows-latest.

    Seeding the view model -- the source of truth the editor is a projection of
    -- makes both sides agree from the outset. Tests that deliberately simulate
    a user typing still assign ``editor.text`` directly; this is only for
    establishing a precondition.
    """
    # Seeding the view model removes the clobber race, but two more things can
    # still undo it, so re-assert until the state holds across a settle.
    #
    # The projection back onto the editor is a deferred refresh, so one pause is
    # not enough on a slow runner. And `AthenaQueryView._refresh` guards its own
    # write with a synchronous `_syncing_editor` flag while Textual delivers the
    # resulting `Changed` message *later* -- by which time the flag is back to
    # False. A stale echo carrying the previous text therefore reaches
    # `set_sql` and reverts the view model, which is how this helper failed on
    # windows-latest with `assert 'SELECT 1' == 'DELETE FROM events'` when two
    # values were seeded in quick succession.
    for _ in range(50):
        if editor.text == sql and query_vm.sql == sql:  # type: ignore[attr-defined]
            await pilot.pause()  # type: ignore[attr-defined]
            if editor.text == sql and query_vm.sql == sql:  # type: ignore[attr-defined]
                return
        query_vm.set_sql(sql)  # type: ignore[attr-defined]
        await pilot.pause()  # type: ignore[attr-defined]
    assert editor.text == sql


def capture_ui(app: Any, label: str) -> None:
    """Save a screenshot only when ``AWS_TUI_SNAPSHOT_ARTIFACT_DIR`` is set.

    Tests must not write to fixed paths such as ``/tmp``: that leaks files on
    every run, fails on Windows, and makes one test depend on a directory that
    another test created.
    """
    destination = os.environ.get("AWS_TUI_SNAPSHOT_ARTIFACT_DIR")
    if destination:
        output = Path(destination)
        output.mkdir(parents=True, exist_ok=True)
        (output / f"full-app-{label}-{app.size.width}x{app.size.height}.svg").write_text(
            app.export_screenshot(), encoding="utf-8"
        )


DATA_CONTROL_SEQUENCES = "a\x1b]8;;x\x1b\\b\x1b[31mc\x9bd"
"""Data that carries an OSC 8 hyperlink, an SGR colour and an 8-bit CSI."""

DATA_CONTROL_SEQUENCES_SHOWN = r"a\x1b]8;;x\x1b\b\x1b[31mc\x9bd"
"""How a widget shows :data:`DATA_CONTROL_SEQUENCES`: each control as an escape."""


def terminal_frame(app: Any) -> str:
    """Return the full frame of the active screen as the driver would write it.

    A widget's ``render()`` is not enough: Textual removes only a few control
    characters on the way to the terminal, so the frame is where a control
    character in data shows up.
    """
    return str(app.screen._compositor.render_full_update().render_segments(app.console))


def assert_no_data_control_sequences(frame: str) -> None:
    """Fail when ``frame`` passes a control sequence of :data:`DATA_CONTROL_SEQUENCES`."""
    assert "\x1b]8;;x" not in frame, "raw OSC 8 hyperlink reached the terminal"
    assert "\x1b[31mc" not in frame, "raw SGR sequence reached the terminal"
    assert "\x9b" not in frame, "raw 8-bit CSI reached the terminal"


def temporary_directory(prefix: str) -> Path:
    """Create a directory that is removed when the test process exits.

    For setup that runs outside a test function's ``tmp_path``, such as
    snapshot apps and shared builders. ``tempfile.mkdtemp`` alone left one
    directory in ``TMPDIR`` per call on every run. Removal waits for process
    exit because an app may still write its log there during shutdown.

    Resolved because private app directories refuse a path with a symlink in
    it, and the default temporary directory on macOS has one (``/var``).
    """
    path = Path(tempfile.mkdtemp(prefix=prefix)).resolve()
    atexit.register(shutil.rmtree, path, ignore_errors=True)
    return path
