"""EntryVM — single file/directory entry facade in a file-manager pane.

An entry wraps a :class:`aws_tui.domain.filesystem.FileEntry` (immutable
domain DTO). Its cursor state follows the VMx child's ``is_current``.
The ``is_marked`` flag tracks membership in the pane's multi-select set.

The facade follows the M3 pattern: a VMx ``ComponentVMOf[EntryState]`` is
held as ``self._inner``; the facade exposes typed properties and
``RelayCommand`` instances; ``construct/destruct/dispose`` forward to the
inner VM.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime

import reactivex as rx
from reactivex.abc import DisposableBase
from vmx import (
    ComponentVMOf,
    ConstructionStatus,
    Dispatcher,
    Message,
    MessageHub,
    PropertyChangedMessage,
    RelayCommand,
)

from aws_tui.domain.filesystem import EntryKind, FileEntry
from aws_tui.vm._observable import ObserverSafeSubject, send_value_free


def format_byte_count(size: int) -> str:
    """Compact binary size with one decimal, shared by rows and the summary line.

    A value that rounds to the next unit rolls over, so 1023.96 K prints as "1.0 M". The last unit
    is E, so no size in a 64-bit count runs past the label.
    """
    if size < 1024:
        return f"{size} B"
    value = float(size)
    for unit in ("K", "M", "G", "T", "P", "E"):
        value /= 1024.0
        # Compare the displayed value: 1023.96 would print as "1024.0 K" otherwise.
        if round(value, 1) < 1024.0:
            return f"{value:.1f} {unit}"
    return f"{value:.1f} E"


def _format_size(size: int | None, kind: EntryKind) -> str:
    """Human-readable size string. ``<DIR>`` for directories; ``?`` for unknown."""
    if kind is EntryKind.DIRECTORY:
        return "<DIR>"
    if size is None:
        return "?"
    return format_byte_count(size)


def _format_modified(when: datetime | None) -> str:
    if when is None:
        return "-"
    return when.strftime("%Y-%m-%d %H:%M")


@dataclass(frozen=True, slots=True)
class EntryState:
    """Immutable model surfaced by ``EntryVM``.

    Parameters
    ----------
    entry:
        The underlying domain :class:`FileEntry`.
    is_marked:
        True when the entry is part of the multi-select bag — independent of
        cursor position. Used by batch operations (copy/move/delete).
    """

    entry: FileEntry
    is_marked: bool = False


class EntryVM:
    """Facade for one file/directory entry in a pane."""

    def __init__(
        self,
        *,
        entry: FileEntry,
        hub: MessageHub[Message],
        dispatcher: Dispatcher,
        id_prefix: str = "entry",
    ) -> None:
        self._hub: MessageHub[Message] = hub
        self._disposed: bool = False
        # Running copies, moves and deletes that act on this entry.
        self._operations: int = 0

        initial_state = EntryState(entry=entry)
        # Name is unique-enough within a pane (entries within a directory
        # have distinct names). Pane-level uniqueness is the caller's job.
        self._inner: ComponentVMOf[EntryState] = (
            ComponentVMOf[EntryState]
            .builder()
            .name(f"{id_prefix}.{entry.name or '_root'}")
            .model(initial_state)
            .services(hub, dispatcher)
            .build()
        )

        self._toggle_mark_command: RelayCommand = (
            RelayCommand.builder().task(self.toggle_mark).build()
        )

        # Per-VM Observable (round-3 §9.bis.11 / PR #103 retirement path):
        # fires the name of the property that just changed, scoped to THIS
        # entry. :class:`aws_tui.ui.widgets.pane.EntryRow` binds here instead
        # of filtering the shared ``MessageHub`` by ``sender_object`` -- with
        # one widget per entry that filter puts an observer per row on a
        # stream carrying every message in the app, which is what made a
        # large listing quadratic.
        self._on_property_changed: ObserverSafeSubject[str] = ObserverSafeSubject[str]()
        self._inner_property_sub: DisposableBase = self._inner.property_changed.subscribe(
            on_next=self._forward_inner_change
        )

    # ── Properties ──────────────────────────────────────────────────────────

    @property
    def state(self) -> EntryState:
        return self._inner.model

    @property
    def entry(self) -> FileEntry:
        return self._inner.model.entry

    @property
    def name(self) -> str:
        return self._inner.model.entry.name

    @property
    def kind(self) -> EntryKind:
        return self._inner.model.entry.kind

    @property
    def is_current(self) -> bool:
        return self._inner.is_current

    @property
    def is_marked(self) -> bool:
        """True when the user selected this entry."""
        return self._inner.model.is_marked

    @property
    def shows_mark(self) -> bool:
        """True when the row shows the mark: selected, or in use by a running operation."""
        return self._inner.model.is_marked or self._operations > 0

    @property
    def on_property_changed(self) -> rx.Observable[str]:
        """Per-VM-instance Observable scoped to THIS entry.

        The binding surface for one row view. Round-3 / PR #103 retirement
        path: a subscriber here hears only this entry's own changes, so it
        pays nothing for the other N-1 rows in the listing.
        """
        return self._on_property_changed

    # ── Display projections (VM owns formatting — view just renders) ──────

    @property
    def display_name(self) -> str:
        """Filename suffixed with ``/`` on directories so the view doesn't
        branch on :class:`EntryKind`."""
        entry = self._inner.model.entry
        if entry.kind is EntryKind.DIRECTORY and entry.name != "..":
            return f"{entry.name}/"
        return entry.name

    @property
    def size_display(self) -> str:
        entry = self._inner.model.entry
        return _format_size(entry.size, entry.kind)

    @property
    def modified_display(self) -> str:
        return _format_modified(self._inner.model.entry.modified)

    @property
    def mark_glyph(self) -> str:
        """``*`` when the row shows the mark, space otherwise."""
        return "*" if self.shows_mark else " "

    @property
    def cursor_glyph(self) -> str:
        """Heavy left bar on the current row; blank otherwise."""
        return "▌" if self.is_current else " "

    @property
    def is_parent_link(self) -> bool:
        """``True`` for the synthetic ``..`` parent-link row."""
        return self._inner.model.entry.name == ".."

    @property
    def is_directory(self) -> bool:
        return self._inner.model.entry.kind is EntryKind.DIRECTORY

    @property
    def toggle_mark_command(self) -> RelayCommand:
        return self._toggle_mark_command

    @property
    def inner(self) -> ComponentVMOf[EntryState]:
        """Underlying VMx VM — used by the parent ``CompositeVM`` only."""
        return self._inner

    @property
    def status(self) -> ConstructionStatus:
        return self._inner.status

    @property
    def is_constructed(self) -> bool:
        return self._inner.is_constructed

    # ── Lifecycle ───────────────────────────────────────────────────────────

    def construct(self) -> None:
        self._inner.construct()

    def destruct(self) -> None:
        self._inner.destruct()

    def dispose(self) -> None:
        if self._disposed:
            return
        self._disposed = True
        self._inner_property_sub.dispose()
        self._toggle_mark_command.dispose()
        # Complete and tear the subject down BEFORE the inner VM: a bound row
        # that is still mounted (Textual removes children asynchronously) must
        # be told the stream ended rather than left holding a live observer on
        # a disposed view model.
        self._on_property_changed.on_completed()
        self._on_property_changed.dispose()
        self._inner.dispose()

    # ── State mutators ─────────────────────────────────────────────────────

    def set_marked(self, value: bool) -> None:
        """Imperative setter used by ``PaneVM`` for select-all / clear-marks."""
        if self._inner.model.is_marked == value:
            return
        self._inner.model = replace(self._inner.model, is_marked=value)
        self._notify("is_marked")

    def set_in_operation(self, value: bool) -> None:
        """Count one more, or one fewer, running operation that acts on this entry."""
        shown = self.shows_mark
        self._operations = max(0, self._operations + (1 if value else -1))
        if self.shows_mark != shown:
            self._notify("is_marked")

    def toggle_mark(self) -> None:
        self.set_marked(not self._inner.model.is_marked)

    # ── Internal ────────────────────────────────────────────────────────────

    def _forward_inner_change(self, prop: str) -> None:
        if prop == "is_current" and not self._disposed:
            # VMx has already published this change on the hub.
            self._on_property_changed.on_next(prop)

    def _notify(self, prop: str) -> None:
        """Emit on BOTH the shared hub and this entry's own Observable.

        Never either/or: the hub send is the published contract other
        subscribers may still rely on, and the subject is what the bound row
        listens to. The guard stops a late caller from publishing a property
        change for a disposed view model, matching ``JobRunDetailVM._notify``.
        """
        if self._disposed:
            return
        send_value_free(self._hub, PropertyChangedMessage.create(self, self._inner.name, prop))
        self._on_property_changed.on_next(prop)


__all__ = ["EntryState", "EntryVM"]
