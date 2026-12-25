"""Smoke tests for overlay widgets: command palette, confirm modal,
quick look. The runtime transfers UI is :class:`TransfersOverlay`."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from types import SimpleNamespace

import pytest
from textual.app import App, ComposeResult
from textual.containers import Vertical
from vmx import NULL_DISPATCHER, MessageHub

from aws_tui.infra.keymap_store import KeymapStore
from aws_tui.infra.theme_store import ThemeStore
from aws_tui.ui.widgets.command_palette import CommandPalette, CommandPaletteItem
from aws_tui.ui.widgets.confirm_modal import (
    ConfirmModal,
    TextualDialogService,
    ask_confirmation,
    ask_with_scratch_confirmation,
)
from aws_tui.ui.widgets.help_modal import HelpModal
from aws_tui.ui.widgets.quick_look import QuickLook
from aws_tui.vm.chrome.action_catalog import ActionSpec, project_actions
from aws_tui.vm.chrome.command_palette_vm import (
    CommandPaletteVM,
    PaletteEntry,
)
from aws_tui.vm.chrome.confirm_vm import ConfirmationVM, ConfirmPath, ConfirmRequest
from aws_tui.vm.chrome.quick_look_vm import QuickLookContent, QuickLookVM
from tests.helpers import (
    DATA_CONTROL_SEQUENCES,
    DATA_CONTROL_SEQUENCES_SHOWN,
    assert_no_data_control_sequences,
    terminal_frame,
    wait_until,
)

# ── CommandPalette ──────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_command_palette_renders_entries() -> None:
    hub: MessageHub = MessageHub()
    dispatcher = NULL_DISPATCHER
    vm = CommandPaletteVM(hub=hub, dispatcher=dispatcher)
    vm.construct()
    captured: list[str] = []
    for spec in [
        ("conn.aws-dev", "connection: kaveh-dev", "connection"),
        ("conn.minio", "connection: minio-local", "connection"),
        ("theme.carbon", "theme: carbon", "theme"),
    ]:
        entry_id, label, category = spec
        vm.register_entry(
            PaletteEntry(id=entry_id, label=label, category=category),
            lambda _eid=entry_id: captured.append(_eid),
        )
    vm.open_command.execute()
    try:

        class _App(App[None]):
            def compose(self) -> ComposeResult:
                yield from ()

            async def on_mount(self) -> None:
                await self.push_screen(CommandPalette(vm, hub=hub))

        app = _App()
        async with app.run_test(size=(80, 24)) as pilot:
            await wait_until(
                lambda: len(app.screen.query(CommandPaletteItem)) == 3,
                what="command palette entries mounted",
            )
            items = app.screen.query(CommandPaletteItem)
            assert len(items) == 3
            # Move + execute via VM commands.
            vm.move_selection_command.execute(1)
            await pilot.pause()
            vm.execute_selected_command.execute()
            await wait_until(
                lambda: captured == ["conn.minio"],
                what="selected palette command executed",
            )
            assert captured == ["conn.minio"]
    finally:
        vm.dispose()
        hub.dispose()


def _palette_vm(hub: MessageHub, count: int) -> CommandPaletteVM:
    vm = CommandPaletteVM(hub=hub, dispatcher=NULL_DISPATCHER)
    vm.construct()
    for index in range(count):
        vm.register_entry(
            PaletteEntry(id=f"action.{index:02d}", label=f"action {index:02d}", category="x"),
            lambda: None,
        )
    vm.open_command.execute()
    return vm


class _PaletteApp(App[None]):
    def __init__(self, vm: CommandPaletteVM, hub: MessageHub) -> None:
        super().__init__()
        self._vm, self._hub = vm, hub

    async def on_mount(self) -> None:
        await self.push_screen(CommandPalette(self._vm, hub=self._hub))


def _selected_positions(app: App[None]) -> list[int]:
    items = list(app.screen.query(CommandPaletteItem))
    return [index for index, item in enumerate(items) if item.has_class("-selected")]


@pytest.mark.asyncio
async def test_command_palette_arrow_moves_the_highlight_without_remounting_rows() -> None:
    """A cursor move changes two rows' highlight; it once remounted every row."""
    hub: MessageHub = MessageHub()
    vm = _palette_vm(hub, 30)
    try:
        app = _PaletteApp(vm, hub)
        async with app.run_test(size=(80, 40)) as pilot:
            await wait_until(
                lambda: len(app.screen.query(CommandPaletteItem)) == 30,
                what="palette rows mounted",
            )
            await wait_until(lambda: _selected_positions(app) == [0], what="first row selected")
            rows_before = list(app.screen.query(CommandPaletteItem))

            await pilot.press("down")
            await wait_until(
                lambda: vm.selected_index == 1 and _selected_positions(app) == [1],
                what="highlight moved to the second row",
            )
            await pilot.press("up")
            await wait_until(lambda: _selected_positions(app) == [0], what="highlight back")

            assert list(app.screen.query(CommandPaletteItem)) == rows_before, (
                "an arrow press remounted the palette rows"
            )
    finally:
        vm.dispose()
        hub.dispose()


@pytest.mark.asyncio
async def test_command_palette_binds_to_its_view_model_not_the_hub() -> None:
    hub: MessageHub = MessageHub()
    vm = _palette_vm(hub, 12)
    hub_before = len(hub._subject.observers)
    try:
        app = _PaletteApp(vm, hub)
        async with app.run_test(size=(80, 40)) as pilot:
            await wait_until(
                lambda: len(app.screen.query(CommandPaletteItem)) == 12,
                what="palette rows mounted",
            )
            assert len(hub._subject.observers) == hub_before, "the palette filters the hub"

            await pilot.press("1", "1")
            await wait_until(
                lambda: (
                    [item.action_id for item in app.screen.query(CommandPaletteItem)]
                    == ["action.11"]
                ),
                what="filtered list rebuilt from the view model",
            )
            assert _selected_positions(app) == [0]
    finally:
        vm.dispose()
        hub.dispose()


# ── ConfirmModal ────────────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("danger", "expected_button", "resolves_to"),
    [(True, "cancel", False), (False, "confirm", True)],
)
async def test_confirm_modal_reflex_enter_routes_to_the_safe_side(
    danger: bool, expected_button: str, resolves_to: bool
) -> None:
    """A danger prompt must answer a bare Enter with Cancel, not Confirm.

    Nothing pinned this. Flipping the default to ``"confirm"`` left 131 tests
    and 50 modal snapshots green, because ``-focused`` is deliberately not
    painted at mount so every snapshot is byte-identical either way — while a
    reflex Enter on a delete prompt would have destroyed the selected file.
    Asserting the resolved OUTCOME rather than the focus ring, since the ring
    is intentionally invisible here.
    """
    hub: MessageHub = MessageHub()
    dispatcher = NULL_DISPATCHER
    vm = ConfirmationVM(hub=hub, dispatcher=dispatcher)
    vm.construct()
    try:
        request = ConfirmRequest(
            title="Delete 1 object?",
            confirm_label="Delete",
            cancel_label="Cancel",
            danger=danger,
        )

        answered: list[bool | None] = []

        class _App(App[None]):
            def compose(self) -> ComposeResult:
                yield from ()

            async def on_mount(self) -> None:
                self.push_screen(ConfirmModal(vm, request, hub=hub), answered.append)

        app = _App()
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            modal = app.screen
            assert isinstance(modal, ConfirmModal)
            assert modal._focused_button_id == expected_button

            # A bare Enter, with no navigation first.
            modal.action_commit_focused()
            await wait_until(
                lambda: answered == [resolves_to],
                what="confirmation resolved to its focused action",
            )

        assert answered == [resolves_to]
    finally:
        vm.dispose()
        hub.dispose()


async def test_confirm_modal_renders_request() -> None:
    hub: MessageHub = MessageHub()
    dispatcher = NULL_DISPATCHER
    vm = ConfirmationVM(hub=hub, dispatcher=dispatcher)
    vm.construct()
    try:

        class _App(App[None]):
            def compose(self) -> ComposeResult:
                yield from ()

            async def on_mount(self) -> None:
                request = ConfirmRequest(
                    title="Delete 3 objects?",
                    body_lines=("data/foo.txt", "data/bar.txt", "data/baz.txt"),
                    confirm_label="Delete",
                    cancel_label="Cancel",
                    danger=True,
                )
                await self.push_screen(ConfirmModal(vm, request, hub=hub))

        app = _App()
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            modal = app.screen
            assert isinstance(modal, ConfirmModal)
            assert "-danger" in modal.classes
    finally:
        vm.dispose()
        hub.dispose()


async def test_confirm_modal_shows_control_sequences_in_its_text_as_escapes() -> None:
    """ESC and 8-bit CSI in a target name reached the terminal as written.

    A crafted first target of a delete could move the cursor and rewrite the
    title, so "Delete 3 items?" read "Delete 1 item?". A body line keeps a line
    break: the rename confirmation shows the connection above the path.
    """
    hub: MessageHub = MessageHub()
    vm = ConfirmationVM(hub=hub, dispatcher=NULL_DISPATCHER)
    vm.construct()
    try:

        class _App(App[None]):
            CSS = ThemeStore().load_builtin("carbon")

            def compose(self) -> ComposeResult:
                yield from ()

            async def on_mount(self) -> None:
                request = ConfirmRequest(
                    title=f"Delete {DATA_CONTROL_SEQUENCES}?",
                    paths=(ConfirmPath(label=DATA_CONTROL_SEQUENCES, path=DATA_CONTROL_SEQUENCES),),
                    body_lines=(DATA_CONTROL_SEQUENCES, "Local\n/data"),
                    confirm_label="Delete",
                    danger=True,
                )
                await self.push_screen(ConfirmModal(vm, request, hub=hub))

        app = _App()
        async with app.run_test(size=(120, 30)):
            await wait_until(
                lambda: (
                    isinstance(app.screen, ConfirmModal)
                    and all(s.region.width > 0 for s in app.screen.query(".modal-body"))
                ),
                what="the confirm modal laid out",
            )
            frame = terminal_frame(app)

            assert_no_data_control_sequences(frame)
            assert frame.count(DATA_CONTROL_SEQUENCES_SHOWN) == 4
            assert "Local\\n" not in frame
            assert "/data" in frame
    finally:
        vm.dispose()
        hub.dispose()


async def test_dialog_mount_cancellation_preserves_caller_cancelled_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hub: MessageHub = MessageHub()
    vm = ConfirmationVM(hub=hub, dispatcher=NULL_DISPATCHER)
    vm.construct()
    app: App[None] = App()
    original_mount = ConfirmModal.on_mount
    try:
        async with app.run_test() as pilot:
            dialogs = TextualDialogService(app, vm, hub=hub)

            def cancel_on_mount(modal: ConfirmModal) -> None:
                original_mount(modal)
                assert not modal._mounted_event.is_set()
                task.cancel()

            monkeypatch.setattr(ConfirmModal, "on_mount", cancel_on_mount)
            task = asyncio.create_task(vm.ask(ConfirmRequest("Confirm"), dialog_service=dialogs))
            with pytest.raises(asyncio.CancelledError):
                await task
            await pilot.pause()
            assert task.cancelled()
            assert not vm.is_open
            assert vm.request is None
            assert not any(isinstance(screen, ConfirmModal) for screen in app.screen_stack)
    finally:
        vm.dispose()
        hub.dispose()


# ── QuickLook ───────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_ask_confirmation_returns_the_ask_coroutine_itself() -> None:
    hub: MessageHub = MessageHub()
    vm = ConfirmationVM(hub=hub, dispatcher=NULL_DISPATCHER)
    vm.construct()
    try:
        coroutine = ask_confirmation(App(), vm, ConfirmRequest("Confirm"), hub=hub)
        assert coroutine.cr_code is ConfirmationVM.ask.__code__
        coroutine.close()
    finally:
        vm.dispose()
        hub.dispose()


async def test_scratch_confirmation_uses_a_one_shot_vm_and_disposes_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hub: MessageHub = MessageHub()
    app_wide = ConfirmationVM(hub=hub, dispatcher=NULL_DISPATCHER)
    app_wide.construct()
    disposed: list[ConfirmationVM] = []
    original_dispose = ConfirmationVM.dispose

    def spy_dispose(self: ConfirmationVM) -> None:
        disposed.append(self)
        original_dispose(self)

    monkeypatch.setattr(ConfirmationVM, "dispose", spy_dispose)
    try:
        app: App[None] = App()
        async with app.run_test(size=(80, 24)) as pilot:
            task = asyncio.create_task(
                ask_with_scratch_confirmation(
                    app,
                    ConfirmRequest("Confirm"),
                    hub=hub,
                    dispatcher=NULL_DISPATCHER,
                )
            )
            await wait_until(
                lambda: isinstance(app.screen, ConfirmModal), what="scratch confirmation opens"
            )
            assert not app_wide.is_open
            app.screen.action_cancel()  # type: ignore[attr-defined]
            assert await task is False
            await pilot.pause()
            assert len(disposed) == 1
            assert disposed[0] is not app_wide
    finally:
        monkeypatch.undo()
        app_wide.dispose()
        hub.dispose()


async def test_help_modal_renders_active_keymap() -> None:
    # f9/f10 rather than single letters: "h" and "p" occur incidentally in
    # "this", "open" and "pane", so the old needles were satisfied by the
    # surrounding prose and the injected keymap was never actually read.
    keymap = KeymapStore(overlay={"app.help": "f9", "app.command_palette": "f10"})

    class _App(App[None]):
        def compose(self) -> ComposeResult:
            yield from ()

        async def on_mount(self) -> None:
            specs = (
                ActionSpec("app.help", "Help", "App"),
                ActionSpec("app.command_palette", "Command palette", "App"),
                ActionSpec("app.open_settings", "Settings", "App"),
                ActionSpec("pane.delete", "Delete selected entries", "File operations"),
                ActionSpec("app.swap_source", "Switch source", "Source"),
                ActionSpec("pane.mark_up", "Extend selection up", "Selection"),
            )
            actions = project_actions(
                specs,
                registered_ids=frozenset(spec.id for spec in specs),
                bindings=keymap.all(),
                active_service_id="s3",
                unavailable_reasons={},
            )
            await self.push_screen(HelpModal(actions=actions, keymap=keymap))

    app = _App()
    async with app.run_test(size=(100, 36)) as pilot:
        await pilot.pause()
        rows = [str(row.content) for row in app.screen.query(".help-row")]
        rendered = "\n".join(rows)

    assert "Settings" in rendered
    assert "Delete selected entries" in rendered
    assert "Switch source" in rendered
    assert "Extend selection" in rendered
    # Assert the configured key lands on the row for ITS action, not merely
    # somewhere in the overlay.
    help_row = next(row for row in rows if "Help" in row)
    palette_row = next(row for row in rows if "Command palette" in row)
    assert "f9" in help_row
    assert "f10" in palette_row
    assert "?  or  :" not in rendered


@pytest.mark.asyncio
@pytest.mark.parametrize("theme_name", ThemeStore.BUILTIN_NAMES)
async def test_help_modal_uses_theme_surface_tokens(theme_name: str) -> None:
    theme = ThemeStore().load(theme_name)
    expected_text = next(
        line.split(":", maxsplit=1)[1].strip().rstrip(";")
        for line in theme.splitlines()
        if line.strip().startswith("$text:")
    )
    expected_background = next(
        line.split(":", maxsplit=1)[1].strip().rstrip(";")
        for line in theme.splitlines()
        if line.strip().startswith("$bg-elev:")
    )

    class _App(App[None]):
        CSS = theme

        def compose(self) -> ComposeResult:
            yield from ()

        async def on_mount(self) -> None:
            await self.push_screen(HelpModal(keymap=KeymapStore()))

    app = _App()
    async with app.run_test(size=(100, 36)) as pilot:
        await pilot.pause()
        frame = app.screen.query_one("#help-frame", Vertical)
        assert frame.styles.color.hex6.casefold() == expected_text.casefold()
        assert frame.styles.background.hex6.casefold() == expected_background.casefold()
        assert frame.styles.background.a == 1.0


async def _bytes_iter(data: bytes) -> AsyncIterator[bytes]:
    yield data


@pytest.mark.asyncio
async def test_quick_look_streams_content() -> None:
    hub: MessageHub = MessageHub()
    dispatcher = NULL_DISPATCHER
    vm = QuickLookVM(hub=hub, dispatcher=dispatcher)
    vm.construct()
    content = QuickLookContent(
        title="readme.md",
        mime="text/markdown",
        chunks=_bytes_iter(b"# Hello\nworld\n"),
        line_count_estimate=2,
    )
    vm.open_command.execute(content)
    try:

        class _App(App[None]):
            def compose(self) -> ComposeResult:
                yield from ()

            async def on_mount(self) -> None:
                await self.push_screen(QuickLook(vm, hub=hub))

        app = _App()
        async with app.run_test(size=(80, 24)):
            from textual.widgets import Static

            await wait_until(
                lambda: "Hello" in str(app.screen.query_one("#quicklook-body", Static).render()),
                what="quick look streamed body rendered",
            )
            body = app.screen.query_one("#quicklook-body", Static)
            assert "Hello" in str(body.render())
    finally:
        vm.dispose()
        hub.dispose()


@pytest.mark.asyncio
async def test_quick_look_follows_its_view_model_not_the_hub(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The modal binds to ``QuickLookVM.on_property_changed``, not to the shared hub."""
    from textual.widgets import Static
    from vmx import PropertyChangedMessage

    hub: MessageHub = MessageHub()
    vm = QuickLookVM(hub=hub, dispatcher=NULL_DISPATCHER)
    vm.construct()
    vm.open_command.execute(
        QuickLookContent(
            title="readme.md",
            mime="text/markdown",
            chunks=_bytes_iter(b"# Hello\n"),
            line_count_estimate=1,
        )
    )
    try:

        class _App(App[None]):
            async def on_mount(self) -> None:
                await self.push_screen(QuickLook(vm, hub=hub))

        app = _App()
        async with app.run_test(size=(80, 24)) as pilot:
            modal = app.screen
            assert isinstance(modal, QuickLook)
            await wait_until(
                lambda: "Hello" in str(modal.query_one("#quicklook-body", Static).render()),
                what="first preview rendered",
            )
            schedules: list[None] = []
            monkeypatch.setattr(modal, "_schedule_preview", lambda: schedules.append(None))

            hub.send(PropertyChangedMessage.create(vm, vm.name, "content"))
            await pilot.pause()
            assert schedules == [], "the modal still filters the shared hub"

            vm._publish("title")
            assert schedules == [], "the modal reacted to a property it never listened to"
            vm.open_command.execute(
                QuickLookContent(
                    title="other.md",
                    mime="text/markdown",
                    chunks=_bytes_iter(b"other\n"),
                    line_count_estimate=1,
                )
            )
            assert schedules, "the modal did not follow its view model"
    finally:
        vm.dispose()
        hub.dispose()


async def test_discovery_rows_render_literal_values_and_help_refresh_preserves_body():
    from textual.containers import VerticalScroll
    from textual.widgets import Static

    from aws_tui.ui.widgets.help_modal import HelpActionRow
    from aws_tui.vm.chrome.action_catalog import ActionPresentation

    presentation = ActionPresentation(
        "opaque", "[bold]é[/bold]\nvalue", "App", effective_keys=("ctrl+g",)
    )
    item = CommandPaletteItem(presentation)
    assert item.action_id == "opaque"
    assert str(item.content) == r"Ctrl+g  [bold]é[/bold]\nvalue  Global"
    rows = tuple(ActionPresentation(str(i), f"Action {i}", "App") for i in range(40))

    class _App(App):
        async def on_mount(self):
            await self.push_screen(HelpModal(actions=rows))

    app = _App()
    async with app.run_test(size=(100, 24)) as pilot:
        await pilot.pause()
        modal = app.screen
        body = modal.query_one(VerticalScroll)
        body.scroll_to(y=10, animate=False)
        await pilot.pause()
        offset = body.scroll_offset
        footer = modal.query_one("#help-footer", Static)
        diagnostics = next(row for row in modal.query(".help-dim") if "doctor" in str(row.content))
        modal.update_actions((*rows, presentation))
        await pilot.pause()
        row = next(row for row in modal.query(HelpActionRow) if row.action_id == "opaque")
        assert str(row.content) == r"Ctrl+g  [bold]é[/bold]\nvalue"
        assert row.presentation is presentation
        assert body.scroll_offset == offset
        assert modal.query_one("#help-footer", Static) is footer
        assert diagnostics.is_attached


async def test_empty_standalone_help_never_invents_action_rows():
    from aws_tui.ui.widgets.help_modal import HelpActionRow

    class _App(App):
        async def on_mount(self):
            await self.push_screen(HelpModal())

    app = _App()
    async with app.run_test() as pilot:
        await pilot.pause()
        assert not app.screen.query(HelpActionRow)
        assert any("doctor" in str(row.content) for row in app.screen.query(".help-dim"))


def test_a_confirm_modal_answers_once_even_when_action_and_click_both_fire() -> None:
    """Enter reached the confirm action and the button's click, so the modal dismissed twice.

    The second dismiss popped the screen beneath the dialog. The first answer is the only one.
    """
    from aws_tui.ui.widgets.confirm_modal import ConfirmModal

    modal = object.__new__(ConfirmModal)
    executed: list[str] = []
    dismissed: list[bool] = []
    modal._answered = False  # type: ignore[attr-defined]
    modal._vm = SimpleNamespace(  # type: ignore[attr-defined]
        confirm_command=SimpleNamespace(execute=lambda: executed.append("confirm")),
        cancel_command=SimpleNamespace(execute=lambda: executed.append("cancel")),
    )
    modal.dismiss = lambda result=None: dismissed.append(result)  # type: ignore[method-assign]

    modal.action_confirm()
    modal.action_confirm()
    modal.action_cancel()

    assert executed == ["confirm"]
    assert dismissed == [True]
