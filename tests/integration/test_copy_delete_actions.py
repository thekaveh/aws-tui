"""Integration coverage for action_copy + action_delete.

Regression guard: both commands previously escalated to the crash modal
during the launch flow. Exercise the full UI path (focus pane → press
key → confirm modal → run async op) against in-memory providers and
assert the user-visible filesystem mutation, not just "no crash".
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import replace
from typing import Any

import pytest
from textual import events
from textual.errors import NoWidget
from textual.screen import Screen
from textual.widgets import Static

from aws_tui.app import AwsTuiApp
from aws_tui.demo.in_memory_fs import InMemoryFS
from aws_tui.domain.filesystem import FileEntry, PathRef
from aws_tui.ui.widgets.confirm_modal import ConfirmModal
from aws_tui.ui.widgets.file_operation_modals import MoveReviewModal
from aws_tui.ui.widgets.modal_button import ModalButton
from aws_tui.ui.widgets.pane import EntryRow, Pane
from aws_tui.vm.file_manager.dual_pane_vm import DualPaneVM
from aws_tui.vm.file_manager.pane_vm import PaneState
from tests.helpers import (
    EVENT_TIMEOUT_SECONDS,
    WAIT_UNTIL_TIMEOUT_SECONDS,
    drain_workers,
    wait_for_queued_callbacks,
    wait_until,
)
from tests.integration.conftest import AppContextBuilder


async def _stream(data: bytes) -> AsyncIterator[bytes]:
    yield data


async def _seed_left() -> InMemoryFS:
    fs = InMemoryFS()
    await fs.write_stream(PathRef(("alpha.txt",)), _stream(b"alpha-content"))
    await fs.write_stream(PathRef(("beta.txt",)), _stream(b"beta"))
    return fs


class _BlockingReadFS(InMemoryFS):
    def __init__(self) -> None:
        super().__init__()
        self.read_started = asyncio.Event()
        self.read_cancelled = asyncio.Event()

    async def read_stream(
        self,
        path: PathRef,
        *,
        chunk_size: int = 8 * 1024 * 1024,
    ) -> AsyncIterator[bytes]:
        self.read_started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.read_cancelled.set()
            raise

    async def stat(self, path: PathRef) -> FileEntry:
        if path.segments and path.segments[-1] == "alpha.txt":
            return replace(await super().stat(path), size=10_000_000)
        return await super().stat(path)


def _use_injected_s3_connection(ctx: object) -> None:
    ctx.config_store.path.write_text(  # type: ignore[attr-defined]
        '[defaults]\nconnection = "test"\n\n'
        "[connections.test]\n"
        'kind = "s3-compatible"\n'
        'endpoint_url = "http://localhost:9000"\n'
        'credentials = "static"\n'
        'access_key_id = "k"\n'
        'secret_access_key = "s"\n'
        'region = "us-east-1"\n'
    )


async def _wait_until_names(
    pane_provider: object,
    *,
    contains: str | None = None,
    omits: str | None = None,
) -> list[str]:
    """Poll the provider until the condition holds or the shared deadline passes.

    Returns the last listing either way: the caller asserts on it, so a timeout fails there.
    """
    deadline = asyncio.get_running_loop().time() + WAIT_UNTIL_TIMEOUT_SECONDS
    while True:
        entries = await pane_provider.list(PathRef(()))  # type: ignore[attr-defined]
        names = [entry.name for entry in entries]
        if (contains is None or contains in names) and (omits is None or omits not in names):
            return names
        if asyncio.get_running_loop().time() >= deadline:
            return names
        await asyncio.sleep(0.05)


async def _wait_until_focused_pane_shows(app: AwsTuiApp, *names: str) -> list[EntryRow]:
    """Wait until the focused pane is ready and shows ``names`` as rows, and return its rows.

    Copy and delete act on the focused pane. The two panes load independently, so a row on
    screen can belong to the other pane while the focused one is still loading. Focus can
    also reach the pane after its rows show, and a copy or delete press before then is
    dropped, so the wait includes the same readiness check the action makes.
    """

    def shown_rows() -> list[EntryRow]:
        dual = app.app_ctx.root_vm.content_host.current
        if not isinstance(dual, DualPaneVM):
            return []
        pane = dual.focused_pane
        if pane.state not in {PaneState.IDLE, PaneState.EMPTY}:
            return []
        if app._ready_file_action_pane() is None:
            return []
        widget = next((w for w in app.query(Pane) if w.vm is pane), None)
        rows = [] if widget is None else list(widget.query(EntryRow))
        return rows if set(names) <= {row.entry_vm.name for row in rows} else []

    await wait_until(lambda: bool(shown_rows()), what=f"the focused pane to show {names}")
    return shown_rows()


async def _wait_until_destination_is_ready(app: AwsTuiApp) -> None:
    """Wait until the other pane is ready too: copy and move do nothing while it loads."""

    def ready() -> bool:
        dual = app.app_ctx.root_vm.content_host.current
        return isinstance(dual, DualPaneVM) and dual.other_pane.state in {
            PaneState.IDLE,
            PaneState.EMPTY,
        }

    await wait_until(ready, what="the other pane to be ready")


async def _wait_until_dialog_focuses(
    app: AwsTuiApp, button_id: str, dialog: type[Screen[Any]] = ConfirmModal
) -> None:
    """Wait until ``dialog`` is open and its first focus has landed on ``button_id``.

    The dialog is the active screen before it has mounted. Textual's automatic first focus
    can also land on another button before the dialog moves focus to its default. Enter
    presses the focused button, so an Enter sent before then can press the wrong button.
    """
    await wait_until(
        lambda: (
            isinstance(app.screen, dialog)
            and isinstance(app.focused, ModalButton)
            and app.focused.button_id == button_id
        ),
        what=f"{dialog.__name__} to open with focus on {button_id}",
    )


@pytest.mark.asyncio
async def test_copy_action_with_confirm_does_not_crash(
    app_context_factory: AppContextBuilder,
) -> None:
    """Press 'c', confirm, and verify the destination pane receives the file."""
    fs = await _seed_left()
    ctx = app_context_factory(fs=fs)
    _use_injected_s3_connection(ctx)
    app = AwsTuiApp(ctx)
    async with app.run_test(size=(120, 40)) as pilot:
        # Make sure the panes mounted with entries.
        rows = await _wait_until_focused_pane_shows(app, "alpha.txt")
        await _wait_until_destination_is_ready(app)
        panes = list(app.query(Pane))
        assert len(panes) == 2
        assert len(rows) > 0

        # Press 'c' — this opens ConfirmModal.
        await pilot.press("c")
        await _wait_until_dialog_focuses(app, "confirm")
        # Confirm with Enter.
        await pilot.press("enter")
        await wait_until(lambda: not isinstance(app.screen, ConfirmModal), what="dialog closed")

        dual = ctx.root_vm.content_host.current
        assert isinstance(dual, DualPaneVM)
        names = await _wait_until_names(dual.right.provider, contains="alpha.txt")

        assert app._crash_report is None, (  # type: ignore[attr-defined]
            f"Copy command crashed the app: {app._crash_report}"  # type: ignore[attr-defined]
        )
        assert "alpha.txt" in names


@pytest.mark.asyncio
async def test_delete_action_with_confirm_does_not_crash(
    app_context_factory: AppContextBuilder,
) -> None:
    """Press 'd', confirm, and verify the focused source file is deleted."""
    fs = await _seed_left()
    ctx = app_context_factory(fs=fs)
    _use_injected_s3_connection(ctx)
    app = AwsTuiApp(ctx)
    async with app.run_test(size=(120, 40)) as pilot:
        await _wait_until_focused_pane_shows(app, "alpha.txt", "beta.txt")

        await pilot.press("d")
        await _wait_until_dialog_focuses(app, "cancel")
        await pilot.press("right")
        await _wait_until_dialog_focuses(app, "confirm")
        await pilot.press("enter")
        await wait_until(lambda: not isinstance(app.screen, ConfirmModal), what="dialog closed")

        names = await _wait_until_names(fs, omits="alpha.txt")

        assert app._crash_report is None, (  # type: ignore[attr-defined]
            f"Delete command crashed the app: {app._crash_report}"  # type: ignore[attr-defined]
        )
        assert "alpha.txt" not in names
        assert "beta.txt" in names


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("keys", "deleted"),
    [(("tab",), True), (("tab", "tab"), False), (("shift+tab",), True)],
)
async def test_tab_in_delete_confirmation_moves_the_visible_choice(
    app_context_factory: AppContextBuilder, keys: tuple[str, ...], deleted: bool
) -> None:
    """The app's priority Tab once moved real focus to Delete while the dialog
    still showed no choice, so Tab then Enter deleted with no visible cue."""
    fs = await _seed_left()
    ctx = app_context_factory(fs=fs)
    _use_injected_s3_connection(ctx)
    app = AwsTuiApp(ctx)
    async with app.run_test(size=(120, 40)) as pilot:
        await _wait_until_focused_pane_shows(app, "alpha.txt")
        await pilot.press("d")
        await wait_until(lambda: isinstance(app.screen, ConfirmModal), what="delete confirmation")
        modal = app.screen
        assert isinstance(modal, ConfirmModal)
        # The dialog focuses its safe default after mount; wait for it first.
        await wait_until(
            lambda: isinstance(app.focused, ModalButton) and app.focused.button_id == "cancel",
            what="initial focus on Cancel",
        )
        assert modal.request.danger
        for key in keys:
            await pilot.press(key)
        expected = "confirm" if deleted else "cancel"

        def highlighted() -> list[str]:
            return [b.button_id for b in modal.query(ModalButton) if b.has_class("-focused")]

        # After Tab, Tab real focus is back on Cancel, so wait for the shown choice as well.
        await wait_until(
            lambda: (
                isinstance(app.focused, ModalButton)
                and app.focused.button_id == expected
                and highlighted() == [expected]
            ),
            what=f"real focus on {expected}, shown as the choice",
        )
        assert highlighted() == [expected]
        await pilot.press("enter")
        await wait_until(lambda: not isinstance(app.screen, ConfirmModal), what="dialog closed")
        await drain_workers(app)
        names = {entry.name for entry in await fs.list(PathRef(()))}
        assert ("alpha.txt" not in names) is deleted
        assert "beta.txt" in names


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "keys",
    [("tab", "tab"), ("tab",) * 4, ("shift+tab", "shift+tab"), ("tab", "shift+tab")],
)
async def test_tab_keys_queued_back_to_back_keep_the_shown_choice_on_the_focused_button(
    app_context_factory: AppContextBuilder, keys: tuple[str, ...]
) -> None:
    """Each button's focus event reaches the dialog late. With two Tab keys
    queued together, the stale event for Delete arrived after real focus was
    back on Cancel, so Delete stayed shown while Enter pressed Cancel."""
    fs = await _seed_left()
    ctx = app_context_factory(fs=fs)
    _use_injected_s3_connection(ctx)
    app = AwsTuiApp(ctx)
    async with app.run_test(size=(120, 40)) as pilot:
        await _wait_until_focused_pane_shows(app, "alpha.txt")
        await pilot.press("d")
        await _wait_until_dialog_focuses(app, "cancel")
        modal = app.screen
        assert isinstance(modal, ConfirmModal)
        buttons = list(modal.query(ModalButton))
        # Queue every key before the app handles any of them, as fast typing does.
        for key in keys:
            app.post_message(events.Key(key, None))
        # The shown choice is right for a moment before a stale focus event arrives, so
        # wait until the keys, then each button's focus events, have reached the dialog.
        await asyncio.wait_for(app.wait_for_refresh(), timeout=EVENT_TIMEOUT_SECONDS)
        for node in (*buttons, *buttons[0].ancestors):
            await wait_for_queued_callbacks(node)
            if node is modal:
                break

        assert isinstance(app.focused, ModalButton)
        assert app.focused.button_id == "cancel"
        assert [b.button_id for b in buttons if b.has_class("-focused")] == ["cancel"]
        await pilot.press("enter")
        await wait_until(lambda: not isinstance(app.screen, ConfirmModal), what="dialog closed")
        await drain_workers(app)
        names = {entry.name for entry in await fs.list(PathRef(()))}
        assert {"alpha.txt", "beta.txt"} <= names


@pytest.mark.asyncio
async def test_pointer_focus_in_delete_confirmation_is_shown_as_the_choice(
    app_context_factory: AppContextBuilder,
) -> None:
    """A press on Delete released elsewhere focuses it without a Click; Enter
    then pressed Delete while the dialog showed no choice."""
    fs = await _seed_left()
    ctx = app_context_factory(fs=fs)
    _use_injected_s3_connection(ctx)
    app = AwsTuiApp(ctx)
    async with app.run_test(size=(120, 40)) as pilot:
        await _wait_until_focused_pane_shows(app, "alpha.txt")
        await pilot.press("d")
        await wait_until(lambda: isinstance(app.screen, ConfirmModal), what="delete confirmation")
        modal = app.screen
        assert isinstance(modal, ConfirmModal)
        # The dialog focuses its safe default after mount; wait for it first.
        await wait_until(
            lambda: isinstance(app.focused, ModalButton) and app.focused.button_id == "cancel",
            what="initial focus on Cancel",
        )
        confirm = next(b for b in modal.query(ModalButton) if b.button_id == "confirm")

        # The pilot presses at the button's region, so wait until the layout puts it there.
        def laid_out() -> bool:
            # Before layout, no widget may be at the button's offset; that is not yet an answer.
            try:
                return app.get_widget_at(*confirm.region.offset)[0] is confirm
            except NoWidget:
                return False

        await wait_until(laid_out, what="the Delete button to be laid out")
        await pilot.mouse_down(confirm)
        await pilot.mouse_up(modal.query_one(".modal-title"))
        await wait_until(lambda: app.focused is confirm, what="pointer focus on Delete")
        await wait_until(
            lambda: (
                [b.button_id for b in modal.query(ModalButton) if b.has_class("-focused")]
                == ["confirm"]
            ),
            what="Delete shown as the choice",
        )
        assert isinstance(app.screen, ConfirmModal)
        await pilot.press("escape")


@pytest.mark.asyncio
async def test_mark_keys_do_not_change_delete_target_behind_confirm_modal(
    app_context_factory: AppContextBuilder,
) -> None:
    fs = await _seed_left()
    ctx = app_context_factory(fs=fs)
    _use_injected_s3_connection(ctx)
    app = AwsTuiApp(ctx)
    async with app.run_test(size=(120, 40)) as pilot:
        await _wait_until_focused_pane_shows(app, "alpha.txt", "beta.txt")

        await pilot.press("d")
        await _wait_until_dialog_focuses(app, "cancel")
        # App-level priority bindings used to let Shift+Down mutate
        # the underlying pane while the confirm modal was open. Two
        # presses would mark both alpha and beta, so confirming the
        # "Delete alpha.txt?" modal deleted beta too.
        await pilot.press("shift+down")
        await pilot.press("shift+down")
        # Selection shortcuts also stay behind the confirmation screen.
        # Space is the modal button activation, tested in keyboard_selection.
        await pilot.press("v", "a", "u", "ctrl+v")
        await pilot.press("right")
        await _wait_until_dialog_focuses(app, "confirm")
        await pilot.press("enter")
        await wait_until(lambda: not isinstance(app.screen, ConfirmModal), what="dialog closed")

        names = await _wait_until_names(fs, omits="alpha.txt")

        assert "alpha.txt" not in names
        assert "beta.txt" in names


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["copy", "move"])
async def test_switching_to_settings_cancels_active_copy_worker(
    app_context_factory: AppContextBuilder,
    operation: str,
) -> None:
    """Page swaps must stop in-flight copy bytes before disposing DualPaneVM."""
    fs = _BlockingReadFS()
    await fs.write_stream(PathRef(("alpha.txt",)), _stream(b"alpha-content"))
    ctx = app_context_factory(fs=fs)
    _use_injected_s3_connection(ctx)
    app = AwsTuiApp(ctx)
    async with app.run_test(size=(120, 40)) as pilot:
        await _wait_until_focused_pane_shows(app, "alpha.txt")
        await _wait_until_destination_is_ready(app)

        if operation == "copy":
            await pilot.press("c")
            await _wait_until_dialog_focuses(app, "confirm")
        else:
            await pilot.press("m")
            await _wait_until_dialog_focuses(app, "move", MoveReviewModal)
        await pilot.press("enter")
        await asyncio.wait_for(fs.read_started.wait(), timeout=EVENT_TIMEOUT_SECONDS)

        await pilot.press("comma")

        await asyncio.wait_for(fs.read_cancelled.wait(), timeout=EVENT_TIMEOUT_SECONDS)


class _HoldAlphaFS(InMemoryFS):
    """Hold every read and delete of ``alpha.txt`` open until released."""

    def __init__(self) -> None:
        super().__init__()
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.cancelled = False

    async def _hold(self, path: PathRef) -> None:
        if path.name != "alpha.txt":
            return
        self.started.set()
        try:
            await self.release.wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise

    async def read_stream(
        self, path: PathRef, *, chunk_size: int = 8 * 1024 * 1024
    ) -> AsyncIterator[bytes]:
        await self._hold(path)
        return await super().read_stream(path, chunk_size=chunk_size)

    async def delete(self, path: PathRef) -> None:
        await self._hold(path)
        await super().delete(path)


@pytest.mark.asyncio
@pytest.mark.parametrize("second", ["c", "d"], ids=["copy", "delete"])
@pytest.mark.parametrize("first", ["c", "d"], ids=["copy", "delete"])
async def test_a_second_operation_runs_beside_the_first_and_acts_on_its_own_row(
    app_context_factory: AppContextBuilder, first: str, second: str
) -> None:
    """A second copy or delete cancelled the running one mid-batch.

    It also has to act on the row under the cursor. With nothing selected the first operation
    shows its own row as marked, and that must not be read as the user's selection.
    """
    fs = _HoldAlphaFS()
    await fs.write_stream(PathRef(("alpha.txt",)), _stream(b"alpha-content"))
    await fs.write_stream(PathRef(("beta.txt",)), _stream(b"beta"))
    ctx = app_context_factory(fs=fs)
    _use_injected_s3_connection(ctx)
    app = AwsTuiApp(ctx)
    async with app.run_test(size=(120, 40)) as pilot:
        await _wait_until_focused_pane_shows(app, "alpha.txt", "beta.txt")
        dual = ctx.root_vm.content_host.current
        assert isinstance(dual, DualPaneVM)
        source, destination = dual.focused_pane, dual.other_pane

        def select(name: str) -> None:
            names = [entry.name for entry in source.filtered_entries]
            source.move_cursor_to(names.index(name))

        async def run(key: str, name: str) -> None:
            select(name)
            await pilot.press(key)
            # A delete opens on Cancel and a copy on Copy.
            await _wait_until_dialog_focuses(app, "cancel" if key == "d" else "confirm")
            assert name in " ".join(str(node.render()) for node in app.screen.query(Static))
            if key == "d":
                await pilot.press("right")
                await wait_until(
                    lambda: (
                        isinstance(app.focused, ModalButton) and app.focused.button_id == "confirm"
                    ),
                    what="the delete button to be chosen",
                )
            await pilot.press("enter")

        await run(first, "alpha.txt")
        await asyncio.wait_for(fs.started.wait(), timeout=EVENT_TIMEOUT_SECONDS)
        assert source.marked_entries == (), "a running operation is not the user's selection"

        await run(second, "beta.txt")
        if second == "c":
            await _wait_until_names(destination.provider, contains="beta.txt")
        names = await _wait_until_names(fs, omits="beta.txt" if second == "d" else None)
        assert ("beta.txt" in names) is (second == "c")
        assert "alpha.txt" in names, "the first operation is still held open"
        assert fs.cancelled is False
        await source.refresh()
        in_use = [entry.name for entry in source.entries if entry.shows_mark]
        assert "alpha.txt" in in_use, "a refresh must not make a row in use look idle"

        fs.release.set()
        await drain_workers(app)
        assert fs.cancelled is False
        assert [entry.name for entry in source.entries if entry.shows_mark] == []
        local = [entry.name for entry in await destination.provider.list(destination.path)]
        assert ("alpha.txt" in local) is (first == "c")
        assert ("beta.txt" in local) is (second == "c")


@pytest.mark.asyncio
async def test_cursor_fallback_copy_marks_the_row_it_is_acting_on(
    app_context_factory: AppContextBuilder,
) -> None:
    """A copy with nothing marked must show which row it is transferring.

    With no multi-selection the copy falls back to the cursor row, and the
    worker marks that row for the duration of the transfer — the only
    on-screen confirmation of what is moving. Two consequences are asserted,
    and only together do they pin the route the flash has to take:

    * The row repaints. It does that off its own
      ``EntryVM.on_property_changed`` binding, so a direct
      ``entry.set_in_operation`` from ``app.py`` would satisfy this half on
      its own. Asserted on the mounted widget's classes and glyph, not on
      ``entry_vm.is_marked``: the model flag stayed correct throughout the
      regression this pins, while the screen showed nothing.
    * The pane's footer Static repaints with the marked count. Nothing
      refreshes that widget except ``Pane._refresh_chrome``, and nothing
      calls it except the pane-level ``"viewmodel"`` notify — which only
      ``PaneVM.show_operation`` emits. A bypass straight to
      ``EntryVM.set_in_operation`` repaints the row and leaves the footer on
      screen stating the wrong count. Asserted on
      the rendered Static and NOT on ``pane.viewmodel.summary``: that
      property is derived on every read, so it reports the new count
      whether or not anything was ever notified.

    ``_BlockingReadFS`` holds the transfer open so the flash can be observed
    mid-flight; the app is torn down with the worker still running, exactly
    as ``test_switching_to_settings_cancels_active_copy_worker`` does.
    """
    fs = _BlockingReadFS()
    await fs.write_stream(PathRef(("alpha.txt",)), _stream(b"alpha-content"))
    ctx = app_context_factory(fs=fs)
    _use_injected_s3_connection(ctx)
    app = AwsTuiApp(ctx)
    async with app.run_test(size=(120, 40)) as pilot:
        rows = await _wait_until_focused_pane_shows(app, "alpha.txt")
        await _wait_until_destination_is_ready(app)
        target = next(row for row in rows if row.entry_vm.name == "alpha.txt")
        assert "-marked" not in target.classes, "precondition: nothing is marked yet"

        dual = ctx.root_vm.content_host.current
        assert isinstance(dual, DualPaneVM)
        src_pane = dual.focused_pane
        src_widget = next(pane for pane in app.query(Pane) if pane.vm is src_pane)
        footer = src_widget.query_one(".pane-footer", Static)
        footer_before = str(footer.render_line(0).text)
        assert "marked" not in footer_before, "precondition: the footer counts no marks"

        await pilot.press("c")
        await _wait_until_dialog_focuses(app, "confirm")
        await pilot.press("enter")
        await asyncio.wait_for(fs.read_started.wait(), timeout=EVENT_TIMEOUT_SECONDS)
        await wait_until(
            lambda: ("-marked" in target.classes) and ("*" in target.render_line(0).text),
            what="marked entry to render its marked class",
        )

        assert "-marked" in target.classes, (
            "the cursor-fallback row is not painted as the copy's target"
        )
        assert "*" in target.render_line(0).text
        # The half only the owning view model can satisfy. ``show_operation``
        # emits the pane-level ``"viewmodel"`` notify that drives
        # ``Pane._refresh_chrome``; the rows' own bindings do not, so a bypass
        # to ``EntryVM.set_in_operation`` paints the row above and leaves this
        # Static showing the pre-transfer line.
        footer_during = str(footer.render_line(0).text)
        assert footer_during != footer_before
        assert "1 marked" in footer_during, footer_during

        # Cancel the in-flight worker so teardown is not racing it.
        await pilot.press("comma")
        await asyncio.wait_for(fs.read_cancelled.wait(), timeout=EVENT_TIMEOUT_SECONDS)

        assert app._crash_report is None, (  # type: ignore[attr-defined]
            f"the mark flash crashed the app: {app._crash_report}"  # type: ignore[attr-defined]
        )
