"""Smoke tests for the pane + dual-pane widgets."""

from __future__ import annotations

import re
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import pytest
from rich.cells import cell_len
from textual.app import App, ComposeResult
from textual.color import Color
from textual.containers import VerticalScroll
from textual.content import Content
from textual.pilot import Pilot
from textual.screen import Screen
from textual.widgets import Static, Tooltip
from vmx import NULL_DISPATCHER, Message, MessageHub

from aws_tui.demo.in_memory_fs import InMemoryFS
from aws_tui.domain.filesystem import EntryKind, FileEntry, PathRef
from aws_tui.domain.transfer_journal import TransferJournal
from aws_tui.infra.theme_store import ThemeStore
from aws_tui.ui.widgets.dual_pane import DualPane
from aws_tui.ui.widgets.pane import _BODY_REFRESH_PROPS, EntryRow, Pane
from aws_tui.vm._observable import ObserverSafeSubject
from aws_tui.vm.file_manager.dual_pane_vm import DualPaneVM, FocusedPane
from aws_tui.vm.file_manager.entry_vm import EntryVM
from aws_tui.vm.file_manager.pane_vm import PaneState, PaneVM
from tests.helpers import (
    DATA_CONTROL_SEQUENCES,
    DATA_CONTROL_SEQUENCES_SHOWN,
    assert_no_data_control_sequences,
    temporary_directory,
    terminal_frame,
    wait_until,
)


async def _astream(data: bytes) -> AsyncIterator[bytes]:
    yield data


async def _seed() -> InMemoryFS:
    fs = InMemoryFS()
    await fs.write_stream(PathRef(("alpha.txt",)), _astream(b"alpha"))
    await fs.write_stream(PathRef(("beta.txt",)), _astream(b"beta"))
    await fs.mkdir(PathRef(("data",)))
    await fs.write_stream(PathRef(("gamma.json",)), _astream(b'{"x":1}'))
    await fs.write_stream(PathRef(("delta.log",)), _astream(b"log"))
    return fs


@pytest.mark.parametrize(
    ("name", "truncated"),
    [("ascii.txt", False), ("雪" * 18, True), ("e\N{COMBINING ACUTE ACCENT}" * 18, False)],
)
def test_filename_rows_keep_metadata_in_fixed_terminal_columns(name: str, truncated: bool) -> None:
    hub: MessageHub[Message] = MessageHub()
    vm = EntryVM(
        entry=FileEntry(name=name, kind=EntryKind.FILE, size=1, modified=None),
        hub=hub,
        dispatcher=NULL_DISPATCHER,
    )
    vm.construct()
    try:
        row = EntryRow(vm)
        rendered = row.render().plain
        metadata = f"{vm.size_display:>10}  {vm.modified_display:<16}"

        assert rendered.endswith(metadata)
        assert cell_len(rendered.removesuffix(metadata)) == 28
        assert (row.tooltip is not None) is truncated
        if truncated:
            assert name in str(row.tooltip)
        assert vm.name == name
    finally:
        vm.dispose()
        hub.dispose()


@pytest.mark.asyncio
async def test_a_file_name_with_control_sequences_shows_them_as_escapes() -> None:
    """ESC and 8-bit CSI in an S3 or local file name reached the terminal as written.

    The name could write a hyperlink, colour the screen or move the cursor. The
    controls count as zero cells, so they also threw off the truncated name column.
    """
    hub: MessageHub[Message] = MessageHub()
    vm = EntryVM(
        entry=FileEntry(name=DATA_CONTROL_SEQUENCES, kind=EntryKind.FILE, size=1, modified=None),
        hub=hub,
        dispatcher=NULL_DISPATCHER,
    )
    vm.construct()

    class _RowApp(App[None]):
        def compose(self) -> ComposeResult:
            yield EntryRow(vm)

    try:
        app = _RowApp()
        async with app.run_test(size=(80, 5)):
            row = app.query_one(EntryRow)
            await wait_until(lambda: row.region.width > 0, what="the row laid out")
            frame = terminal_frame(app)

            assert_no_data_control_sequences(frame)
            assert f"{DATA_CONTROL_SEQUENCES_SHOWN[:23]}…" in frame
            assert DATA_CONTROL_SEQUENCES_SHOWN in str(row.tooltip)
            assert vm.name == DATA_CONTROL_SEQUENCES
    finally:
        vm.dispose()
        hub.dispose()


@pytest.mark.asyncio
async def test_pane_mounts_and_populates_rows() -> None:
    hub: MessageHub[Message] = MessageHub()
    dispatcher = NULL_DISPATCHER
    fs = await _seed()
    vm = PaneVM(provider=fs, hub=hub, dispatcher=dispatcher, id_prefix="pane.test")
    vm.construct()
    await vm.setup()
    try:

        class _App(App[None]):
            def compose(self) -> ComposeResult:
                yield Pane(vm, hub=hub, id="pane")

        app = _App()
        async with app.run_test(size=(120, 30)):
            await wait_until(
                lambda: len(app.query(EntryRow)) == 5,
                what="pane initial listing mounted",
            )
            rows = app.query(EntryRow)
            assert len(rows) == 5  # data dir + 4 files
    finally:
        vm.dispose()
        hub.dispose()


@pytest.mark.asyncio
async def test_pane_footer_reacts_to_post_mount_viewmodel_change() -> None:
    hub: MessageHub[Message] = MessageHub()
    dispatcher = NULL_DISPATCHER
    vm = PaneVM(
        provider=await _seed(),
        hub=hub,
        dispatcher=dispatcher,
        id_prefix="pane.test",
    )
    vm.construct()
    await vm.setup()
    try:

        class _App(App[None]):
            def compose(self) -> ComposeResult:
                yield Pane(vm, hub=hub, id="pane")

        app = _App()
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            await pilot.pause()
            pane = app.query_one(Pane)
            footer = pane.query_one(".pane-footer", Static)

            vm.toggle_mark_at(0)
            await wait_until(
                lambda: str(footer.render()) == vm.viewmodel.summary,
                what="pane footer projected marked summary",
            )

            assert "marked" in str(footer.render())
            assert str(footer.render()) == vm.viewmodel.summary
    finally:
        vm.dispose()
        hub.dispose()


@pytest.mark.asyncio
async def test_pane_reconciles_viewmodel_change_between_compose_and_mount() -> None:
    hub: MessageHub[Message] = MessageHub()
    dispatcher = NULL_DISPATCHER
    vm = PaneVM(
        provider=await _seed(),
        hub=hub,
        dispatcher=dispatcher,
        id_prefix="pane.test",
    )
    vm.construct()
    await vm.setup()

    class _RacingPane(Pane):
        def compose(self) -> ComposeResult:
            children = list(super().compose())
            vm.toggle_mark_at(0)
            yield from children

    try:

        class _App(App[None]):
            def compose(self) -> ComposeResult:
                yield _RacingPane(vm, hub=hub, id="pane")

        app = _App()
        async with app.run_test(size=(120, 30)):
            await wait_until(
                lambda: str(app.query_one(".pane-footer", Static).render()) == vm.viewmodel.summary,
                what="pane footer reconciled mount-time viewmodel change",
            )
            footer = app.query_one(".pane-footer", Static)

            assert "marked" in vm.viewmodel.summary
            assert str(footer.render()) == vm.viewmodel.summary
    finally:
        vm.dispose()
        hub.dispose()


@pytest.mark.asyncio
async def test_pane_renders_loading_placeholder_for_state() -> None:
    """The pane swaps its placeholder for 'loading...' when its view model
    enters LOADING. The pane starts EMPTY, so the test first waits for the
    empty placeholder and then proves the swap."""
    hub: MessageHub[Message] = MessageHub()
    dispatcher = NULL_DISPATCHER
    fs = InMemoryFS()  # empty
    vm = PaneVM(provider=fs, hub=hub, dispatcher=dispatcher, id_prefix="pane.test")
    vm.construct()
    await vm.setup()
    try:

        class _App(App[None]):
            def compose(self) -> ComposeResult:
                yield Pane(vm, hub=hub, id="pane")

        app = _App()
        async with app.run_test(size=(120, 30)):
            await wait_until(
                lambda: len(app.query(".pane-placeholder")) == 1,
                what="empty pane placeholder mounted",
            )
            # No rows; instead, a placeholder.
            rows = app.query(EntryRow)
            assert len(rows) == 0

            vm._set_state(PaneState.LOADING)
            await wait_until(
                lambda: [str(p.render()) for p in app.query(".pane-placeholder")] == ["loading..."],
                what="loading placeholder replaced the empty one",
            )
    finally:
        vm.dispose()
        hub.dispose()


@pytest.mark.asyncio
async def test_pane_dynamic_mount_with_unreachable_state_does_not_crash() -> None:
    """Regression for the boot-time MountError when the pane lands in a
    non-IDLE state and is mounted dynamically (not yielded from compose).

    The real app at ``AwsTuiApp._mount_initial_service_view`` calls
    ``host.mount(DualPane(...))`` from inside the App's own ``on_mount``.
    That dynamic mount sequence — Pane gets added to the tree, its
    ``compose`` yields ``VerticalScroll(id='pane-body')``, then
    ``Pane.on_mount`` fires — leaves ``pane-body`` mid-mount when
    ``Pane.on_mount`` runs. Pre-fix, ``on_mount`` called
    ``self._render_body()`` synchronously, which immediately tried to
    ``body.mount(Static(placeholder_text))`` — raising
    ``MountError: Can't mount widget(s) before VerticalScroll(id='pane-body')
    is mounted`` whenever the pane had a placeholder to render (any
    non-IDLE state at boot — UNREACHABLE / FORBIDDEN / AUTH_REQUIRED /
    EMPTY / LOADING / ERROR).

    The user-visible trigger: an S3-compatible connection whose endpoint
    is unreachable (e.g., MinIO not running). The connection probe at
    boot drives the pane to ``UNREACHABLE``, the placeholder text is
    populated, and the app crashes on first render.

    Fix: ``on_mount`` now defers ``_render_body`` via
    ``call_after_refresh`` — same pattern every other ``_render_body``
    caller already uses.
    """

    from textual.containers import Container

    from aws_tui.domain.filesystem import (
        FileSystemProvider,
        ProgressCallback,
        ProviderUnreachableError,
    )
    from aws_tui.vm.file_manager.pane_vm import PaneState

    class _UnreachableProvider(FileSystemProvider):
        """Test provider that always raises ProviderUnreachableError.

        Models the user's scenario: an S3-compatible endpoint (MinIO,
        R2, etc.) that's offline at app boot.
        """

        async def list(self, _path: PathRef) -> list[FileEntry]:
            raise ProviderUnreachableError("Could not connect to the endpoint URL")

        async def stat(self, _path: PathRef) -> FileEntry:  # pragma: no cover
            raise ProviderUnreachableError("Could not connect")

        async def read_stream(
            self, _path: PathRef, *, chunk_size: int = 8 * 1024 * 1024
        ) -> AsyncIterator[bytes]:  # pragma: no cover
            raise ProviderUnreachableError("Could not connect")

        async def write_stream(
            self,
            _path: PathRef,
            _chunks: AsyncIterator[bytes],
            *,
            total_size: int | None = None,
            progress: ProgressCallback | None = None,
            overwrite: bool = False,
            stage_claim: Callable[[str], None] | None = None,
        ) -> None:  # pragma: no cover
            raise ProviderUnreachableError("Could not connect")

        async def delete(
            self, _path: PathRef, *, expected_etag: str | None = None
        ) -> None:  # pragma: no cover
            raise ProviderUnreachableError("Could not connect")

        async def delete_empty_directory(
            self, _path: PathRef, *, expected_etag: str | None = None
        ) -> None:  # pragma: no cover
            raise ProviderUnreachableError("Could not connect")

        async def mkdir(self, _path: PathRef) -> None:  # pragma: no cover
            raise ProviderUnreachableError("Could not connect")

        async def rename(self, _src: PathRef, _dst: PathRef) -> None:  # pragma: no cover
            raise ProviderUnreachableError("Could not connect")

    hub: MessageHub[Message] = MessageHub()
    dispatcher = NULL_DISPATCHER
    left_vm = PaneVM(
        provider=_UnreachableProvider(),
        hub=hub,
        dispatcher=dispatcher,
        id_prefix="pane.left",
    )
    right_vm = PaneVM(
        provider=_UnreachableProvider(),
        hub=hub,
        dispatcher=dispatcher,
        id_prefix="pane.right",
    )
    left_vm.construct()
    right_vm.construct()
    await left_vm.setup()  # drives left into UNREACHABLE
    await right_vm.setup()  # drives right into UNREACHABLE
    assert left_vm.state is PaneState.UNREACHABLE
    assert left_vm.viewmodel.placeholder_text is not None  # there IS something to mount

    # The real-app crash path is:
    #   AwsTuiApp.on_mount → host.mount(DualPane(...))
    #   DualPane.compose yields Horizontal containing two Panes
    #   Pane.compose yields VerticalScroll(id='pane-body')
    #   Pane.on_mount fires while pane-body is still mid-mount
    # Pre-fix: synchronous _render_body call → body.mount(Static) → MountError.
    dual_vm = DualPaneVM(
        left=left_vm,
        right=right_vm,
        hub=hub,
        dispatcher=dispatcher,
        transfer_journal=TransferJournal(base_dir=temporary_directory("aws-tui-test-")),
    )
    dual_vm.construct()
    try:

        class _App(App[None]):
            """Mounts the DualPane dynamically from on_mount, exactly
            mirroring AwsTuiApp._mount_initial_service_view."""

            def compose(self) -> ComposeResult:
                yield Container(id="host")

            async def on_mount(self) -> None:
                host = self.query_one("#host", Container)
                host.mount(DualPane(dual_vm, hub=hub, id="content-dual-pane"))

        app = _App()
        async with app.run_test(size=(120, 30)):
            await wait_until(
                lambda: (
                    len(app.query("#pane-left .pane-placeholder")) == 1
                    and len(app.query("#pane-right .pane-placeholder")) == 1
                ),
                what="both dynamically mounted pane placeholders rendered",
            )
            # No exception => no MountError on the deferred render.
            left_placeholder = app.query("#pane-left .pane-placeholder")
            right_placeholder = app.query("#pane-right .pane-placeholder")
            assert len(left_placeholder) == 1, "left pane should have one placeholder Static"
            assert len(right_placeholder) == 1, "right pane should have one placeholder Static"
            assert "unreachable" in str(left_placeholder[0].render())
    finally:
        dual_vm.dispose()
        hub.dispose()


@pytest.mark.asyncio
async def test_pane_set_focused_adds_class() -> None:
    hub: MessageHub[Message] = MessageHub()
    dispatcher = NULL_DISPATCHER
    fs = await _seed()
    vm = PaneVM(provider=fs, hub=hub, dispatcher=dispatcher, id_prefix="pane.test")
    vm.construct()
    await vm.setup()
    try:

        class _App(App[None]):
            def compose(self) -> ComposeResult:
                yield Pane(vm, hub=hub, id="pane")

        app = _App()
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            pane = app.query_one(Pane)
            pane.set_focused(True)
            assert "-focused" in pane.classes
            pane.set_focused(False)
            assert "-focused" not in pane.classes
    finally:
        vm.dispose()
        hub.dispose()


@pytest.mark.asyncio
async def test_dual_pane_mounts_with_two_panes(tmp_path: Path) -> None:
    hub: MessageHub[Message] = MessageHub()
    dispatcher = NULL_DISPATCHER
    left_fs = await _seed()
    right_fs = InMemoryFS()
    left = PaneVM(provider=left_fs, hub=hub, dispatcher=dispatcher, id_prefix="left")
    right = PaneVM(provider=right_fs, hub=hub, dispatcher=dispatcher, id_prefix="right")
    dual = DualPaneVM(
        left=left,
        right=right,
        hub=hub,
        dispatcher=dispatcher,
        transfer_journal=TransferJournal(base_dir=tmp_path / "journal"),
    )
    dual.construct()
    await dual.setup()
    try:

        class _App(App[None]):
            def compose(self) -> ComposeResult:
                yield DualPane(dual, hub=hub)

        app = _App()
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause()
            panes = app.query(Pane)
            assert len(panes) == 2
            # Initially left focused per FocusedPane default.
            left_w = app.query_one("#pane-left", Pane)
            right_w = app.query_one("#pane-right", Pane)
            assert "-focused" in left_w.classes
            assert "-focused" not in right_w.classes

            # Switching focus toggles class.
            dual.switch_focus_command.execute()
            await wait_until(
                lambda: "-focused" in right_w.classes and "-focused" not in left_w.classes,
                what="right pane focus projected",
            )
            assert "-focused" in right_w.classes
            assert "-focused" not in left_w.classes
            assert dual.focused is FocusedPane.RIGHT
    finally:
        dual.dispose()
        hub.dispose()


# ── Truncated-name tooltips and path copying ──────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["entry", "border"])
async def test_rendered_tooltips_preserve_brackets_in_file_and_path_names(target: str) -> None:
    hub: MessageHub[Message] = MessageHub()
    fs = InMemoryFS()
    folder = "[bold]folder"
    name = "a-long-prefix-[bold]report.csv"
    await fs.mkdir(PathRef((folder,)))
    await fs.write_stream(PathRef((folder, name)), _astream(b"x"))
    vm = PaneVM(provider=fs, hub=hub, dispatcher=NULL_DISPATCHER, id_prefix="pane.test")
    vm.construct()
    await vm.setup()
    try:

        class _App(App[None]):
            TOOLTIP_DELAY = 0.01

            def compose(self) -> ComposeResult:
                yield Pane(vm, hub=hub, id="pane")

        app = _App()
        async with app.run_test(size=(60, 20), tooltips=True) as pilot:
            await vm.navigate_to(PathRef((folder,)))
            await wait_until(
                lambda: any(row.entry_vm.name == name for row in app.query(EntryRow)),
                what="bracketed row mounted",
            )
            if target == "entry":
                row = next(row for row in app.query(EntryRow) if row.entry_vm.name == name)
                await wait_until(lambda: row.tooltip is not None, what="truncated name tooltip")
                await pilot.hover(row, offset=(4, 0))
                expected = f"{name}\n\n{vm.entry_tooltip_hint}"
            else:
                await pilot.hover(Pane, offset=(4, 0))
                expected = f"{vm.viewmodel.copy_path}\n\n{vm.path_tooltip_hint}"
            tooltip = app.screen.query_one(Tooltip)
            await wait_until(lambda: tooltip.display, what="actual tooltip displayed")
            rendered = tooltip.render()
            assert isinstance(rendered, Content)
            assert rendered.plain == expected
    finally:
        vm.dispose()
        hub.dispose()


@pytest.mark.asyncio
async def test_truncated_names_get_a_tooltip_and_short_ones_do_not() -> None:
    """A tooltip is the only way to read a name the NAME column cut off.

    It carries the copy *keystroke* rather than a clickable icon: Textual's
    ``Tooltip`` is a ``Static`` and cannot host an interactive child, and
    ``Screen._maybe_clear_tooltip`` dismisses it the moment the pointer stops
    being over this row -- so a button drawn inside it could never be reached.

    What the row decides is *whether* a tooltip appears, which depends on
    whether the NAME column actually cut the name off and is therefore a
    rendered-surface measurement. What it says comes from the pane view
    model.
    """
    hub: MessageHub[Message] = MessageHub()
    dispatcher = NULL_DISPATCHER
    fs = InMemoryFS()
    long_name = "an-extremely-long-file-name-that-cannot-fit-the-column.txt"
    await fs.write_stream(PathRef((long_name,)), _astream(b"x"))
    await fs.write_stream(PathRef(("ok.txt",)), _astream(b"y"))
    vm = PaneVM(provider=fs, hub=hub, dispatcher=dispatcher, id_prefix="pane.test")
    vm.construct()
    await vm.setup()
    try:

        class _App(App[None]):
            def compose(self) -> ComposeResult:
                yield Pane(vm, hub=hub, id="pane")

        app = _App()
        async with app.run_test(size=(60, 20)):
            await wait_until(
                lambda: (
                    len(app.query(EntryRow)) == 2
                    and any(
                        row.entry_vm.name == long_name and row.tooltip is not None
                        for row in app.query(EntryRow)
                    )
                ),
                what="truncated entry tooltip populated",
            )
            tips = {r.entry_vm.name: r.tooltip for r in app.query(EntryRow)}

            assert tips[long_name] is not None, "a cut-off name must be readable somehow"
            assert long_name in str(tips[long_name])
            # Asserted against the view model's own string, not a literal
            # repeated here: the sentence -- including which key it names --
            # is ``PaneVM.entry_tooltip_hint``'s to decide, and a duplicated
            # literal would let the widget start composing its own again
            # without this test noticing.
            assert vm.entry_tooltip_hint in str(tips[long_name])
            # It names the CURSOR entry: ``p`` copies whatever the cursor is
            # on, which is not necessarily the row the pointer rests on.
            assert "cursor entry" in vm.entry_tooltip_hint
            # A row is not a copy click target -- clicking it moves the
            # cursor (see ``test_clicking_a_row_selects_it_rather_than_copying``),
            # so the tooltip must not offer a click the way the border's does.
            assert "click" not in str(tips[long_name])
            # A tooltip echoing a fully visible name is noise on every row.
            assert tips["ok.txt"] is None
    finally:
        vm.dispose()
        hub.dispose()


@pytest.mark.asyncio
async def test_border_row_hover_offers_the_path_and_click_copies_it() -> None:
    """The path lives in the border, which is chrome and not a child widget.

    Textual still reports pointer position relative to the pane over its
    border, so hover and click on row 0 are the affordance. The tooltip is
    attached only while the pointer is on that row -- otherwise it would appear
    anywhere over the pane.
    """
    hub: MessageHub[Message] = MessageHub()
    dispatcher = NULL_DISPATCHER
    vm = PaneVM(provider=await _seed(), hub=hub, dispatcher=dispatcher, id_prefix="pane.test")
    vm.construct()
    await vm.setup()
    copied: list[tuple[str, str]] = []
    try:
        # ``copy_value`` is the app-level seam the pane hands values to.
        # The pane deliberately does not call ``copy_to_clipboard``
        # itself: only the app can tell an OSC 52 write that vanished
        # from one the OS clipboard actually took, and only the app has
        # the toast stack to say which happened.
        class _App(App[None]):
            def compose(self) -> ComposeResult:
                yield Pane(vm, hub=hub, id="pane")

            def copy_value(self, value: str, label: str) -> None:
                copied.append((value, label))

        app = _App()
        async with app.run_test(size=(80, 20)) as pilot:
            await pilot.pause()
            await pilot.pause()
            pane = app.query_one(Pane)

            # The border title is the path and nothing else. The trailing
            # U+1F4CB spent two cells of a title that truncates, to hint at
            # a mouse-only affordance the tooltip already names in words.
            # (``_BorderTitle.__get__`` re-serialises to markup, but this
            # path has nothing to escape, so it is the painted text.)
            assert "\U0001f4cb" not in str(pane.border_title)
            assert str(pane.border_title) == vm.viewmodel.border_title

            await pilot.hover(Pane, offset=(4, 0))
            await wait_until(
                lambda: pane.tooltip is not None and vm.viewmodel.copy_path in str(pane.tooltip),
                what="pane path tooltip shown",
            )
            assert pane.tooltip is not None
            assert vm.viewmodel.copy_path in str(pane.tooltip)
            # Again the view model's string rather than a copy of it. The
            # key leads -- it is the affordance that works with no pointer --
            # but the click survives in words, because with the glyph gone
            # nothing else advertises that the border is a target at all.
            assert vm.path_tooltip_hint in str(pane.tooltip)
            assert "click here" in vm.path_tooltip_hint

            await pilot.click(Pane, offset=(4, 0))
            await wait_until(
                lambda: copied == [(vm.viewmodel.copy_path, "path")],
                what="pane path copied",
            )
            assert copied == [(vm.viewmodel.copy_path, "path")]
    finally:
        vm.dispose()
        hub.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("folder", ["[draft]", "[Draft]", "[_old]", "[$HOME]", "[WIP v2]"])
async def test_a_bracketed_path_still_renders_literally_in_the_border(folder: str) -> None:
    """Dropping the glyph must not take the markup escape with it.

    Textual's ``_BorderTitle`` descriptor runs every assigned value through
    ``Content.from_markup`` and there is no per-widget knob to disable it.
    ``[draft]`` parses as a style tag and is swallowed whole, so an
    unescaped title would paint ``/`` where the user's folder name should
    be. Nothing pinned that before; the assignment is now one expression
    instead of an f-string, which is exactly the shape somebody
    "simplifies" by inlining the raw value.

    The first folder is named for the docstring's own example. A numeric one
    (``releases[2025]``) would not discriminate: an all-digit tag name is
    invalid markup and survives verbatim either way. ``rich.markup.escape``
    escapes ``[`` only before a lowercase letter, ``#``, ``/`` or ``@``, so
    the other folders were swallowed even with the escape in place.
    """
    hub: MessageHub[Message] = MessageHub()
    dispatcher = NULL_DISPATCHER
    fs = InMemoryFS()
    await fs.mkdir(PathRef((folder,)))
    await fs.write_stream(PathRef((folder, "notes.txt")), _astream(b"n"))
    vm = PaneVM(provider=fs, hub=hub, dispatcher=dispatcher, id_prefix="pane.test")
    vm.construct()
    await vm.setup()
    try:

        class _App(App[None]):
            def compose(self) -> ComposeResult:
                yield Pane(vm, hub=hub, id="pane")

        app = _App()
        async with app.run_test(size=(80, 20)) as pilot:
            await pilot.pause()
            await pilot.pause()
            await vm.navigate_to(PathRef((folder,)))
            await wait_until(
                lambda: (
                    vm.viewmodel.border_title == f"/{folder}"
                    and any(row.entry_vm.name == "notes.txt" for row in app.query(EntryRow))
                ),
                what="bracketed path title and listing projected",
            )

            assert vm.viewmodel.border_title == f"/{folder}"
            # Read the Content that the border paints. ``__get__`` hands back
            # markup that Textual re-escapes only before a lowercase letter, so
            # parsing it again loses ``[Draft]`` even when the border shows it.
            # Drop the escape in ``_apply_border_title`` and ``[draft]`` is
            # consumed as a style tag: this reads ``/``.
            title = app.query_one(Pane)._border_title
            assert title is not None
            assert title.plain == f"/{folder}"
            assert app.query_one("#pane-body", VerticalScroll).query(EntryRow)
    finally:
        vm.dispose()
        hub.dispose()


@pytest.mark.asyncio
async def test_a_path_and_identity_with_control_sequences_show_them_as_escapes() -> None:
    """ESC and 8-bit CSI in a folder or connection name reached the terminal as written.

    The border title, the border subtitle, the error placeholder (``str(exc)``
    names the path) and the path tooltip all wrote them raw. The copy action
    keeps the real path.
    """
    hub: MessageHub[Message] = MessageHub()
    vm = PaneVM(
        provider=InMemoryFS(),
        initial_path=PathRef((DATA_CONTROL_SEQUENCES,)),
        hub=hub,
        dispatcher=NULL_DISPATCHER,
        id_prefix="pane.test",
        identity_label=DATA_CONTROL_SEQUENCES,
    )
    vm.construct()
    await vm.setup()
    try:

        class _ThemedApp(App[None]):
            CSS = ThemeStore().load_builtin("carbon")
            TOOLTIP_DELAY = 0.01

            def compose(self) -> ComposeResult:
                yield Pane(vm, hub=hub, id="pane")

        app = _ThemedApp()
        async with app.run_test(size=(100, 20), tooltips=True) as pilot:
            await wait_until(
                lambda: any(p.region.width > 0 for p in app.query(".pane-placeholder")),
                what="error placeholder laid out",
            )
            frame = terminal_frame(app)

            assert_no_data_control_sequences(frame)
            # Title, subtitle and the placeholder that names the missing path.
            assert frame.count(DATA_CONTROL_SEQUENCES_SHOWN) == 3

            await pilot.hover(Pane, offset=(4, 0))
            tooltip = app.screen.query_one(Tooltip)
            await wait_until(lambda: tooltip.display, what="path tooltip displayed")
            assert_no_data_control_sequences(terminal_frame(app))
            rendered = tooltip.render()
            assert isinstance(rendered, Content)
            assert rendered.plain.startswith(f"/{DATA_CONTROL_SEQUENCES_SHOWN}\n\n")
            assert vm.viewmodel.copy_path == f"/{DATA_CONTROL_SEQUENCES}"
    finally:
        vm.dispose()
        hub.dispose()


@pytest.mark.asyncio
async def test_clicking_a_row_selects_it_rather_than_copying() -> None:
    """EntryRow delegates its click to the pane with a ROW-relative offset,
    where ``y`` is also 0 -- so the border check must not fire for row clicks."""
    hub: MessageHub[Message] = MessageHub()
    dispatcher = NULL_DISPATCHER
    vm = PaneVM(provider=await _seed(), hub=hub, dispatcher=dispatcher, id_prefix="pane.test")
    vm.construct()
    await vm.setup()
    copied: list[tuple[str, str]] = []
    try:

        class _App(App[None]):
            def compose(self) -> ComposeResult:
                yield Pane(vm, hub=hub, id="pane")

            def copy_value(self, value: str, label: str) -> None:
                copied.append((value, label))

        app = _App()
        async with app.run_test(size=(80, 20)) as pilot:
            await wait_until(
                lambda: (
                    len(app.query(EntryRow)) == len(vm.filtered_entries)
                    and all(row.is_mounted and row.size.width > 0 for row in app.query(EntryRow))
                ),
                what="initial pane entry rows mounted and laid out",
            )
            rows = list(app.query(EntryRow))
            assert rows

            await pilot.click(rows[-1])
            # Deliver the click before asserting that no clipboard request was emitted.
            await pilot.pause()

            assert copied == [], "a row click selects; it must not reach the clipboard"
    finally:
        vm.dispose()
        hub.dispose()


@pytest.mark.asyncio
async def test_border_click_never_writes_the_clipboard_from_the_pane() -> None:
    """The pane hands the value up; it does not write the clipboard itself.

    ``Pane`` used to own a private ``_copy_to_clipboard`` that called
    ``App.copy_to_clipboard`` and then announced "Copied" -- a second copy
    of the same lie, on a widget with no way to find out whether OSC 52
    reached anything. Deleting it is only durable if something fails when
    it comes back.
    """
    hub: MessageHub[Message] = MessageHub()
    dispatcher = NULL_DISPATCHER
    vm = PaneVM(provider=await _seed(), hub=hub, dispatcher=dispatcher, id_prefix="pane.test")
    vm.construct()
    await vm.setup()
    handed_up: list[tuple[str, str]] = []
    written: list[str] = []
    try:

        class _App(App[None]):
            def compose(self) -> ComposeResult:
                yield Pane(vm, hub=hub, id="pane")

            def copy_value(self, value: str, label: str) -> None:
                handed_up.append((value, label))

            def copy_to_clipboard(self, text: str) -> None:
                written.append(text)

        app = _App()
        async with app.run_test(size=(80, 20)) as pilot:
            await pilot.pause()
            await pilot.pause()

            await pilot.click(Pane, offset=(4, 0))
            await wait_until(
                lambda: handed_up == [(vm.viewmodel.copy_path, "path")],
                what="pane copy request handed to app",
            )

            assert handed_up == [(vm.viewmodel.copy_path, "path")]
            assert written == [], "the pane must not reach the terminal write itself"
    finally:
        vm.dispose()
        hub.dispose()


# ── Per-VM binding and hub fan-out ────────────────────────────────────────


async def _seed_n(count: int) -> InMemoryFS:
    """A filesystem with exactly ``count`` files at the root (no ``..``)."""
    fs = InMemoryFS()
    for index in range(count):
        await fs.write_stream(PathRef((f"file-{index:04d}.txt",)), _astream(b"x"))
    return fs


def _bound_observers(subject: ObserverSafeSubject[str]) -> int:
    """How many live subscriptions a per-VM Observable is carrying.

    Two private layers deep on purpose, and the same reach the hub-side
    assertion has always made with ``hub._subject.observers``: an observer
    count is not a public surface on either side, and exposing one on the
    view models purely so a test could read it would put test scaffolding in
    production code. ``ObserverSafeSubject`` wraps a plain ``rx.Subject``;
    its observer list is the binding, counted.
    """
    return len(subject._subject.observers)


def _pool_settled(node: App[Any] | Screen[Any]) -> bool:
    """One pane whose row pool is mounted and matches its bound window."""
    panes = list(node.query(Pane))
    rows = list(node.query(EntryRow))
    return (
        len(panes) == 1
        and len(rows) > 2
        and len(rows) == len(panes[0]._window)
        and all(row.is_mounted for row in rows)
    )


def _single_pane_app(vm: PaneVM, hub: MessageHub[Message]) -> App[None]:
    """One-pane host app. A factory rather than a class defined in the caller's
    loop body so the closure binds the arguments, not the loop variables."""

    class _App(App[None]):
        def compose(self) -> ComposeResult:
            yield Pane(vm, hub=hub, id="pane")

    return _App()


@pytest.fixture
async def pane_row_click(
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[tuple[PaneVM, Pilot[None], EntryRow, list[int]]]:
    hub: MessageHub[Message] = MessageHub()
    vm = PaneVM(provider=await _seed(), hub=hub, dispatcher=NULL_DISPATCHER, id_prefix="pane.test")
    vm.construct()
    activations: list[int] = []

    async def record_activation(index: int) -> None:
        activations.append(index)

    monkeypatch.setattr(vm, "activate", record_activation)
    try:
        await vm.setup()
        app = _single_pane_app(vm, hub)
        async with app.run_test(size=(120, 30)) as pilot:
            await wait_until(
                lambda: (
                    len(app.query(EntryRow)) == len(vm.filtered_entries)
                    and all(row.is_mounted and row.size.width > 0 for row in app.query(EntryRow))
                ),
                what="initial pane entry rows mounted and laid out",
            )
            yield vm, pilot, app.query(EntryRow)[1], activations
    finally:
        vm.dispose()
        hub.dispose()


@pytest.mark.asyncio
async def test_click_on_another_row_only_moves_the_cursor(
    pane_row_click: tuple[PaneVM, Pilot[None], EntryRow, list[int]],
) -> None:
    vm, pilot, row, activations = pane_row_click
    assert vm.selected_entry is not row.entry_vm

    assert await pilot.click(row)
    await pilot.pause()

    assert vm.selected_entry is row.entry_vm
    assert activations == []


@pytest.mark.asyncio
async def test_click_on_the_cursor_row_activates_it_once(
    pane_row_click: tuple[PaneVM, Pilot[None], EntryRow, list[int]],
) -> None:
    vm, pilot, row, activations = pane_row_click
    vm.move_cursor_to(1)
    await pilot.pause()
    assert vm.selected_entry is row.entry_vm

    assert await pilot.click(row)
    await pilot.pause()

    assert vm.selected_entry is row.entry_vm
    assert activations == [1]


@pytest.mark.asyncio
async def test_first_click_on_the_other_panes_cursor_row_only_switches_focus(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first click on the unfocused pane's cursor row also opened that row."""
    hub: MessageHub[Message] = MessageHub()
    left = PaneVM(provider=await _seed(), hub=hub, dispatcher=NULL_DISPATCHER, id_prefix="left")
    right = PaneVM(provider=await _seed(), hub=hub, dispatcher=NULL_DISPATCHER, id_prefix="right")
    dual = DualPaneVM(
        left=left,
        right=right,
        hub=hub,
        dispatcher=NULL_DISPATCHER,
        transfer_journal=TransferJournal(base_dir=tmp_path / "journal"),
    )
    dual.construct()
    activations: list[int] = []

    async def record_activation(index: int) -> None:
        activations.append(index)

    monkeypatch.setattr(right, "activate", record_activation)
    await dual.setup()
    try:

        class _App(App[None]):
            def compose(self) -> ComposeResult:
                yield DualPane(dual, hub=hub)

        app = _App()
        async with app.run_test(size=(120, 40)) as pilot:
            right_pane = app.query_one("#pane-right", Pane)
            await wait_until(
                lambda: (
                    len(right_pane.query(EntryRow)) == len(right.filtered_entries)
                    and all(r.is_mounted and r.size.width > 0 for r in right_pane.query(EntryRow))
                ),
                what="right pane entry rows mounted and laid out",
            )
            row = next(r for r in right_pane.query(EntryRow) if r.entry_vm is right.selected_entry)
            assert dual.focused is FocusedPane.LEFT

            assert await pilot.click(row)
            await pilot.pause()

            assert dual.focused_pane is right
            assert right.selected_entry is row.entry_vm
            assert activations == []

            assert await pilot.click(row)
            await pilot.pause()

            assert activations == [right.cursor_index]
    finally:
        dual.dispose()
        hub.dispose()


@pytest.mark.asyncio
async def test_clicking_the_other_panes_header_moves_textual_focus_with_the_pane(
    tmp_path: Path,
) -> None:
    """The VM switched panes but Textual focus stayed in the other pane's body.

    Space, c and the other pane keys follow Textual focus first, so they acted
    on the pane the user had just left.
    """
    hub: MessageHub[Message] = MessageHub()
    left = PaneVM(provider=await _seed(), hub=hub, dispatcher=NULL_DISPATCHER, id_prefix="left")
    right = PaneVM(provider=await _seed(), hub=hub, dispatcher=NULL_DISPATCHER, id_prefix="right")
    dual = DualPaneVM(
        left=left,
        right=right,
        hub=hub,
        dispatcher=NULL_DISPATCHER,
        transfer_journal=TransferJournal(base_dir=tmp_path / "journal"),
    )
    dual.construct()
    await dual.setup()
    try:

        class _App(App[None]):
            def compose(self) -> ComposeResult:
                yield DualPane(dual, hub=hub)

        app = _App()
        async with app.run_test(size=(120, 40)) as pilot:
            left_pane = app.query_one("#pane-left", Pane)
            right_pane = app.query_one("#pane-right", Pane)
            await wait_until(
                lambda: (
                    len(left_pane.query(EntryRow)) == len(left.filtered_entries)
                    and all(r.is_mounted and r.size.width > 0 for r in left_pane.query(EntryRow))
                ),
                what="left pane entry rows mounted and laid out",
            )
            assert await pilot.click(left_pane.query(EntryRow)[1])
            await wait_until(
                lambda: app.focused is not None and left_pane in app.focused.ancestors,
                what="Textual focus in the left pane body",
            )

            assert await pilot.click(right_pane.query_one(".column-header"))
            await wait_until(lambda: dual.focused is FocusedPane.RIGHT, what="right pane focus")
            await wait_until(
                lambda: app.focused is not None and right_pane in app.focused.ancestors,
                what="Textual focus in the right pane",
            )
    finally:
        dual.dispose()
        hub.dispose()


@pytest.mark.asyncio
async def test_the_view_layer_binds_per_view_model_and_never_to_the_hub() -> None:
    """The pane's hub fan-out must not scale with the number of rows — and,
    now that the pane binds too, must not exist at all.

    Constraint 24 forbids asserting wall-clock time, so the invariant is
    asserted structurally instead: the observers attached to the hub's
    subject with 5 rows mounted must equal those with 200 rows mounted.

    Before this branch each ``EntryRow`` carried its own two-property hub
    subscription on top of the pane's six, making the observer count
    ``6 + 2N`` exactly — 16 at 5 rows, 406 at 200. Because ``MessageHub``
    fans every message out to every observer, that made each keystroke
    O(N) in observer callbacks and the pane O(N²) overall.

    Flatness alone would now be satisfied by a view layer that listens to
    nothing, so it is not asserted alone. The positive control is the
    binding itself, counted on the per-VM subjects: the ``Pane`` holds
    exactly one observer on ``PaneVM.on_property_changed`` and each
    ``EntryRow`` exactly one on its own ``EntryVM``'s. N subjects with one
    observer each deliver one callback per change, where one stream with N
    observers delivered N. Since #768 the pane mounts rows only around the
    viewport, so the bound entries are the pool's, not the whole listing.
    """
    hub_counts: dict[int, int] = {}
    pane_observers: dict[int, int] = {}
    entry_observers: dict[int, int] = {}
    mounted: dict[int, int] = {}
    for row_count in (5, 200):
        hub: MessageHub[Message] = MessageHub()
        dispatcher = NULL_DISPATCHER
        vm = PaneVM(
            provider=await _seed_n(row_count),
            hub=hub,
            dispatcher=dispatcher,
            id_prefix="pane.test",
        )
        vm.construct()
        await vm.setup()
        try:
            app = _single_pane_app(vm, hub)
            async with app.run_test(size=(120, 30)):

                def pool_settled(app: App[None] = app) -> bool:
                    return _pool_settled(app)

                await wait_until(pool_settled, what="entry rows mounted for observer count")
                # Named precondition: the invariance below is meaningless
                # unless the rows are actually mounted at both sizes.
                mounted[row_count] = len(app.query(EntryRow))
                assert mounted[row_count] >= min(row_count, 5)
                hub_counts[row_count] = len(hub._subject.observers)
                pane_observers[row_count] = len(vm._property_changed_subject.observers)
                entry_observers[row_count] = sum(
                    _bound_observers(entry._on_property_changed) for entry in vm.filtered_entries
                )
        finally:
            vm.dispose()
            hub.dispose()

    assert hub_counts[5] == hub_counts[200], f"hub fan-out scales with row count: {hub_counts}"
    assert hub_counts[5] == 0, (
        f"a widget is still filtering the shared hub instead of binding: {hub_counts}"
    )
    assert pane_observers == {5: 1, 200: 1}, (
        f"the Pane is not bound to its own view model exactly once: {pane_observers}"
    )
    assert mounted[5] == 5, f"a short listing must mount every row: {mounted}"
    assert mounted[200] < 200, f"the row pool is not bounded: {mounted}"
    assert entry_observers == mounted, (
        f"one observer per row on its own EntryVM is the binding: {entry_observers}"
    )


@pytest.mark.asyncio
async def test_a_row_repaints_from_its_own_view_model_with_no_help_from_the_pane(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The row BINDS. Nothing pushes state into it.

    This is the MVVM contract stated as a test rather than as a comment: the
    entry's own view model is mutated directly, so ``PaneVM`` publishes
    nothing and the owning ``Pane`` is handed no property change at all —
    ``Pane._on_vm_property_changed`` is recorded and asserted empty. The row
    still flips ``-marked`` and repaints the ``*`` glyph, which is only
    possible if the repaint came from its own subscription to
    ``EntryVM.on_property_changed``.

    Discriminating by construction: under a design where the ``Pane`` drives
    its children (``EntryRow.sync_state`` and ``Pane._sync_marks``, both
    removed) this row would keep its stale paint forever, because the one
    thing that would have repainted it — the pane-level notify — provably
    never happens here.

    It deliberately bypasses ``PaneVM``, which V5 forbids in production code
    (``PaneVM.set_marked_entries`` exists for exactly that reason, and the
    transfer-flash test below exercises it). Bypassing it is what isolates
    the binding: it is the only remaining path to the paint.
    """
    hub: MessageHub[Message] = MessageHub()
    dispatcher = NULL_DISPATCHER
    vm = PaneVM(provider=await _seed(), hub=hub, dispatcher=dispatcher, id_prefix="pane.test")
    vm.construct()
    await vm.setup()
    try:
        app = _single_pane_app(vm, hub)
        async with app.run_test(size=(120, 30)) as pilot:
            await wait_until(
                lambda: (
                    len(app.query(EntryRow)) == len(vm.filtered_entries)
                    and all(row.is_mounted and row.size.width > 0 for row in app.query(EntryRow))
                ),
                what="initial pane entry rows mounted and laid out",
            )
            rows = list(app.query(EntryRow))
            # Named precondition: the row under test is the one bound to the
            # view model the assertions below mutate.
            assert len(rows) == len(vm.filtered_entries) == 5
            target = vm.filtered_entries[3]
            assert rows[3].entry_vm is target
            assert "-marked" not in rows[3].classes

            pane_notifications: list[str] = []
            original_handler = Pane._on_vm_property_changed

            def _recording_handler(self: Pane, property_name: str) -> None:
                pane_notifications.append(property_name)
                original_handler(self, property_name)

            monkeypatch.setattr(Pane, "_on_vm_property_changed", _recording_handler)

            target.set_marked(True)
            await wait_until(
                lambda: "-marked" in rows[3].classes and "*" in rows[3].render_line(0).text,
                what="entry mark painted from its own binding",
            )
            # Deliver queued notifications before checking the pane stayed silent.
            await pilot.pause()

            assert pane_notifications == [], (
                f"the Pane was told about this change and may have driven the row: {pane_notifications}"
            )
            assert "-marked" in rows[3].classes
            assert "*" in rows[3].render_line(0).text

            target.set_marked(False)
            await wait_until(
                lambda: "-marked" not in rows[3].classes and "*" not in rows[3].render_line(0).text,
                what="entry mark cleared from its own binding",
            )
            # Deliver queued notifications before checking the pane stayed silent.
            await pilot.pause()

            assert pane_notifications == []
            assert "-marked" not in rows[3].classes
            assert "*" not in rows[3].render_line(0).text
    finally:
        vm.dispose()
        hub.dispose()


@pytest.mark.asyncio
async def test_a_row_releases_its_binding_when_it_unmounts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``on_unmount`` must dispose the subscription ``on_mount`` opened.

    A binding that is never released is the failure mode that made the hub
    subscription expensive in the first place, just relocated: every
    ``_render_body`` would leave one live observer per row attached to a view
    model the DOM no longer shows, and a listing navigated through N times
    would repaint N detached widgets on every keystroke.

    Asserted behaviourally rather than by counting observers on a private
    subject: the removed row must not repaint when its entry changes, while a
    row that is still mounted must — the positive control is what stops this
    passing because the binding broke everywhere.
    """
    hub: MessageHub[Message] = MessageHub()
    dispatcher = NULL_DISPATCHER
    vm = PaneVM(provider=await _seed(), hub=hub, dispatcher=dispatcher, id_prefix="pane.test")
    vm.construct()
    await vm.setup()

    repainted: list[str] = []
    original_refresh = EntryRow.refresh

    def _counting_refresh(self: EntryRow, *args: Any, **kwargs: Any) -> Any:
        repainted.append(self.entry_vm.name)
        return original_refresh(self, *args, **kwargs)

    monkeypatch.setattr(EntryRow, "refresh", _counting_refresh)
    try:
        app = _single_pane_app(vm, hub)
        async with app.run_test(size=(120, 30)) as pilot:
            await wait_until(
                lambda: (
                    len(app.query(EntryRow)) == len(vm.filtered_entries)
                    and all(row.is_mounted and row.size.width > 0 for row in app.query(EntryRow))
                ),
                what="initial pane entry rows mounted and laid out",
            )
            rows = list(app.query(EntryRow))
            assert len(rows) == len(vm.filtered_entries) == 5
            detached = vm.filtered_entries[2]
            still_mounted = vm.filtered_entries[4]
            assert rows[2].entry_vm is detached

            await rows[2].remove()
            await wait_until(
                lambda: len(app.query(EntryRow)) == 4,
                what="removed entry row left the DOM",
            )
            assert len(app.query(EntryRow)) == 4
            repainted.clear()

            detached.set_marked(True)
            # Drain queued notifications before checking the detached binding stayed silent.
            await pilot.pause()
            assert repainted == [], (
                f"an unmounted row is still bound to its view model: {repainted}"
            )

            # Positive control: the mechanism still works for rows that are
            # actually on screen, so the silence above is a released
            # subscription and not a broken one.
            still_mounted.set_marked(True)
            await wait_until(
                lambda: repainted == [still_mounted.name],
                what="mounted row binding repainted",
            )
            # Drain queued repaint work before asserting the exact callback count.
            await pilot.pause()
            assert repainted == [still_mounted.name]
    finally:
        vm.dispose()
        hub.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("delayed_refresh", [False, True], ids=["normal", "queued-refresh"])
async def test_the_pane_releases_its_binding_when_it_unmounts(
    monkeypatch: pytest.MonkeyPatch,
    delayed_refresh: bool,
) -> None:
    """``on_unmount`` must dispose the subscription ``on_mount`` opened.

    ``Pane`` used to inherit ``HubSubscriberMixin``, which deliberately
    installs no ``on_unmount`` of its own and relies on each consumer calling
    ``unsubscribe_from_vm()`` (Constraint 22). Replacing the mixin with a
    direct binding does not retire that obligation, it inherits it: Textual
    offers a widget no other teardown hook, so a pane that forgets to release
    the subject keeps rebuilding a body that is no longer in the DOM, once
    per navigation, for the life of the view model.

    Both halves are asserted. The subject's observer count proves the
    subscription is gone; the render log proves the consequence — the
    detached pane does not react to a real ``navigate_to``. The positive
    control runs first, on the same pane, so a binding that was broken from
    the start could not produce this result.
    """
    hub: MessageHub[Message] = MessageHub()
    dispatcher = NULL_DISPATCHER
    fs = await _seed()
    await fs.write_stream(PathRef(("data", "one.txt")), _astream(b"1"))
    vm = PaneVM(provider=fs, hub=hub, dispatcher=dispatcher, id_prefix="pane.test")
    vm.construct()
    await vm.setup()
    try:

        class _App(App[None]):
            def compose(self) -> ComposeResult:
                yield _CountingPane(vm, hub=hub, id="pane")

        app = _App()
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            await pilot.pause()
            pane = app.query_one(_CountingPane)
            assert len(vm._property_changed_subject.observers) == 1, (
                "the pane never bound to its view model"
            )
            pane.render_log.clear()
            pane.body_notifies = 0

            # Positive control: while mounted, a navigation reaches it.
            await vm.navigate_to(PathRef(("data",)))
            await wait_until(
                lambda: pane.body_notifies > 0 and bool(pane.render_log),
                what="mounted pane received and rendered navigation",
            )
            assert pane.body_notifies > 0
            assert pane.render_log

            refresh_all = pane._refresh_all
            held_refresh = False
            if delayed_refresh:
                await wait_until(
                    lambda: not pane._body_refresh_pending and pane.render_log[-1][0] == "IDLE",
                    what="mounted navigation finished before queuing a delayed refresh",
                )

                def hold_refresh() -> None:
                    nonlocal held_refresh
                    held_refresh = True

                monkeypatch.setattr(pane, "_refresh_all", hold_refresh)
                vm.set_filter_command.execute("one")
                await wait_until(lambda: held_refresh, what="mounted filter refresh held")
                assert pane._body_refresh_pending

            await pane.remove()
            await wait_until(
                lambda: len(app.query(Pane)) == 0,
                what="removed pane left the DOM",
            )
            # Deliver renders queued before removal before measuring whether
            # later VM changes notify or rebuild the detached pane.
            await pilot.pause()
            # Named precondition: the pane really left the DOM.
            assert len(app.query(Pane)) == 0
            assert len(vm._property_changed_subject.observers) == 0, (
                "the unmounted pane is still bound to its view model"
            )

            pane.render_log.clear()
            pane.body_notifies = 0
            await vm.navigate_to(PathRef(()))
            if delayed_refresh:
                delivered = False

                def deliver_queued_refresh() -> None:
                    nonlocal delivered
                    refresh_all()
                    delivered = True

                # The screen retains callbacks even after their sending widget
                # leaves the DOM. Release the mounted refresh after removal and
                # a later navigation, through the real screen callback queue.
                app.screen.call_after_refresh(deliver_queued_refresh)
                await wait_until(lambda: delivered, what="pre-unmount refresh callback delivered")
            # Drain navigation notifications before asserting the detached pane stayed silent.
            await pilot.pause()

            assert pane.body_notifies == 0, (
                f"a detached pane is still being told about VM changes: {pane.body_notifies}"
            )
            assert pane.render_log == [], (
                f"a detached pane is still rebuilding its body: {pane.render_log}"
            )
    finally:
        vm.dispose()
        hub.dispose()


@pytest.mark.asyncio
async def test_cursor_move_flips_selected_and_repaints_the_cursor_glyph() -> None:
    """Moving the cursor must move ``-selected`` AND redraw the glyph.

    ``EntryRow.render`` draws ``cursor_glyph``/``mark_glyph`` from the VM, so a
    CSS class flip alone leaves the bar painted on the old row — Textual does
    not repaint content when classes change. ``render_line`` returns the
    widget's cached strip unless the widget was refreshed, so asserting on it
    (rather than on ``render()``, which recomputes unconditionally) is what
    proves the repaint actually happened.
    """
    hub: MessageHub[Message] = MessageHub()
    dispatcher = NULL_DISPATCHER
    vm = PaneVM(provider=await _seed(), hub=hub, dispatcher=dispatcher, id_prefix="pane.test")
    vm.construct()
    await vm.setup()
    try:

        class _App(App[None]):
            def compose(self) -> ComposeResult:
                yield Pane(vm, hub=hub, id="pane")

        app = _App()
        async with app.run_test(size=(120, 30)):
            await wait_until(
                lambda: (
                    len(app.query(EntryRow)) == len(vm.filtered_entries)
                    and all(row.is_mounted and row.size.width > 0 for row in app.query(EntryRow))
                ),
                what="initial pane entry rows mounted and laid out",
            )
            rows = list(app.query(EntryRow))
            assert len(rows) == 5
            before = ["-selected" in row.classes for row in rows]
            assert before == [True, False, False, False, False]

            vm.move_cursor_command.execute(1)
            await wait_until(
                lambda: (
                    ["-selected" in row.classes for row in rows]
                    == [False, True, False, False, False]
                    and "▌" not in rows[0].render_line(0).text
                    and "▌" in rows[1].render_line(0).text
                ),
                what="cursor classes and glyph moved to the second row",
            )

            after = ["-selected" in row.classes for row in rows]
            assert after == [False, True, False, False, False]
            # The painted line, not a fresh render(): the cursor bar has to
            # have been repainted on both the row it left and the row it
            # reached.
            assert "▌" not in rows[0].render_line(0).text
            assert "▌" in rows[1].render_line(0).text
    finally:
        vm.dispose()
        hub.dispose()


@pytest.mark.asyncio
async def test_marking_an_entry_flips_marked_and_repaints_the_mark_glyph() -> None:
    """Same contract as the cursor for the multi-select ``*`` glyph."""
    hub: MessageHub[Message] = MessageHub()
    dispatcher = NULL_DISPATCHER
    vm = PaneVM(provider=await _seed(), hub=hub, dispatcher=dispatcher, id_prefix="pane.test")
    vm.construct()
    await vm.setup()
    try:

        class _App(App[None]):
            def compose(self) -> ComposeResult:
                yield Pane(vm, hub=hub, id="pane")

        app = _App()
        async with app.run_test(size=(120, 30)):
            await wait_until(
                lambda: (
                    len(app.query(EntryRow)) == len(vm.filtered_entries)
                    and all(row.is_mounted and row.size.width > 0 for row in app.query(EntryRow))
                ),
                what="initial pane entry rows mounted and laid out",
            )
            rows = list(app.query(EntryRow))
            assert len(rows) == 5
            assert "-marked" not in rows[2].classes
            assert "*" not in rows[2].render_line(0).text

            vm.toggle_mark_at(2)
            await wait_until(
                lambda: "-marked" in rows[2].classes and "*" in rows[2].render_line(0).text,
                what="toggled mark painted",
            )

            assert "-marked" in rows[2].classes
            assert "*" in rows[2].render_line(0).text

            vm.toggle_mark_at(2)
            await wait_until(
                lambda: "-marked" not in rows[2].classes and "*" not in rows[2].render_line(0).text,
                what="toggled mark cleared",
            )

            assert "-marked" not in rows[2].classes
            assert "*" not in rows[2].render_line(0).text
    finally:
        vm.dispose()
        hub.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("defer_scrollbar_layout", "defer_initial_tick"),
    [(False, False), (True, False), (True, True)],
    ids=["normal", "delayed-scrollbar", "delayed-tick"],
)
async def test_cursor_move_repaints_only_the_two_affected_rows(
    monkeypatch: pytest.MonkeyPatch,
    defer_scrollbar_layout: bool,
    defer_initial_tick: bool,
) -> None:
    """One keystroke must repaint two rows, whatever the listing size.

    This is the O(1)-per-keystroke claim stated as a count rather than as a
    duration (Constraint 24 forbids wall-clock assertions). ``EntryRow.refresh``
    is the repaint, and every one of them now arrives through the row's own
    binding to ``EntryVM.on_property_changed``. The pool holds far more than
    two rows, so a full-body repaint would be unmistakable.

    The composite publishes ``is_current`` for the two affected children,
    and each ``EntryVM`` forwards that change to its bound row. The
    ``"viewmodel"`` notification updates the chrome, and
    ``Pane._apply_cursor`` handles the scrolling pinned by the test below.
    """
    hub: MessageHub[Message] = MessageHub()
    dispatcher = NULL_DISPATCHER
    vm = PaneVM(provider=await _seed_n(60), hub=hub, dispatcher=dispatcher, id_prefix="pane.test")
    vm.construct()
    await vm.setup()

    repainted: list[str] = []
    original_refresh = EntryRow.refresh

    def _counting_refresh(self: EntryRow, *args: Any, **kwargs: Any) -> Any:
        repainted.append(self.entry_vm.display_name)
        return original_refresh(self, *args, **kwargs)

    monkeypatch.setattr(EntryRow, "refresh", _counting_refresh)
    layout_released = not defer_scrollbar_layout
    layout_deferred = False
    original_layout = Screen._refresh_layout
    original_timer_update = Screen._on_timer_update
    timer_budget = 0 if defer_initial_tick else None

    def _defer_timer_update(self: Screen[Any]) -> None:
        nonlocal timer_budget
        if _pool_settled(self) and timer_budget is not None:
            if timer_budget == 0:
                return
            timer_budget -= 1
        original_timer_update(self)

    if defer_initial_tick:
        monkeypatch.setattr(Screen, "_on_timer_update", _defer_timer_update)

    def _defer_followup_layout(self: Screen[Any], *args: Any, **kwargs: Any) -> Any:
        nonlocal layout_deferred
        rows = list(self.query(EntryRow))
        if not layout_released and _pool_settled(self) and all(row.size.width > 0 for row in rows):
            # Keep the real scrollbar reflow pending across the mount-message
            # barrier, reproducing the Windows scheduling order without sleeps.
            layout_deferred = True
            return None
        return original_layout(self, *args, **kwargs)

    if defer_scrollbar_layout:
        monkeypatch.setattr(Screen, "_refresh_layout", _defer_followup_layout)
    try:
        app = _single_pane_app(vm, hub)
        async with app.run_test(size=(120, 30)) as pilot:
            await wait_until(lambda: _pool_settled(app), what="entry row pool mounted")
            # Named precondition: counting repaints across two rows is only
            # meaningful against a body far larger than two rows.
            assert len(app.query(EntryRow)) > 20
            # The initial mount paints everything; only the steady state is
            # under test, so start counting from here.
            if defer_initial_tick:
                # One tick can perform the initial layout without performing
                # its scrollbar follow-up before the pilot barrier returns.
                timer_budget = 1
            await pilot.pause()  # Drain mount refresh messages before resetting the counter.
            if defer_initial_tick:
                assert not layout_deferred
                timer_budget = None
                app.screen._update_timer.resume()
            body = app.query_one("#pane-body", VerticalScroll)
            if defer_scrollbar_layout:
                await wait_until(
                    lambda: layout_deferred,
                    what="scrollbar follow-up layout held after initial row geometry",
                )
                assert layout_deferred, "the regression must hold a real follow-up layout"
                assert any(
                    row.size.width != body.scrollable_content_region.width
                    for row in app.query(EntryRow)
                ), "the initial rows must still need the scrollbar width adjustment"
                layout_released = True
                app.screen.refresh(layout=True)
            # Mounting and laying out the body takes separate passes: adding
            # the scrollbar reduces every row's width and refreshes all rows.
            # Count cursor work only after that actual geometry is projected.
            await wait_until(
                lambda: (
                    body.show_vertical_scrollbar
                    and body.max_scroll_y > 0
                    and all(
                        row.size.width == body.scrollable_content_region.width
                        and row.virtual_size.width == body.scrollable_content_region.width
                        for row in app.query(EntryRow)
                    )
                ),
                what="all pool rows laid out at the final scrollbar-adjusted width",
            )
            repainted.clear()

            vm.move_cursor_command.execute(1)
            await wait_until(
                lambda: repainted == ["file-0000.txt", "file-0001.txt"],
                what="cursor move repainted its two rows",
            )
            # Drain queued repaint work before asserting the exact callback count.
            await pilot.pause()

            assert repainted == [
                "file-0000.txt",
                "file-0001.txt",
            ], (
                f"a cursor move must repaint exactly the row it left and the row it reached: {repainted}"
            )
    finally:
        vm.dispose()
        hub.dispose()


@pytest.mark.asyncio
async def test_cursor_move_keeps_the_cursor_row_scrolled_into_view() -> None:
    """The cursor must not walk off the bottom of a listing taller than the pane.

    Scrolling is the only thing ``Pane._apply_cursor`` still does, and it is
    the one cursor concern a row cannot serve itself: it is a property of the
    container, not of the row. The call sits behind ``suppress(Exception)``,
    so nothing else in the widget keeps the cursor row on screen. Stub
    ``_apply_cursor`` to a no-op and this test is the one that fails — every
    other pane test stays green, because the rows repaint themselves off
    their own view models.

    Sixty rows at 30 terminal lines overflows the body by roughly 2x;
    ``max_scroll_y`` is asserted as a named precondition so a future layout
    change that made the listing fit would fail loudly instead of silently
    turning this into a tautology.
    """
    hub: MessageHub[Message] = MessageHub()
    dispatcher = NULL_DISPATCHER
    vm = PaneVM(provider=await _seed_n(60), hub=hub, dispatcher=dispatcher, id_prefix="pane.test")
    vm.construct()
    await vm.setup()
    try:
        app = _single_pane_app(vm, hub)
        async with app.run_test(size=(120, 30)):
            await wait_until(
                lambda: (
                    app.query_one(Pane).query_one("#pane-body", VerticalScroll).max_scroll_y > 0
                ),
                what="initial listing overflow laid out",
            )
            body = app.query_one(Pane).query_one("#pane-body", VerticalScroll)
            assert body.max_scroll_y > 0, (
                "the listing must overflow the body for this to mean anything"
            )
            assert body.scroll_offset.y == 0

            last = len(vm.filtered_entries) - 1
            vm.move_cursor_to(last)
            await wait_until(
                lambda: body.scroll_offset.y > 0,
                what="pane scrolled to the last cursor row",
            )

            assert body.scroll_offset.y > 0, (
                "the cursor row scrolled off the bottom and the body never followed it"
            )

            vm.move_cursor_to(0)
            await wait_until(
                lambda: body.scroll_offset.y == 0,
                what="pane scrolled back to first row",
            )

            assert body.scroll_offset.y == 0, (
                "returning to the first row must scroll back to the top"
            )
    finally:
        vm.dispose()
        hub.dispose()


@pytest.mark.asyncio
async def test_cursor_fallback_mark_repaints_the_row_during_a_transfer() -> None:
    """A copy/delete with nothing marked must still show its target.

    ``app.py``'s ``_run_copy``/``_run_delete`` flash the cursor row as marked
    for the duration of the transfer, so the user can see which row the
    operation is acting on. It goes through ``PaneVM.set_marked_entries``
    rather than through the entries themselves because the owning view model
    is what republishes the footer summary's marked count; the row itself
    repaints off its own ``EntryVM`` binding. This is the end-to-end proof
    that the binding survives the whole chain, worker included. Asserted on
    ``render_line`` (the painted strip) as well as the class, because the
    ``*`` glyph comes from ``render()``.
    """
    hub: MessageHub[Message] = MessageHub()
    dispatcher = NULL_DISPATCHER
    vm = PaneVM(provider=await _seed(), hub=hub, dispatcher=dispatcher, id_prefix="pane.test")
    vm.construct()
    await vm.setup()
    try:
        app = _single_pane_app(vm, hub)
        async with app.run_test(size=(120, 30)):
            await wait_until(
                lambda: (
                    len(app.query(EntryRow)) == len(vm.filtered_entries)
                    and all(row.is_mounted and row.size.width > 0 for row in app.query(EntryRow))
                ),
                what="initial pane entry rows mounted and laid out",
            )
            rows = list(app.query(EntryRow))
            assert len(rows) == 5
            target = vm.filtered_entries[1]
            assert rows[1].entry_vm is target
            assert "-marked" not in rows[1].classes

            # Exactly what the worker does on the cursor-fallback path.
            vm.set_marked_entries([target], marked=True)
            await wait_until(
                lambda: "-marked" in rows[1].classes and "*" in rows[1].render_line(0).text,
                what="transfer fallback mark painted",
            )

            assert "-marked" in rows[1].classes
            assert "*" in rows[1].render_line(0).text

            vm.set_marked_entries([target], marked=False)
            await wait_until(
                lambda: "-marked" not in rows[1].classes and "*" not in rows[1].render_line(0).text,
                what="transfer fallback mark cleared",
            )

            assert "-marked" not in rows[1].classes
            assert "*" not in rows[1].render_line(0).text
    finally:
        vm.dispose()
        hub.dispose()


@pytest.mark.asyncio
async def test_rerendering_the_body_keeps_the_row_list_mirroring_the_dom() -> None:
    """``Pane._rows`` must mirror the mounted rows after EVERY render.

    ``_apply_cursor`` and ``_reflow_columns`` both index ``self._rows``
    instead of querying the DOM, so that list *is* the pane's handle on its
    own body (a view-only targeting aid — it holds no view-model state). Every other test in this module renders the body
    once, at mount; this one navigates into a directory and back out, so
    ``_render_body`` runs three times over three different listings.

    A ``_rows`` that accumulated across renders instead of being reset would
    leave the pane indexing unmounted, disposed widgets — the cursor bar
    would stop tracking the cursor and ``scroll_to_widget`` would target a
    removed widget, silently, behind ``_apply_cursor``'s bare ``except``.
    Verified discriminating: making ``_render_body`` append to ``self._rows``
    rather than replace it fails the identity assertion below.
    """
    hub: MessageHub[Message] = MessageHub()
    dispatcher = NULL_DISPATCHER
    vm = PaneVM(provider=await _seed(), hub=hub, dispatcher=dispatcher, id_prefix="pane.test")
    vm.construct()
    await vm.setup()
    try:
        app = _single_pane_app(vm, hub)
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            await pilot.pause()
            pane = app.query_one(Pane)
            assert pane._rows == list(app.query(EntryRow))

            data_index = next(
                index
                for index, entry in enumerate(vm.filtered_entries)
                if entry.entry.name == "data"
            )
            # Into the (empty) subdirectory: one ".." row, so the body
            # shrinks — an accumulating _rows keeps the five root rows.
            await vm.activate(data_index)
            await wait_until(
                lambda: (
                    [row.entry_vm.name for row in pane._rows] == [".."]
                    and pane._rows == list(app.query(EntryRow))
                ),
                what="subdirectory rows replaced the root listing",
            )

            assert [row.entry_vm.name for row in pane._rows] == [".."]
            assert pane._rows == list(app.query(EntryRow))
            assert len(app.query(EntryRow)) == len(vm.filtered_entries)

            # Back out through "..": the body grows again.
            await vm.activate(0)
            await wait_until(
                lambda: (
                    len(app.query(EntryRow)) == 5
                    and pane._rows == list(app.query(EntryRow))
                    and all(row.is_mounted for row in pane._rows)
                ),
                what="root listing rows remounted after parent navigation",
            )

            rows = list(app.query(EntryRow))
            assert len(rows) == len(vm.filtered_entries) == 5
            assert pane._rows == rows
            assert all(row.is_mounted for row in pane._rows)

            # And the cursor still addresses the rows that are actually
            # mounted after the re-render.
            vm.move_cursor_to(2)
            await wait_until(
                lambda: (
                    ["-selected" in row.classes for row in rows]
                    == [False, False, True, False, False]
                    and "▌" in rows[2].render_line(0).text
                ),
                what="rerendered listing painted the selected row",
            )
            assert [("-selected" in row.classes) for row in rows] == [
                False,
                False,
                True,
                False,
                False,
            ]
            assert "▌" in rows[2].render_line(0).text
    finally:
        vm.dispose()
        hub.dispose()


class _CountingPane(Pane):
    """Pane that records every real body rebuild and the notifies behind them.

    A counter wrapped around the real methods, not a mock: the body still
    renders, so the assertions after the count can read the actual DOM.
    """

    def __init__(
        self,
        vm: PaneVM,
        *,
        hub: MessageHub[Message],
        id: str | None = None,
        classes: str | None = None,
    ) -> None:
        super().__init__(vm, hub=hub, id=id, classes=classes)
        # One (state name, row count) tuple per completed _render_body.
        self.render_log: list[tuple[str, int]] = []
        self.body_notifies: int = 0

    def _on_vm_property_changed(self, property_name: str) -> None:
        if property_name in _BODY_REFRESH_PROPS:
            self.body_notifies += 1
        super()._on_vm_property_changed(property_name)

    def _render_body(self) -> None:
        self.render_log.append((self._vm.state.name, len(self._vm.filtered_entries)))
        super()._render_body()


@pytest.mark.asyncio
async def test_one_navigation_renders_the_listing_exactly_once() -> None:
    """One ``navigate_to`` must rebuild the listing ONCE, not once per notify.

    ``navigate_to`` publishes four properties that are all in
    ``_BODY_REFRESH_PROPS``: ``path``, then ``state`` -> LOADING, then
    ``entries`` from ``_replace_entries``, then ``state`` -> IDLE. Each one
    used to schedule its own ``_refresh_all``, so a single keypress tore the
    body down and remounted every row FOUR times.

    The ``_body_refresh_pending`` latch coalesces each back-to-back run of
    notifies into one render. Two runs survive here, and the split is not an
    accident: ``PaneVM._reload`` awaits ``provider.list`` between them, which
    yields to the event loop and lets the first scheduled callback paint the
    LOADING placeholder. That placeholder is deliberate — it is what stops a
    slow listing from looking like a hang — so the honest claim this test
    pins is that the *listing itself* is rendered exactly once, and that no
    render ever observes a stale intermediate IDLE state.

    Measured on this fixture: 4 renders before the latch, 2 after.
    """
    hub: MessageHub[Message] = MessageHub()
    dispatcher = NULL_DISPATCHER
    fs = await _seed()
    # Populate the subdirectory so the post-navigation listing is
    # distinguishable from both the root listing and an empty one.
    await fs.write_stream(PathRef(("data", "one.txt")), _astream(b"1"))
    await fs.write_stream(PathRef(("data", "two.txt")), _astream(b"2"))
    vm = PaneVM(provider=fs, hub=hub, dispatcher=dispatcher, id_prefix="pane.test")
    vm.construct()
    await vm.setup()
    try:

        class _App(App[None]):
            def compose(self) -> ComposeResult:
                yield _CountingPane(vm, hub=hub, id="pane")

        app = _App()
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            await pilot.pause()
            pane = app.query_one(_CountingPane)
            # Named precondition: the mount render happened, and it is
            # excluded from the measurement below.
            assert pane.render_log
            assert len(app.query(EntryRow)) == 5
            pane.render_log.clear()
            pane.body_notifies = 0

            await vm.navigate_to(PathRef(("data",)))
            await wait_until(
                lambda: (
                    bool(pane.render_log)
                    and pane.render_log[-1] == ("IDLE", 3)
                    and len(app.query(EntryRow)) == 3
                    and not pane._body_refresh_pending
                ),
                what="navigation rendered the final subdirectory listing",
            )
            # Drain queued repaint work before asserting the exact callback count.
            await pilot.pause()

            assert pane.body_notifies == 4, (
                f"expected path / state(LOADING) / entries / state(IDLE); got {pane.body_notifies}"
            )
            # Exactly one placeholder paint, then exactly one listing paint.
            # Without the latch this list is four entries long, each state
            # rendered twice.
            assert [state for state, _ in pane.render_log] == ["LOADING", "IDLE"]
            assert pane.render_log[-1] == ("IDLE", 3)

            # The surviving render observed the final state, not an
            # intermediate one, and the DOM agrees with the VM.
            assert [row.entry_vm.name for row in pane._rows] == ["..", "one.txt", "two.txt"]
            assert pane._rows == list(app.query(EntryRow))
            assert len(app.query(EntryRow)) == len(vm.filtered_entries)
            # The latch is released, so the next navigation is not swallowed.
            assert pane._body_refresh_pending is False

            pane.render_log.clear()
            await vm.navigate_to(PathRef(()))
            await wait_until(
                lambda: (
                    bool(pane.render_log)
                    and pane.render_log[-1] == ("IDLE", 5)
                    and len(app.query(EntryRow)) == 5
                    and not pane._body_refresh_pending
                ),
                what="navigation rendered the final root listing",
            )
            # Drain queued repaint work before asserting the exact callback count.
            await pilot.pause()
            assert [state for state, _ in pane.render_log] == ["LOADING", "IDLE"]
            assert len(app.query(EntryRow)) == 5
    finally:
        vm.dispose()
        hub.dispose()


@pytest.mark.asyncio
async def test_every_other_row_carries_the_zebra_class() -> None:
    """Row ``i`` carries ``-alt`` iff ``i % 2`` — and cursor state never moves it.

    The stripe is an explicit class assigned once, at mount, in
    ``_render_body``. It deliberately is NOT ``:odd``/``:even``: those
    pseudo-classes are excluded from Textual's ``RulesMap`` cache
    (``Stylesheet._EXCLUDE_PSEUDO_CLASSES_FROM_CACHE``) and each match runs
    an O(N) sibling scan, measured at 0.956 s -> 18.303 s over 3,000 rows —
    it would hand back the exact quadratic the batched mount removed.

    The second half of this test is the part that rots silently:
    ``EntryRow._apply_state_classes`` — the initial paint and every
    subsequent binding callback — owns ``-selected``, ``-marked`` and
    ``-dir``, and must never touch ``-alt``. A ``set_classes``-style rewrite
    there would strip the stripe off whichever row the cursor most recently
    visited, leaving a listing that de-stripes itself as you arrow through
    it.
    """
    hub: MessageHub[Message] = MessageHub()
    dispatcher = NULL_DISPATCHER
    vm = PaneVM(provider=await _seed(), hub=hub, dispatcher=dispatcher, id_prefix="pane.test")
    vm.construct()
    await vm.setup()
    try:
        app = _single_pane_app(vm, hub)
        async with app.run_test(size=(120, 30)):
            await wait_until(
                lambda: (
                    len(app.query(EntryRow)) == len(vm.filtered_entries)
                    and all(row.is_mounted and row.size.width > 0 for row in app.query(EntryRow))
                ),
                what="initial pane entry rows mounted and laid out",
            )
            rows = list(app.query(EntryRow))
            # Named precondition: the listing this asserts over is the real one.
            assert len(rows) == len(vm.filtered_entries) == 5

            assert [("-alt" in row.classes) for row in rows] == [
                False,
                True,
                False,
                True,
                False,
            ]

            # Walk the cursor across a striped row and back off it.
            for index in (1, 2, 3):
                vm.move_cursor_to(index)

                def cursor_selected(index: int = index) -> bool:
                    return ["-selected" in row.classes for row in rows] == [
                        position == index for position in range(5)
                    ]

                await wait_until(
                    cursor_selected,
                    what="cursor selection projected without changing zebra classes",
                )
                assert [("-alt" in row.classes) for row in rows] == [
                    False,
                    True,
                    False,
                    True,
                    False,
                ], f"cursor at {index} disturbed the zebra classes"
                assert [("-selected" in row.classes) for row in rows] == [
                    position == index for position in range(5)
                ]
    finally:
        vm.dispose()
        hub.dispose()


@pytest.mark.asyncio
async def test_cursor_bar_beats_the_stripe_on_a_striped_row() -> None:
    """A row that is both ``-alt`` and ``-selected`` renders the cursor bar.

    ``Pane .entry-row.-alt`` and ``Pane .entry-row.-selected`` score the
    identical specificity ``(0, 2, 1)``, so nothing but source order decides
    the winner, and Textual's tie-break hands it to the rule declared LAST.
    ``tests/unit/ui/test_themes.py::test_zebra_rule_precedes_the_selected_rule``
    guards that ordering as text; this guards the consequence live, through a
    real stylesheet resolution, so the two cannot drift apart if the
    tie-break rule itself ever changes upstream.

    Carbon is the default theme and the one every snapshot golden is keyed
    to; the tokens are read out of the theme rather than hard-coded so a
    palette change retunes the assertion instead of breaking it.
    """
    theme_css = ThemeStore().load_builtin("carbon")
    tokens = {
        name: value
        for name, value in re.findall(r"^\s*(\$[\w-]+):\s*(#[0-9a-fA-F]{6});", theme_css, re.M)
    }
    bg_alt = Color.parse(tokens["$bg-alt"])
    bg_sel = Color.parse(tokens["$bg-sel"])
    assert bg_alt != bg_sel

    hub: MessageHub[Message] = MessageHub()
    dispatcher = NULL_DISPATCHER
    vm = PaneVM(provider=await _seed(), hub=hub, dispatcher=dispatcher, id_prefix="pane.test")
    vm.construct()
    await vm.setup()
    try:

        class _ThemedApp(App[None]):
            CSS = theme_css

            def compose(self) -> ComposeResult:
                yield Pane(vm, hub=hub, id="pane")

        app = _ThemedApp()
        async with app.run_test(size=(120, 30)):
            await wait_until(
                lambda: (
                    len(app.query(EntryRow)) == len(vm.filtered_entries)
                    and all(row.is_mounted and row.size.width > 0 for row in app.query(EntryRow))
                ),
                what="initial pane entry rows mounted and laid out",
            )
            rows = list(app.query(EntryRow))
            assert len(rows) == 5

            # Row 1 is striped; park the cursor on row 3, the other stripe,
            # so one striped row is selected and one is not.
            vm.move_cursor_to(3)
            await wait_until(
                lambda: "-selected" in rows[3].classes and rows[3].styles.background == bg_sel,
                what="striped cursor row received selected background",
            )
            assert "-alt" in rows[1].classes
            assert "-selected" not in rows[1].classes
            assert "-alt" in rows[3].classes
            assert "-selected" in rows[3].classes

            # The unselected stripe actually paints — otherwise the assertion
            # below would pass just as well with no zebra rule at all.
            assert rows[1].styles.background == bg_alt
            # And the cursor row is the cursor bar, not a stripe.
            assert rows[3].styles.background == bg_sel
    finally:
        vm.dispose()
        hub.dispose()


class _BrowseOmitFS(InMemoryFS):
    """Lists like InMemoryFS and omits the given prefixes from its browse listing."""

    def __init__(self, omitted: tuple[str, ...]) -> None:
        super().__init__()
        self.omitted = omitted

    async def list_for_browse(self, path: PathRef) -> Any:
        from aws_tui.domain.filesystem import BrowseListing

        entries = await self.list(path)
        return BrowseListing(
            entries=tuple(entries),
            omitted_prefixes=self.omitted[:10],
            omitted_count=len(self.omitted),
        )


async def _mount_browse_pane(
    fs: InMemoryFS, app_holder: list[Any]
) -> tuple[PaneVM, MessageHub[Message]]:
    hub: MessageHub[Message] = MessageHub()
    vm = PaneVM(provider=fs, hub=hub, dispatcher=NULL_DISPATCHER, id_prefix="pane.notice")
    vm.construct()
    await vm.setup()

    class _App(App[None]):
        def compose(self) -> ComposeResult:
            yield Pane(vm, hub=hub, id="pane")

    app_holder.append(_App())
    return vm, hub


async def test_pane_listing_notice_is_first_and_rows_keep_their_zebra_stripe() -> None:
    fs = _BrowseOmitFS(("/",))
    await fs.mkdir(PathRef(("alpha",)))
    await fs.mkdir(PathRef(("beta",)))
    holder: list[Any] = []
    vm, _hub = await _mount_browse_pane(fs, holder)
    app = holder[0]
    try:
        async with app.run_test(size=(120, 30)):
            await wait_until(lambda: len(app.query(EntryRow)) == 2, what="rows mounted")
            body = app.query_one("#pane-body", VerticalScroll)
            first = body.children[0]
            assert "pane-placeholder" in first.classes
            assert "Hidden: 1 prefix" in str(first.render())
            rows = list(app.query(EntryRow))
            assert [("-alt" in row.classes) for row in rows] == [False, True]
    finally:
        vm.dispose()


async def test_pane_listing_notice_with_placeholder_shows_both() -> None:
    fs = _BrowseOmitFS(("/",))
    holder: list[Any] = []
    vm, _hub = await _mount_browse_pane(fs, holder)
    app = holder[0]
    try:
        async with app.run_test(size=(120, 30)):
            await wait_until(
                lambda: vm.viewmodel.placeholder_text is not None,
                what="empty placeholder shown",
            )
            body = app.query_one("#pane-body", VerticalScroll)
            # The pane body repaints from the view model in a later refresh.
            await wait_until(
                lambda: (
                    any("Hidden: 1 prefix" in str(child.render()) for child in body.children)
                    and any("pane-placeholder" in child.classes for child in body.children)
                ),
                what="pane body shows the listing notice and the placeholder",
            )
    finally:
        vm.dispose()


async def test_pane_listing_notice_shows_brackets_and_escapes_control_characters() -> None:
    fs = _BrowseOmitFS(("[b]x//", "tab\there//"))
    await fs.mkdir(PathRef(("alpha",)))
    holder: list[Any] = []
    vm, _hub = await _mount_browse_pane(fs, holder)
    app = holder[0]
    try:
        async with app.run_test(size=(120, 30)):
            await wait_until(lambda: len(app.query(EntryRow)) == 1, what="rows mounted")
            body = app.query_one("#pane-body", VerticalScroll)
            text = str(body.children[0].render())
            assert "'[b]x//'" in text
            assert "tab\\x09here//" in text
            assert "\t" not in text
    finally:
        vm.dispose()


# ── Layout without a Resize event (the #812 trap) ──────────────────────────


@pytest.fixture
def no_resize_reaches_the_pane(monkeypatch: pytest.MonkeyPatch) -> None:
    """Drop every Resize event posted to a Pane.

    Textual sends Resize only to widgets that a layout pass finds new or resized.
    When its layout map was rebuilt between a widget's mount (or new size) and the
    next pass, the widget gets its size but no Resize at all. That left the EMR
    runs list in its wide layout under load (#812).
    """
    from textual import events

    original = Pane.post_message

    def post_message(self: Pane, message: Any) -> bool:
        if isinstance(message, events.Resize):
            return False
        return original(self, message)

    monkeypatch.setattr(Pane, "post_message", post_message)


@pytest.mark.asyncio
async def test_name_column_fits_the_pane_width_without_a_resize_event(
    no_resize_reaches_the_pane: None,
) -> None:
    from aws_tui.ui.widgets.pane import _DEFAULT_NAME_WIDTH, _name_width_for

    hub: MessageHub[Message] = MessageHub()
    vm = PaneVM(provider=await _seed_n(5), hub=hub, dispatcher=NULL_DISPATCHER, id_prefix="p")
    vm.construct()
    await vm.setup()
    try:
        app = _single_pane_app(vm, hub)
        async with app.run_test(size=(120, 30)) as pilot:
            pane = app.query_one(Pane)
            header = pane.query_one(".column-header", Static)

            def fits() -> bool:
                width = pane.outer_size.width
                expected = _name_width_for(width)
                return (
                    width > 0
                    and pane.name_column_width == expected
                    and f"NAME{' ' * (expected - 4)} " in str(header.render())
                )

            await wait_until(lambda: pane.outer_size.width == 120, what="pane laid out")
            assert _name_width_for(120) != _DEFAULT_NAME_WIDTH, "precondition: width matters"
            await wait_until(fits, what="NAME column for the mounted width")

            await pilot.resize_terminal(60, 30)
            await wait_until(lambda: pane.outer_size.width == 60, what="pane resized")
            await wait_until(fits, what="NAME column for the new width")
    finally:
        vm.dispose()
        hub.dispose()


@pytest.mark.asyncio
async def test_a_scrolling_listing_keeps_the_time_in_the_modified_column() -> None:
    """A listing taller than the pane cut the HH:MM off every row.

    The column budget leaves one cell beside the theme's border for the
    vertical scrollbar, which was two cells wide, so each row wrapped before
    the time. A pane 60 cells wide is half of a 120-column terminal, where the
    NAME column is not capped.
    """
    from aws_tui.ui.widgets.pane import _MAX_NAME_WIDTH, _name_width_for

    hub: MessageHub[Message] = MessageHub()
    vm = PaneVM(provider=await _seed_n(60), hub=hub, dispatcher=NULL_DISPATCHER, id_prefix="p")
    vm.construct()
    await vm.setup()
    try:

        class _ThemedApp(App[None]):
            CSS = ThemeStore().load_builtin("carbon")

            def compose(self) -> ComposeResult:
                yield Pane(vm, hub=hub, id="pane")

        app = _ThemedApp()
        async with app.run_test(size=(60, 30)):
            pane = app.query_one(Pane)
            body = pane.query_one("#pane-body", VerticalScroll)

            def visible() -> list[EntryRow]:
                return [row for row in pane.query(EntryRow) if row.region.height]

            def shown_rows() -> list[str]:
                return [
                    "".join(segment.text for segment in row.render_line(0)).rstrip()
                    for row in visible()
                ]

            await wait_until(
                lambda: (
                    body.show_vertical_scrollbar
                    and pane.outer_size.width == 60
                    and pane.name_column_width == _name_width_for(60)
                    and len(visible()) > 2
                    and all(
                        row.size.width == body.scrollable_content_region.width for row in visible()
                    )
                ),
                what="scrolling listing laid out beside its scrollbar",
            )
            assert pane.name_column_width < _MAX_NAME_WIDTH, "precondition: NAME is not capped"
            rows = shown_rows()
            assert all(re.search(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}$", row) for row in rows), rows
    finally:
        vm.dispose()
        hub.dispose()


async def test_a_lost_body_refresh_is_queued_again_after_a_screen_change() -> None:
    """Textual drops a refresh queued on a dialog's screen when the dialog closes first.

    The pending flag then blocked every later refresh, so the pane stopped repainting.
    """
    from textual.screen import ModalScreen

    fs = _BrowseOmitFS(("/",))
    await fs.mkdir(PathRef(("alpha",)))
    holder: list[Any] = []
    await _mount_browse_pane(fs, holder)
    app = holder[0]
    async with app.run_test(size=(120, 30)):
        pane = app.query_one(Pane)
        await wait_until(lambda: len(app.query(EntryRow)) == 1, what="rows mounted")
        await wait_until(lambda: not pane._body_refresh_pending, what="first body refresh")
        pane._body_refresh_pending = True  # its queued callback was lost

        app.push_screen(ModalScreen[None]())
        app.pop_screen()

        await wait_until(lambda: not pane._body_refresh_pending, what="body refresh queued again")


@pytest.mark.asyncio
async def test_find_results_show_control_sequences_in_names_as_escapes() -> None:
    """The Find dialog listed each matching name as written.

    ESC and 8-bit CSI reached the terminal, and a line feed split one result over
    two lines. A search lists the matches again, and they stay escaped.
    """
    from textual.widgets import Input, OptionList

    from aws_tui.ui.widgets.pane_listing_controls import FindPaneModal

    name = f"{DATA_CONTROL_SEQUENCES}\nforged.txt"
    fs = InMemoryFS()
    await fs.write_stream(PathRef((name,)), _astream(b"x"))
    await fs.write_stream(PathRef(("other.txt",)), _astream(b"x"))
    hub: MessageHub[Message] = MessageHub()
    vm = PaneVM(provider=fs, hub=hub, dispatcher=NULL_DISPATCHER, id_prefix="p")
    vm.construct()
    await vm.setup()
    try:
        app = _single_pane_app(vm, hub)
        async with app.run_test(size=(100, 30)):
            modal = FindPaneModal(vm)
            app.push_screen(modal)
            await wait_until(lambda: modal.is_mounted, what="find dialog mounted")
            choices = modal.query_one(OptionList)
            await wait_until(lambda: choices.option_count == 2, what="find results listed")
            shown = f"{DATA_CONTROL_SEQUENCES_SHOWN}\\nforged.txt"

            assert_no_data_control_sequences(terminal_frame(app))
            prompts = [str(choices.get_option_at_index(i).prompt) for i in range(2)]
            assert shown in prompts

            modal.query_one(Input).value = "forged"
            await wait_until(lambda: choices.option_count == 1, what="search listed again")
            assert_no_data_control_sequences(terminal_frame(app))
            assert str(choices.get_option_at_index(0).prompt) == shown
            assert modal.results[0].name == name
    finally:
        vm.dispose()
        hub.dispose()
