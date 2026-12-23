"""Modal-snapshot harness apps.

Each app composes one overlay (CommandPalette, ConfirmModal, QuickLook,
or CrashModal) on top of a near-empty base so
the snapshot focuses on the overlay's rendering.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from textual.app import App, ComposeResult
from textual.widgets import Static
from vmx import NULL_DISPATCHER, MessageHub

from aws_tui.domain.preview import (
    PreviewCell,
    PreviewCellKind,
    PreviewColumn,
    PreviewFormat,
    PreviewResult,
)
from aws_tui.infra.theme_store import ThemeStore
from aws_tui.ui.widgets.command_palette import CommandPalette
from aws_tui.ui.widgets.confirm_modal import ConfirmModal
from aws_tui.ui.widgets.crash_modal import CrashModal
from aws_tui.ui.widgets.quick_look import QuickLook
from aws_tui.vm.chrome.command_palette_vm import CommandPaletteVM, PaletteEntry
from aws_tui.vm.chrome.confirm_vm import ConfirmationVM, ConfirmPath, ConfirmRequest
from aws_tui.vm.chrome.crash_vm import CrashReport, CrashVM
from aws_tui.vm.chrome.quick_look_vm import QuickLookContent, QuickLookVM


def _load_css(theme: str) -> str:
    return ThemeStore().load(theme)


# ── Command palette ─────────────────────────────────────────────────────────


class _VmAndHubTeardown:
    """Dispose the app's view model, then its hub, when the app exits."""

    _vm: Any
    _hub: MessageHub

    async def on_unmount(self) -> None:
        self._vm.dispose()
        self._hub.dispose()


class CommandPaletteApp(App[None]):
    """The palette over a placeholder view.

    ``with_entries=False`` and ``open_palette=False`` exist only so a test can
    prove that the snapshot's content guard fails on an empty or missing palette.
    """

    def __init__(
        self, *, theme: str = "carbon", with_entries: bool = True, open_palette: bool = True
    ) -> None:
        super().__init__()
        self.CSS = _load_css(theme)
        self._hub: MessageHub = MessageHub()
        self._dispatcher = NULL_DISPATCHER
        self._vm = CommandPaletteVM(hub=self._hub, dispatcher=self._dispatcher)
        self._with_entries = with_entries
        self._open_palette = open_palette

    def compose(self) -> ComposeResult:
        yield Static("aws-tui main view (behind palette)", id="placeholder")

    async def on_mount(self) -> None:
        self._vm.construct()
        specs = [
            ("conn.aws-dev", "connection switch: kaveh-dev", "connection"),
            ("conn.aws-prod", "connection switch: kaveh-prod", "connection"),
            ("conn.minio", "connection switch: minio-local", "connection"),
            ("theme.carbon", "theme switch: carbon", "theme"),
            ("theme.voidline", "theme switch: voidline", "theme"),
            ("log.show", "log show", "logs"),
        ]
        for spec in specs if self._with_entries else []:
            eid, label, category = spec
            self._vm.register_entry(
                PaletteEntry(id=eid, label=label, category=category),
                lambda _eid=eid: None,
            )
        if not self._open_palette:
            return
        self._vm.open_command.execute()
        await self.push_screen(CommandPalette(self._vm, hub=self._hub))

    async def on_unmount(self) -> None:
        await self._vm.shutdown()
        self._vm.dispose()
        self._hub.dispose()


# ── Confirm modal ──────────────────────────────────────────────────────────


class ConfirmModalApp(_VmAndHubTeardown, App[None]):
    def __init__(self, *, theme: str = "carbon") -> None:
        super().__init__()
        self.CSS = _load_css(theme)
        self._hub: MessageHub = MessageHub()
        self._dispatcher = NULL_DISPATCHER
        self._vm = ConfirmationVM(hub=self._hub, dispatcher=self._dispatcher)

    def compose(self) -> ComposeResult:
        yield Static("aws-tui main view (behind modal)", id="placeholder")

    async def on_mount(self) -> None:
        self._vm.construct()
        request = ConfirmRequest(
            title="Delete 1 item?",
            paths=(ConfirmPath(label="Target", path="s3://kaveh-dev/data/alpha.txt"),),
            body_lines=("This cannot be undone.",),
            confirm_label="Delete",
            cancel_label="Cancel",
            danger=True,
        )
        await self.push_screen(ConfirmModal(self._vm, request, hub=self._hub))


class CopyConfirmModalApp(_VmAndHubTeardown, App[None]):
    """Confirm modal exercising the From/To path block layout."""

    def __init__(self, *, theme: str = "carbon") -> None:
        super().__init__()
        self.CSS = _load_css(theme)
        self._hub: MessageHub = MessageHub()
        self._dispatcher = NULL_DISPATCHER
        self._vm = ConfirmationVM(hub=self._hub, dispatcher=self._dispatcher)

    def compose(self) -> ComposeResult:
        yield Static("aws-tui main view (behind modal)", id="placeholder")

    async def on_mount(self) -> None:
        self._vm.construct()
        request = ConfirmRequest(
            title="Copy 1 item?",
            paths=(
                ConfirmPath(label="From", path="s3://kaveh-dev/data/alpha.txt"),
                ConfirmPath(label="To", path="local:///Users/kaveh/inbox/alpha.txt"),
            ),
            confirm_label="Copy",
            cancel_label="Cancel",
        )
        await self.push_screen(ConfirmModal(self._vm, request, hub=self._hub))


# ── Quick Look ─────────────────────────────────────────────────────────────


async def _bytes_iter(data: bytes) -> AsyncIterator[bytes]:
    yield data


class QuickLookApp(_VmAndHubTeardown, App[None]):
    def __init__(self, *, theme: str = "carbon", structured: bool = False) -> None:
        super().__init__()
        self._structured = structured
        self.CSS = _load_css(theme)
        self._hub: MessageHub = MessageHub()
        self._dispatcher = NULL_DISPATCHER
        self._vm = QuickLookVM(hub=self._hub, dispatcher=self._dispatcher)

    def compose(self) -> ComposeResult:
        yield Static("aws-tui main view (behind quick look)", id="placeholder")

    async def on_mount(self) -> None:
        self._vm.construct()
        content = QuickLookContent(
            title="config.json (4.2 KB)",
            mime="application/json",
            chunks=_bytes_iter(
                b'{\n  "name": "aws-tui",\n  "version": "0.6.0",\n  "themes": [\n'
                b'    "carbon",\n    "voidline",\n    "lattice",\n    "amber"\n  ]\n}\n'
            ),
            line_count_estimate=9,
        )
        if self._structured:

            async def load_fixture() -> PreviewResult:
                return PreviewResult(
                    PreviewFormat.JSON,
                    b'[{"sample_id":"structured-preview-row","null":null,"empty":"","nested":{"x":1}}]',
                    tuple(
                        PreviewColumn(name)
                        for name in ("sample_id", "null", "empty", "nested", "shortened")
                    ),
                    (
                        (
                            PreviewCell("structured-preview-row", PreviewCellKind.SCALAR),
                            PreviewCell("null", PreviewCellKind.NULL),
                            PreviewCell('""', PreviewCellKind.EMPTY),
                            PreviewCell('{"x":1}', PreviewCellKind.NESTED),
                            PreviewCell("… [truncated]", PreviewCellKind.SCALAR, truncated=True),
                        ),
                    ),
                )

            content = QuickLookContent(
                "sample.json", "application/json", _bytes_iter(b"unused"), 1, load_fixture
            )
        self._vm.open_command.execute(content)
        await self.push_screen(QuickLook(self._vm, hub=self._hub))


# ── Crash modal ────────────────────────────────────────────────────────────


class CrashModalApp(_VmAndHubTeardown, App[None]):
    def __init__(self, *, theme: str = "carbon") -> None:
        super().__init__()
        self.CSS = _load_css(theme)
        self._hub: MessageHub = MessageHub()
        self._dispatcher = NULL_DISPATCHER
        report = CrashReport(
            timestamp=datetime(2026, 6, 14, 12, 0, 0, tzinfo=UTC),
            exception_type="TypeError",
            exception_message="unsupported operand type(s) for +: 'int' and 'str'",
            traceback_short=(
                "Traceback (most recent call last):\n"
                '  File "/aws-tui/vm/pane.py", line 142, in _on_navigate\n'
                "    cursor = current + label\n"
                "TypeError: unsupported operand type(s) for +: 'int' and 'str'"
            ),
            dump_path=Path("/Users/kaveh/.cache/aws-tui/crash/2026-06-14T12-00-00.txt"),
            can_continue=False,
            last_action_id="pane.delete_marked",
        )
        self._vm = CrashVM(report, hub=self._hub, dispatcher=self._dispatcher)

    def compose(self) -> ComposeResult:
        yield Static("aws-tui main view (behind crash modal)", id="placeholder")

    async def on_mount(self) -> None:
        self._vm.construct()
        await self.push_screen(CrashModal(self._vm))


__all__ = [
    "CommandPaletteApp",
    "ConfirmModalApp",
    "CopyConfirmModalApp",
    "CrashModalApp",
    "QuickLookApp",
]
