"""Connection-specific policy controls; persistence runs away from the UI loop."""

import asyncio

from reactivex.abc import DisposableBase
from textual.app import ComposeResult
from textual.containers import Vertical
from textual.css.query import NoMatches
from textual.widget import MountError, Widget
from textual.widgets import Button, Static

from aws_tui.ui.widgets._worker import DeferredWorkerMixin
from aws_tui.vm.settings.connection_protection_vm import (
    ConnectionProtectionRow,
    ConnectionProtectionVM,
)


class ConnectionProtectionPanel(DeferredWorkerMixin, Widget):
    DEFAULT_CSS = """
    ConnectionProtectionPanel { height: auto; }
    ConnectionProtectionPanel Vertical { height: auto; }
    ConnectionProtectionPanel Static { height: auto; }
    ConnectionProtectionPanel Button { width: auto; margin: 0 0 1 0; }
    """

    def __init__(self, *, vm: ConnectionProtectionVM) -> None:
        super().__init__()
        self._vm = vm
        self._rows: tuple[ConnectionProtectionRow, ...] = ()
        self._pending = False
        self._sub: DisposableBase | None = None
        # A list change can reload while a save reloads; one read-and-show at a time.
        self._load_lock = asyncio.Lock()

    def compose(self) -> ComposeResult:
        yield Static(
            "Protection blocks new remote writes and executions. Reads and cancellation remain available.",
            markup=False,
        )
        yield Static("", id="connection-protection-status", markup=False)
        yield Vertical(id="connection-protection-rows")

    def on_mount(self) -> None:
        self._sub = self._vm.on_property_changed.subscribe(on_next=self._on_vm_property_changed)
        self._run_lifecycle_worker(self._load, group="connection-protection-load")

    def on_unmount(self) -> None:
        if self._sub is not None:
            self._sub.dispose()
            self._sub = None

    def _on_vm_property_changed(self, prop: str) -> None:
        # A connection added, edited or removed elsewhere on the page changes the rows.
        if prop == "rows" and self._is_live():
            self._run_lifecycle_worker(self._load, group="connection-protection-load")

    async def _load(self) -> None:
        async with self._load_lock:
            try:
                rows = await self._vm.rows()
            except Exception:
                self._set_status("Cannot read connection policies. Reopen Settings to retry.")
                return
            if not self._is_live():
                return
            try:
                await self._show(rows)
            except (NoMatches, MountError):
                # Children can be removed before the parent lifecycle flags change. An
                # exception here would end the app because the user left Settings.
                return

    def _is_live(self) -> bool:
        # ``is_mounted`` alone stays true after the panel is removed.
        return self.is_mounted and self.is_attached and self.is_running

    def _set_status(self, text: str) -> None:
        if self._is_live():
            for status in self.query("#connection-protection-status").results(Static):
                status.update(text)

    async def _show(self, rows: tuple[ConnectionProtectionRow, ...]) -> None:
        same_rows = bool(rows) and tuple(row.name for row in rows) == tuple(
            row.name for row in self._rows
        )
        container = self.query_one("#connection-protection-rows", Vertical)
        self._rows = rows
        if not same_rows:
            await container.remove_children()
        children: list[Widget] = []
        for index, row in enumerate(rows):
            label = f"{row.name} · {row.kind} · {row.region} · {'Protected' if row.protected else 'Unprotected'}"
            button_label = "Disable protection" if row.protected else "Enable protection"
            if same_rows:
                container.query_one(f"#connection-protection-label-{index}", Static).update(label)
                container.query_one(f"#connection-protection-{index}", Button).label = button_label
            else:
                children += [
                    Static(label, id=f"connection-protection-label-{index}", markup=False),
                    Button(
                        button_label,
                        id=f"connection-protection-{index}",
                        disabled=self._vm.read_only,
                    ),
                ]
        if not rows:
            children.append(Static("No connections are available.", markup=False))
        if children:
            await container.mount(*children)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id is None or not event.button.id.startswith("connection-protection-"):
            return
        event.stop()
        if (
            self._pending
            or not event.button.is_attached
            or not event.button.is_mounted
            or self.query_one(f"#{event.button.id}", Button) is not event.button
        ):
            return
        index = int(event.button.id.removeprefix("connection-protection-"))
        if index >= len(self._rows):
            return
        self._pending = True
        # Disabling the panel during the save drops the focus from the button.
        # Remember it, so the keyboard user can press Enter again afterwards.
        refocus = event.button.id if event.button.has_focus else None
        self.disabled = True
        self._run_lifecycle_worker(
            lambda: self._save(index, refocus=refocus), group="connection-protection-save"
        )

    async def _save(self, index: int, *, refocus: str | None = None) -> None:
        row = self._rows[index]
        try:
            await self._vm.set_protected(row, not row.protected)
            self._set_status("Policy saved. Blocked operations are not replayed.")
            await self._load()
        except Exception:
            self._set_status(
                "Could not save protection. Reopen Settings to refresh the connection."
            )
        finally:
            self._pending = False
            self.disabled = False
            self._restore_focus(refocus)

    def _restore_focus(self, button_id: str | None) -> None:
        # Only when the save dropped the focus: a user who moved it elsewhere
        # keeps it there.
        if button_id is None or not self._is_live() or self.app.focused is not None:
            return
        for button in self.query(f"#{button_id}").results(Button):
            button.focus()
