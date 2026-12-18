"""PaneVM — single Norton-Commander pane facade.

Owns a :class:`FileSystemProvider` and a current :class:`PathRef`. Renders
an observable collection of :class:`EntryVM` children with filter,
multi-select, and reactive :class:`PaneViewModel` projection.

Async-aware operations:

- ``setup()`` populates the initial listing once after construct.
- ``navigate_to(path)`` re-runs the listing under a new path.
- ``refresh()`` re-runs under the current path.

State transitions (LOADING → IDLE / error) happen synchronously around
the async ``provider.list()`` call. Every change is published twice: on
this VM's own ``on_property_changed`` Observable, which is what the pane
view binds to, and as a ``PropertyChangedMessage`` on the shared hub,
which is what the app-level cross-pane subscribers still read.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from vmx import (
    NULL_MESSAGE_HUB,
    AsyncResourceError,
    AsyncResourceReady,
    AsyncResourceStatus,
    AsyncResourceVM,
    ComponentVMOf,
    CompositeVM,
    ConstructionStatus,
    Dispatcher,
    FilteredCompositeVM,
    FilteredCursorPolicy,
    Message,
    MessageHub,
    RelayCommand,
    RelayCommandOf,
)

from aws_tui.domain.filesystem import (
    AuthRequiredError,
    BrowseListing,
    BrowseListingProvider,
    ConflictError,
    DirectoryNavigationVerifier,
    EntryKind,
    FileEntry,
    FileSystemProvider,
    NotFoundError,
    PathRef,
    PermissionDeniedError,
    ProviderError,
    ProviderUnreachableError,
)
from aws_tui.domain.transfer_history import TransferConnectionIdentity
from aws_tui.infra.redaction import redact_text
from aws_tui.vm._component import IsolatedComponentVM
from aws_tui.vm.file_manager.entry_vm import EntryState, EntryVM, format_byte_count
from aws_tui.vm.file_manager.file_names import require_entry_name
from aws_tui.vm.service_diagnostics import report_unexpected_service_error

#: Module-level singleton for the default initial path (root).
_ROOT_PATH: PathRef = PathRef(())

_VIEWMODEL_INPUTS: frozenset[str] = frozenset(
    {
        "entries",
        "state",
        "path",
        "filter_text",
        "filtered_entries",
        "cursor_index",
        "is_multiselect_mode",
    }
)


_NOTICE_PREFIX_CHARS: int = 40
_NOTICE_PREFIXES_SHOWN: int = 3


def _escaped_prefix(prefix: str) -> str:
    """Cut one omitted prefix for display, then escape anything that is not printable."""
    cut = prefix[:_NOTICE_PREFIX_CHARS] + ("…" if len(prefix) > _NOTICE_PREFIX_CHARS else "")
    return "".join(
        char
        if char.isprintable()
        else (f"\\x{ord(char):02x}" if ord(char) < 256 else f"\\u{ord(char):04x}")
        for char in cut
    )


def _listing_notice(listing: BrowseListing) -> str | None:
    """Name what a folder listing omitted, or return ``None`` when it omitted nothing."""
    if listing.omitted_count == 0:
        return None
    shown = listing.omitted_prefixes[:_NOTICE_PREFIXES_SHOWN]
    names = ", ".join(f"'{_escaped_prefix(prefix)}'" for prefix in shown)
    more = listing.omitted_count - len(shown)
    noun = "prefix" if listing.omitted_count == 1 else "prefixes"
    tail = f" and {more} more" if more > 0 else ""
    return (
        f"Hidden: {listing.omitted_count} {noun} with an empty path component: {names}{tail}. "
        "Inspect it with the AWS CLI."
    )


async def _list_for_display(
    provider: FileSystemProvider, path: PathRef
) -> tuple[list[FileEntry], str | None]:
    """List a folder for the pane. A provider with the browse capability may omit entries."""
    if isinstance(provider, BrowseListingProvider):
        listing = await provider.list_for_browse(path)
        return list(listing.entries), _listing_notice(listing)
    return await provider.list(path), None


def _visible_error_text(exc: BaseException) -> str | None:
    text = str(exc)
    return redact_text(text) if text else None


class PaneSortField(StrEnum):
    """Primary ordering for the loaded visible listing."""

    NAME = "name"
    SIZE = "size"
    MODIFIED = "modified"


class PaneState(StrEnum):
    """Render state surfaced by ``PaneViewModel`` per spec §7.7.

    State entry conditions (single source of truth for the state
    machine — keep in sync with :meth:`PaneVM._reload`):

    - ``IDLE`` — Entries available (success path with non-empty listing,
      or initial construction before the first reload).
    - ``LOADING`` — Listing in progress; entered at the start of every
      ``_reload`` cycle.
    - ``EMPTY`` — Success with zero entries, OR ``NotFoundError`` at the
      root path (treated as an empty bucket / mount point). No
      ``_error_text`` is set on the EMPTY-via-NotFoundError path because
      the user-facing copy is just "empty", not an error.
    - ``AUTH_REQUIRED`` — ``AuthRequiredError`` during ``list()``.
    - ``FORBIDDEN`` — ``PermissionDeniedError`` during ``list()``.
    - ``UNREACHABLE`` — ``ProviderUnreachableError`` during ``list()``.
    - ``ERROR`` — Generic ``ProviderError``, OR ``NotFoundError`` on a
      non-root path (a missing prefix is a real failure, not "empty").
    """

    IDLE = "idle"
    LOADING = "loading"
    EMPTY = "empty"
    AUTH_REQUIRED = "auth_required"
    FORBIDDEN = "forbidden"
    UNREACHABLE = "unreachable"
    ERROR = "error"


@dataclass(frozen=True, slots=True)
class PaneViewModel:
    """Immutable projection consumed by the view layer.

    Derived from the underlying entries + cursor + filter + provider state.

    All user-visible strings (``breadcrumb_text``, ``column_header_text``,
    ``placeholder_text``, ``summary``) live here so the view layer owns
    *zero* copy. ``placeholder_severity`` lets the view pick a CSS class
    without branching on :class:`PaneState`.
    """

    breadcrumb: tuple[str, ...]
    state: PaneState
    cursor_index: int
    selection_count: int
    filter_text: str
    filter_status_text: str
    sort_status_text: str
    error_text: str | None
    listing_notice: str | None
    summary: str
    breadcrumb_text: str
    column_header_text: str
    placeholder_text: str | None
    placeholder_severity: str  # "", "warning", "error"
    border_title: str  # live path, rendered subtly in the pane's top border
    border_subtitle: str | None  # connection identity, in the bottom border
    # Clipboard payloads. The border label is decorated for display and the
    # border truncates it when the pane is narrow, so the value to copy is
    # carried separately rather than scraped back out of the chrome.
    copy_path: str  # the pane's current location, verbatim
    copy_selected_path: str | None  # cursor entry's full location, or None


@dataclass(frozen=True, slots=True)
class _ProviderRecoveryStage:
    """An inert provider listing captured against one live pane revision."""

    original_provider: FileSystemProvider
    original_path: PathRef
    original_generation: int
    provider: FileSystemProvider
    path: PathRef
    entries: tuple[FileEntry, ...]
    identity_label: str | None
    path_protocol: str
    connection_key: tuple[str, str] | None
    transfer_connection: TransferConnectionIdentity | None
    used_root_fallback: bool
    connection_region: str | None = None
    listing_notice: str | None = None


# State → (user-facing text, severity) — VM-owned per MVVM. Severity maps
# to a CSS class suffix the view appends.
_PLACEHOLDER_FOR_STATE: dict[PaneState, tuple[str, str]] = {
    PaneState.LOADING: ("loading...", ""),
    PaneState.EMPTY: ("empty", ""),
    PaneState.AUTH_REQUIRED: (
        "auth needed - repair credentials externally, then press a to retry",
        "warning",
    ),
    PaneState.FORBIDDEN: (
        "access denied\n\n"
        "Possible causes:\n"
        "  - No AWS credentials configured.\n"
        "    Repair credentials externally, then press a to retry.\n"
        "  - Credentials are valid but the IAM principal lacks\n"
        "    `s3:ListAllMyBuckets` (root listing) or `s3:ListBucket`\n"
        "    (object listing). Check IAM policy on the profile.\n"
        "  - Expired SSO token. Run `aws sso login --profile <name>`.\n\n"
        "Press r to retry. Press ? for the full keymap.",
        "error",
    ),
    PaneState.UNREACHABLE: (
        "endpoint unreachable - press r to retry; check network / VPN / endpoint URL",
        "warning",
    ),
    PaneState.ERROR: ("error", "error"),
}


_COLUMN_HEADER_TEXT: str = f"   {'NAME':<40} {'SIZE':>12}  {'MODIFIED':<18}"

# Tooltip advice. Both sentences name a keystroke, which makes them the same
# kind of string as the AUTH_REQUIRED / UNREACHABLE placeholders above
# ("press a to retry", "press r to retry") -- decided here rather than in
# the widget that draws them. ``vm/chrome/hint_legend_vm._tooltip_for`` is
# the wider precedent: keybinding advice is composed VM-side and the view
# binds to it.
#
# The entry hint names the CURSOR entry, not the hovered row: ``p``
# (``pane.copy_entry_path``) copies whatever the cursor is on, and the
# pointer can rest on a row the cursor has not reached. It offers no click,
# because clicking a row moves the cursor instead of copying.
_ENTRY_TOOLTIP_HINT: str = "press p to copy the cursor entry's path"
# The border hint leads with the key -- ``P`` works with no pointer and is
# what the footer, the help overlay and the command palette all name -- and
# still mentions the click, because the border carries no glyph any more and
# nothing else advertises that it is a target at all.
_PATH_TOOLTIP_HINT: str = "press P to copy, or click here"


def _require_single_segment(name: str) -> None:
    """Reject a name that would silently become a path.

    ``PathRef.join`` splits on ``/`` by design, so a rename to
    ``other/moved.txt`` relocates the entry into another directory and the pane
    reloads showing it as vanished — a move the user never asked for. ``..`` is
    already refused deeper down by the providers, but rejecting it here gives a
    clear message instead of a provider error.
    """
    require_entry_name(name)


def _summary_text(
    *, count: int, marked: int, total_bytes: int, marked_bytes: int, multiselect: bool = False
) -> str:
    """Build the canonical summary line.

    When the user has marked entries the size label shows the SUM OF
    THE MARKED ENTRIES (so the user can see how big the upcoming copy
    is). Multi-select mode always names the marked count and bytes, including
    zero. In normal mode with no marks, show the total directory size."""
    if multiselect:
        return f"multi: {marked} marked · {format_byte_count(marked_bytes)}"
    if count == 0:
        return "empty"
    if marked > 0:
        return f"{count} obj · {marked} marked · {format_byte_count(marked_bytes)} selected"
    return f"{count} obj · {format_byte_count(total_bytes)}"


def _filter_matches(name: str, query: str) -> bool:
    if not query:
        return True
    return query.casefold() in name.casefold()


@dataclass(slots=True)
class _ListingRequest:
    generation: int
    provider: FileSystemProvider
    path: PathRef
    strict_missing: bool
    task: asyncio.Task[Any] | None = None


@dataclass(frozen=True, slots=True)
class _ListingOutcome:
    """One listing call's result. A failure is a value, so the resource never
    reports an older call's error as the current result."""

    generation: int
    entries: tuple[FileEntry, ...] = ()
    notice: str | None = None
    error: Exception | None = None


class PaneVM(IsolatedComponentVM):
    """Component for one file-manager pane."""

    def __init__(
        self,
        *,
        provider: FileSystemProvider,
        initial_path: PathRef = _ROOT_PATH,
        hub: MessageHub[Message],
        dispatcher: Dispatcher,
        id_prefix: str = "pane",
        identity_label: str | None = None,
        path_protocol: str = "",
        connection_key: tuple[str, str] | None = None,
        transfer_connection: TransferConnectionIdentity | None = None,
        connection_region: str | None = None,
    ) -> None:
        super().__init__(name=id_prefix, hub=hub, dispatcher=dispatcher)
        self._hub: MessageHub[Message] = hub
        self._dispatcher: Dispatcher = dispatcher
        self._provider: FileSystemProvider = provider
        self._path: PathRef = initial_path
        # The path the current rows were listed for, so a cancelled listing for another path
        # can drop them instead of showing them under the new path.
        self._entries_path: PathRef | None = None
        self._id_prefix: str = id_prefix
        # Connection identity rendered in the bottom border subtitle
        # (e.g. ``aws · sso-dev · us-east-1`` for the left pane). Stable
        # across the session.
        self._identity_label: str | None = identity_label
        # Scheme prefix prepended to the path label (e.g. ``s3:``). The
        # rendered title becomes ``s3://bucket/folder`` for S3 and just
        # ``/Users/kaveh/...`` for local.
        self._path_protocol: str = path_protocol
        # (kind, name) key identifying the remote connection backing this
        # pane. None for local panes. Updated atomically inside
        # swap_provider BEFORE _reload() runs so hub subscribers always
        # see the correct key when a state change fires.
        self._connection_key: tuple[str, str] | None = connection_key
        self._connection_region = connection_region if connection_key is not None else None
        self._transfer_connection = transfer_connection

        self._entries: list[EntryVM] = []
        self._filtered: tuple[int, ...] = ()  # indices into self._entries
        # Round-3 directive §9.bis.11: the cursor index is NO LONGER
        # a stored field. It's a property that resolves to the
        # ``_inner`` composite's ``current`` slot — the VM-owned
        # canonical cursor. Reads derive the position of the current
        # entry in ``_filtered``; writes set the composite's current
        # to ``_entries[_filtered[N]].inner``. See ``_cursor_index``
        # property below.
        self._sort_field: PaneSortField | None = None
        self._sort_descending: bool = False
        self._filter_text: str = ""
        self._state: PaneState = PaneState.IDLE
        self._error_text: str | None = None
        self._listing_notice: str | None = None
        self._reload_generation: int = 0
        self._listing_request: _ListingRequest | None = None
        # A newer load or reload cancels the older listing call. The resource
        # sends nothing to the shared hub.
        self._listing: AsyncResourceVM[_ListingOutcome] = AsyncResourceVM(
            name=f"{id_prefix}.listing",
            loader=self._load_listing,
            hub=NULL_MESSAGE_HUB,
            dispatcher=dispatcher,
        )
        self._own(self._listing)
        self._is_multiselect_mode: bool = False
        # One item for each entry of each running operation, with the listing it was shown in.
        # A refresh replaces the rows, so a row cannot hold this itself.
        self._in_use: list[tuple[EntryVM, FileSystemProvider, PathRef | None]] = []

        self._inner: CompositeVM[ComponentVMOf[EntryState]] = (
            CompositeVM[ComponentVMOf[EntryState]]
            .builder()
            .name(id_prefix)
            .services(hub, dispatcher)
            .children(self._initial_children)
            .auto_construct_on_add(True)
            .build()
        )
        self._own(self._inner)
        self._own(self._dispose_entries)
        # Round-3 composition (spec §9.bis.11 / §9.bis.3): the
        # FilteredCompositeVM IS the source of truth for "which
        # entries are visible". Its ``visible`` projection drives
        # ``_filtered`` re-derivation through the ``on_changed``
        # subscription wired below; we don't index it manually
        # except inside that subscription. The composite is NOT
        # exposed in the public surface.
        self._filtered_composite: FilteredCompositeVM[ComponentVMOf[EntryState]] = (
            FilteredCompositeVM(
                self._inner,
                predicate=self._filter_predicate,
                cursor_policy=FilteredCursorPolicy.SNAP_TO_FIRST,
            )
        )
        self._own(self._filtered_composite)
        # Single source of truth: subscription re-derives ``_filtered``
        # whenever the composite's visible set changes (predicate or
        # source mutation). Pre-computed once below so the field is
        # populated before any read.
        self._filter_sub = self._filtered_composite.on_changed.subscribe(
            on_next=lambda _: self._sync_filtered_from_composite()
        )
        self._own(self._filter_sub)

        # ── Commands ────────────────────────────────────────────────────────
        self._move_cursor_command: RelayCommandOf[int] = (
            RelayCommandOf[int]
            .builder()
            .predicate(lambda _delta: len(self._filtered) > 0)
            .task(self._move_cursor)
            .build()
        )
        self._own(self._move_cursor_command)
        self._toggle_select_command: RelayCommand = (
            RelayCommand.builder()
            .predicate(lambda: self._cursor_target() is not None)
            .task(self._toggle_select_cursor)
            .build()
        )
        self._own(self._toggle_select_command)
        self._enter_multiselect_command: RelayCommand = (
            RelayCommand.builder()
            .predicate(lambda: not self._is_multiselect_mode)
            .task(lambda: self._set_multiselect(True))
            .build()
        )
        self._own(self._enter_multiselect_command)
        self._exit_multiselect_command: RelayCommand = (
            RelayCommand.builder()
            .predicate(lambda: self._is_multiselect_mode)
            .task(lambda: self._set_multiselect(False))
            .build()
        )
        self._own(self._exit_multiselect_command)
        self._select_all_command: RelayCommand = (
            RelayCommand.builder()
            .predicate(lambda: len(self._filtered) > 0)
            .task(self._select_all)
            .build()
        )
        self._own(self._select_all_command)
        self._clear_selection_command: RelayCommand = (
            RelayCommand.builder()
            .predicate(lambda: any(e.is_marked for e in self._entries))
            .task(self._clear_marks)
            .build()
        )
        self._own(self._clear_selection_command)
        self._set_filter_command: RelayCommandOf[str] = (
            RelayCommandOf[str].builder().task(self._set_filter_text).build()
        )
        self._own(self._set_filter_command)

    # ── Properties ──────────────────────────────────────────────────────────

    @property
    def provider(self) -> FileSystemProvider:
        return self._provider

    @property
    def path(self) -> PathRef:
        return self._path

    @property
    def path_protocol(self) -> str:
        """Scheme prefix this pane stamps on its path label (e.g. ``"s3:"``
        for S3 panes, ``""`` for local). Used by transfer-progress
        emitters to disambiguate upload vs download vs s3-copy vs
        local-copy without re-parsing the underlying provider type.
        """
        return self._path_protocol

    @property
    def state(self) -> PaneState:
        return self._state

    @property
    def is_multiselect_mode(self) -> bool:
        return self._is_multiselect_mode

    @property
    def cursor_index(self) -> int:
        return self._cursor_index

    @property
    def _cursor_index(self) -> int:
        """Derived cursor position over ``_inner.current``.

        Round-3 directive §9.bis.11 (commit follow-up): the cursor's
        canonical source of truth is the inner composite's
        ``current`` slot. The position returned here is the index
        of that current entry within ``_filtered`` (the visible
        subset). When nothing is selected — or when the current
        item is filtered out — returns 0 (the leading row, matching
        the prior field's default after a reset).
        """
        current = self._inner.current
        if current is None:
            return 0
        # Locate the EntryVM whose inner IS the composite's current,
        # then map its entry index to its filtered position.
        for entry_idx, entry in enumerate(self._entries):
            if entry.inner is current:
                try:
                    return self._filtered.index(entry_idx)
                except ValueError:
                    return 0
        return 0

    @_cursor_index.setter
    def _cursor_index(self, value: int) -> None:
        """Set the composite's ``current`` slot from a filtered-
        position write.

        Round-3 bridge: the legacy field-assignment idiom
        (``self._cursor_index = N``) routes here. Empty filter
        means there's no row to point at — clears ``current``.
        Otherwise clamps ``value`` to ``[0, len(_filtered) - 1]``
        and promotes the corresponding entry to ``current``.

        Idempotent: a no-op when the resolved target equals the
        existing ``current``. This preserves the "skip notify when
        cursor didn't move" semantic the prior field-based code
        relied on at line ``_move_cursor``.
        """
        if not self._filtered:
            if self._inner.current is not None:
                self._inner.current = None
            return
        clamped = max(0, min(value, len(self._filtered) - 1))
        entry_idx = self._filtered[clamped]
        target_inner = self._entries[entry_idx].inner
        if self._inner.current is not target_inner:
            self._inner.current = target_inner

    @property
    def filter_text(self) -> str:
        return self._filter_text

    @property
    def identity_label(self) -> str | None:
        """Connection identity string rendered in the pane's bottom
        border subtitle (``aws s3 · default · us-east-1``,
        ``s3-compatible · minio-local · localhost:64093``, ``local``).
        Exposed so the cycle-source action can find the current pane's
        position among the available sources without parsing the
        subtitle out of the viewmodel."""
        return self._identity_label

    @property
    def current_connection_key(self) -> tuple[str, str] | None:
        """``(kind, name)`` identifying the remote connection backing this
        pane, or ``None`` for local panes.

        Updated atomically inside :meth:`swap_provider` (before
        ``_reload`` runs) so hub subscribers observing a
        ``PropertyChangedMessage`` for ``"state"`` always read the key
        that corresponds to the *new* provider — eliminating the
        attribution race that existed when the App tracked keys
        separately in ``_left_pane_conn_key`` / ``_right_pane_conn_key``."""
        return self._connection_key

    @property
    def current_connection_region(self) -> str | None:
        """Region of this pane's bound provider, independently of the root."""
        return self._connection_region

    @property
    def entries(self) -> tuple[EntryVM, ...]:
        return tuple(self._entries)

    @property
    def filtered_entries(self) -> tuple[EntryVM, ...]:
        return tuple(self._entries[i] for i in self._filtered)

    @property
    def selected_entry(self) -> EntryVM | None:
        return self._cursor_target()

    @property
    def marked_entries(self) -> tuple[EntryVM, ...]:
        """The user's selection: what copy, move and delete act on."""
        return tuple(entry for entry in self._actionable_entries() if entry.is_marked)

    def _actionable_entries(self) -> tuple[EntryVM, ...]:
        # Snapshot first — _entries is the same list ``_reload`` rewrites
        # under ``_replace_entries``. ``filtered_entries`` already takes
        # this precaution; apply it here for parity. Belt-and-braces
        # filter on ``is_parent_link`` — ``mark_at`` refuses to mark
        # ".." today, but a future input adapter could regress that
        # invariant; an unfiltered ".." would translate into a
        # meaningless copy/move/delete target downstream.
        # Derive from the FILTERED set, not every loaded entry. A mark on a row
        # the active filter hides still lives in ``_entries``, so copy/move/
        # delete acted on entries the pane was not displaying: filter to one
        # name, press delete, and rows you cannot see are destroyed. The footer
        # count comes from here too, so it now matches what is on screen.
        # Marks on hidden rows are retained in state and become active again
        # when the filter is cleared.
        if self._state is PaneState.LOADING:
            # `_reload` enters LOADING WITHOUT clearing `_entries` (every error
            # branch does clear), and the view renders only the placeholder — no
            # rows at all. The stale marks therefore drove copy/move/delete and
            # the footer count over a listing the user could not see. Nothing is
            # actionable mid-reload, so report nothing.
            return ()
        return tuple(e for e in self.filtered_entries if not e.is_parent_link)

    @property
    def entry_tooltip_hint(self) -> str:
        """Advice appended to a truncated entry name's tooltip.

        A plain property rather than a :class:`PaneViewModel` field because
        ``EntryRow.render`` is the only reader and it runs per row per
        frame: building a ``PaneViewModel`` there would re-derive the whole
        listing's marked set and byte totals to read one constant string.
        The view still owns *whether* a tooltip appears -- that depends on
        whether the NAME column actually cut the name off, which only the
        rendered surface knows -- but not what it says.
        """
        return _ENTRY_TOOLTIP_HINT

    @property
    def path_tooltip_hint(self) -> str:
        """Advice appended to the pane path's border tooltip.

        Same split as :attr:`entry_tooltip_hint`: the view decides that the
        pointer is on the border row, the view model decides the sentence.
        """
        return _PATH_TOOLTIP_HINT

    @property
    def viewmodel(self) -> PaneViewModel:
        # The footer counts the rows that show a mark, so it agrees with the list.
        marked_entries = tuple(entry for entry in self._actionable_entries() if entry.shows_mark)
        marked = len(marked_entries)
        total_bytes = sum((e.entry.size or 0) for e in self._entries)
        marked_bytes = sum((e.entry.size or 0) for e in marked_entries)
        placeholder, severity = self._placeholder_for_current_state()
        return PaneViewModel(
            breadcrumb=self._path.segments,
            state=self._state,
            cursor_index=self._cursor_index,
            selection_count=marked,
            filter_text=self._filter_text,
            filter_status_text=self._filter_status_text(),
            sort_status_text=(
                f"Sort: {self._sort_field.value} "
                f"{'descending' if self._sort_descending else 'ascending'}"
                if self._sort_field is not None
                else ""
            ),
            error_text=self._error_text,
            listing_notice=self._listing_notice,
            summary=_summary_text(
                # Exclude the synthetic ``..`` row: it is navigation chrome,
                # not an object in the listing. ``marked`` already excludes it
                # (``_actionable_entries`` filters ``is_parent_link``), so counting
                # it here made the two halves of the same line disagree -- three
                # files rendered "4 obj", and an empty subdirectory rendered
                # "1 obj · 0 B" instead of "empty".
                count=sum(1 for entry in self._entries if not entry.is_parent_link),
                marked=marked,
                total_bytes=total_bytes,
                marked_bytes=marked_bytes,
                multiselect=self._is_multiselect_mode,
            ),
            breadcrumb_text="/" if self._path.is_root else "/" + "/".join(self._path.segments),
            column_header_text=_COLUMN_HEADER_TEXT,
            placeholder_text=placeholder,
            placeholder_severity=severity,
            border_title=self._format_border_title(),
            border_subtitle=self._identity_label,
            copy_path=self._format_border_title(),
            copy_selected_path=self._format_selected_path(),
        )

    def _filter_status_text(self) -> str:
        if not self._filter_text:
            return ""
        total = sum(not entry.is_parent_link for entry in self._entries)
        count = sum(not entry.is_parent_link for entry in self.filtered_entries)
        status = f"Filter: {self._filter_text} · {count} / {total} matches"
        return f"{status} · No matches" if count == 0 else status

    @property
    def listing_revision(self) -> int:
        """Revision invalidating results when a listing is replaced or disposed."""
        return self._reload_generation

    def set_sort(self, field: PaneSortField, *, descending: bool = False) -> None:
        self._sort_field = field
        self._sort_descending = descending
        self._sync_filtered_from_composite()
        self._notify("filtered_entries")

    def find_entries(self, query: str) -> tuple[EntryVM, ...]:
        """Rank loaded real rows without visiting the provider."""
        if self._disposed or self._state not in {PaneState.IDLE, PaneState.EMPTY}:
            return ()
        folded = query.casefold()
        ranked: list[tuple[int, str, str, EntryVM]] = []
        for entry in self._entries:
            if entry.is_parent_link:
                continue
            name = entry.name.casefold()
            if name.startswith(folded):
                rank = 0
            elif folded in name:
                rank = 1
            else:
                characters = iter(name)
                if not all(
                    any(candidate == character for candidate in characters) for character in folded
                ):
                    continue
                rank = 2
            ranked.append((rank, name, entry.name, entry))
        ranked.sort(key=lambda match: match[:3])
        return tuple(match[3] for match in ranked)

    def select_found_entry(self, entry: EntryVM, *, revision: int) -> bool:
        """Select a live result; hidden results first restore the loaded listing."""
        if (
            self._disposed
            or self._state not in {PaneState.IDLE, PaneState.EMPTY}
            or revision != self.listing_revision
            or entry.is_parent_link
            or not any(candidate is entry for candidate in self._entries)
        ):
            return False
        if not any(candidate is entry for candidate in self.filtered_entries):
            self._set_filter_text("")
        index = next(i for i, candidate in enumerate(self.filtered_entries) if candidate is entry)
        self.move_cursor_to(index)
        return True

    def _format_selected_path(self) -> str | None:
        """Full location of the cursor entry, for the clipboard.

        Returns ``None`` when there is nothing to copy: an empty listing, or a
        cursor resting on the ``..`` parent link, which is a navigation
        affordance rather than a file the user could mean.
        """
        entries = self.filtered_entries
        if not entries:
            return None
        index = min(max(self._cursor_index, 0), len(entries) - 1)
        entry = entries[index]
        if entry.name == "..":
            return None
        base = self._format_border_title()
        return f"{base}{entry.name}" if base.endswith("/") else f"{base}/{entry.name}"

    def _format_border_title(self) -> str:
        """Render the path label that lives in the pane's top border.

        Format:

        - With protocol ``s3:``: ``s3://`` (root), ``s3://bucket/folder``.
        - Without protocol: ``/`` (root), ``/Users/kaveh/repos``.
        """
        base = "/" + "/".join(self._path.segments) if not self._path.is_root else "/"
        if self._path_protocol:
            return f"{self._path_protocol}/{base}" if base != "/" else f"{self._path_protocol}//"
        return base

    def _placeholder_for_current_state(self) -> tuple[str | None, str]:
        if self._state == PaneState.IDLE:
            return None, ""
        text, severity = _PLACEHOLDER_FOR_STATE.get(self._state, ("error", "error"))
        if self._error_text:
            text = f"{text}: {self._error_text}"
        return text, severity

    # ── Commands ────────────────────────────────────────────────────────────

    @property
    def move_cursor_command(self) -> RelayCommandOf[int]:
        return self._move_cursor_command

    @property
    def toggle_select_command(self) -> RelayCommand:
        return self._toggle_select_command

    @property
    def enter_multiselect_command(self) -> RelayCommand:
        return self._enter_multiselect_command

    @property
    def exit_multiselect_command(self) -> RelayCommand:
        return self._exit_multiselect_command

    @property
    def select_all_command(self) -> RelayCommand:
        return self._select_all_command

    @property
    def clear_selection_command(self) -> RelayCommand:
        return self._clear_selection_command

    @property
    def set_filter_command(self) -> RelayCommandOf[str]:
        return self._set_filter_command

    # ── Lifecycle ───────────────────────────────────────────────────────────

    @property
    def _disposed(self) -> bool:
        return self.status is ConstructionStatus.DISPOSED

    def _on_construct(self) -> None:
        super()._on_construct()
        self._complete_lifecycle_hook_after(
            self._transition_children((self._inner,), construct=True)
        )

    def _on_destruct(self) -> None:
        super()._on_destruct()
        self._complete_lifecycle_hook_after(
            self._transition_children((self._inner,), construct=False)
        )

    def _on_dispose(self) -> None:
        self._reload_generation += 1

    def _dispose_entries(self) -> None:
        for child in self._entries:
            child.dispose()
        self._filtered = ()
        self._entries.clear()

    # ── Async operations ────────────────────────────────────────────────────

    async def setup(self, *, strict_missing: bool = False) -> None:
        """Load the initial directory listing under the current path."""
        await self._reload(strict_missing=strict_missing)

    async def navigate_to(self, path: PathRef) -> None:
        """Replace ``path`` and re-list."""
        self._path = path
        self._cursor_index = 0
        filter_reset = bool(self._filter_text)
        self._filter_text = ""
        self._notify("path")
        await self._reload()
        if filter_reset:
            self._notify("filter_text")

    async def refresh(self) -> None:
        await self._reload()

    @contextmanager
    def navigation_loading(self) -> Iterator[None]:
        """Show an owned deferred source read without replacing newer pane state."""
        provider, path, generation = self._provider, self._path, self._reload_generation
        previous_state, previous_error = self._state, self._error_text
        self._error_text = None
        self._set_state(PaneState.LOADING)
        try:
            yield
        finally:
            if (
                self._reload_is_current(generation, provider, path)
                and self._state is PaneState.LOADING
            ):
                self._error_text = previous_error
                self._set_state(previous_state)

    @property
    def transfer_connection(self) -> TransferConnectionIdentity | None:
        return self._transfer_connection

    async def stage_provider_recovery(
        self,
        provider: FileSystemProvider,
        *,
        path: PathRef,
        identity_label: str | None,
        path_protocol: str,
        connection_key: tuple[str, str] | None,
        transfer_connection: TransferConnectionIdentity | None = None,
        connection_region: str | None = None,
        strict_missing: bool = False,
    ) -> _ProviderRecoveryStage:
        """Read a replacement provider while leaving the live pane untouched."""
        original_provider = self._provider
        original_path = self._path
        original_generation = self._reload_generation
        staged_path = path
        used_root_fallback = False
        listing_notice: str | None = None
        try:
            if strict_missing and isinstance(provider, DirectoryNavigationVerifier):
                await provider.verify_directory(staged_path)
            entries, listing_notice = await _list_for_display(provider, staged_path)
        except NotFoundError:
            if strict_missing:
                raise
            if staged_path.is_root:
                entries = []
            else:
                staged_path = _ROOT_PATH
                used_root_fallback = True
                try:
                    entries, listing_notice = await _list_for_display(provider, staged_path)
                except NotFoundError:
                    entries = []
        return _ProviderRecoveryStage(
            original_provider=original_provider,
            original_path=original_path,
            original_generation=original_generation,
            provider=provider,
            path=staged_path,
            entries=tuple(entries),
            identity_label=identity_label,
            path_protocol=path_protocol,
            connection_key=connection_key,
            used_root_fallback=used_root_fallback,
            transfer_connection=transfer_connection,
            connection_region=connection_region,
            listing_notice=listing_notice,
        )

    def can_commit_provider_recovery(self, staged: _ProviderRecoveryStage) -> bool:
        """Return whether an inert recovery stage still targets this pane."""
        return (
            not self._disposed
            and self._provider is staged.original_provider
            and self._path == staged.original_path
            and self._reload_generation == staged.original_generation
        )

    def commit_provider_recovery(self, staged: _ProviderRecoveryStage) -> None:
        """Publish a previously read provider stage without another await."""
        if not self.can_commit_provider_recovery(staged):
            raise RuntimeError("stale provider recovery stage")
        self._reload_generation += 1
        self._provider = staged.provider
        self._identity_label = staged.identity_label
        self._path_protocol = staged.path_protocol
        self._connection_key = staged.connection_key
        self._connection_region = staged.connection_region
        self._transfer_connection = staged.transfer_connection
        self._path = staged.path
        filter_reset = bool(self._filter_text)
        self._filter_text = ""
        self._is_multiselect_mode = False
        self._error_text = None
        self._listing_notice = staged.listing_notice
        materialized = self._materialize_entries(staged.entries, staged.path)
        self._replace_entries(materialized)
        self._entries_path = staged.path
        self._set_state(PaneState.IDLE if materialized else PaneState.EMPTY)
        self._notify(*(("path", "filter_text") if filter_reset else ("path",)))

    async def swap_provider(
        self,
        provider: FileSystemProvider,
        *,
        identity_label: str | None = None,
        path_protocol: str | None = None,
        connection_key: tuple[str, str] | None = None,
        transfer_connection: TransferConnectionIdentity | None = None,
        connection_region: str | None = None,
    ) -> None:
        """Replace this pane's filesystem provider at runtime.

        Used by the app-level ``swap_source`` action so the user can put
        any of the four (S3, S3) / (S3, local) / (local, S3) /
        (local, local) combinations in the dual-pane. Resets path to
        root and re-lists so the pane reflects the new provider's
        contents from the top.

        ``connection_key`` is updated BEFORE ``_reload()`` is called so
        that the ``PropertyChangedMessage("state")`` the hub fires during
        the reload carries the new key — eliminating the attribution race
        that existed when the App tracked keys in separate instance vars.
        """
        self._provider = provider
        # The rows on screen are the old provider's. A cancelled swap must not keep them.
        self._entries_path = None
        if identity_label is not None:
            self._identity_label = identity_label
        if path_protocol is not None:
            self._path_protocol = path_protocol
        # Update the key ATOMICALLY before _reload so hub subscribers
        # see the correct connection when the state-change fires.
        self._connection_key = connection_key
        self._connection_region = connection_region if connection_key is not None else None
        self._transfer_connection = transfer_connection
        self._path = _ROOT_PATH
        self._cursor_index = 0
        filter_reset = bool(self._filter_text)
        self._filter_text = ""
        self._is_multiselect_mode = False
        self._notify("path")
        await self._reload()
        if filter_reset:
            self._notify("filter_text")

    async def activate(self, target_index: int) -> None:
        """Activate the entry at ``target_index`` in :attr:`filtered_entries`.

        Encapsulates the ".." / directory / file dispatch + path arithmetic
        so the view never reaches into :class:`PathRef`. Behavior:

        - ``..`` (synthetic parent link) — ascend if not already at root.
        - Directory — navigate into ``self.path.join(name)``.
        - File — no-op.

        ``target_index`` out of range is silently ignored.
        """
        if not (0 <= target_index < len(self._filtered)):
            return
        entry_vm = self._entries[self._filtered[target_index]]
        entry = entry_vm.entry
        if entry_vm.is_parent_link:
            if not self._path.is_root:
                await self.navigate_to(self._path.parent())
            return
        if entry.kind is EntryKind.DIRECTORY:
            await self.navigate_to(self._path.join(entry.name))

    def toggle_mark_at(self, target_index: int) -> None:
        """Toggle the marked flag on the entry at ``target_index`` and
        republish the viewmodel so subscribers (pane footer) recompute
        marked counts + byte totals. Used by shift+click multi-select
        in the view layer."""
        if not (0 <= target_index < len(self._filtered)):
            return
        entry_vm = self._entries[self._filtered[target_index]]
        if entry_vm.is_parent_link:
            return
        if not self._is_multiselect_mode:
            self._set_multiselect(True)
        entry_vm.toggle_mark()
        self._notify("viewmodel")

    def mark_at(self, target_index: int, *, marked: bool = True) -> None:
        """Set the marked flag on the entry at ``target_index`` to a
        specific value (idempotent — re-marking an already-marked entry
        is a no-op). Used by shift+arrow extend-selection where toggle
        semantics produce the wrong result: walking back through an
        already-marked row would un-mark it, leaving "holes" mid-range.

        The synthetic ".." parent-link row is non-markable — silently
        skipping it here keeps ``marked_entries`` free of an entry that
        would translate to a meaningless copy/move/delete target. The
        click path (``EntryRow.on_click``) already filters it; this
        plugs the shift+arrow path, where ``_extend_selection`` walks
        the cursor without consulting the row widget.
        """
        if not (0 <= target_index < len(self._filtered)):
            return
        entry_vm = self._entries[self._filtered[target_index]]
        if entry_vm.is_parent_link:
            return
        if entry_vm.is_marked == marked:
            return
        if marked and not self._is_multiselect_mode:
            self._set_multiselect(True)
        entry_vm.set_marked(marked)
        self._notify("viewmodel")

    def set_marked_entries(self, entries: Iterable[EntryVM], *, marked: bool) -> None:
        """Set the mark flag on specific entries and republish the viewmodel.

        The ``_notify`` is what republishes the *pane-level* view model: the
        footer summary counts marked entries (``_summary_text``), and nothing
        else would recompute it. The rows themselves need no help — each one
        binds to its own ``EntryVM.on_property_changed`` — but calling
        ``entry.set_marked`` directly from outside this VM still leaves the
        footer stating the wrong count.

        Deliberately does NOT enter multi-select mode, which would rewrite the
        footer summary.
        """
        changed = False
        for entry in entries:
            if entry.is_parent_link or entry.is_marked == marked:
                continue
            entry.set_marked(marked)
            changed = True
        if changed:
            self._notify("viewmodel")

    def show_operation(self, entries: Iterable[EntryVM], *, running: bool) -> None:
        """Show which rows a running copy, move or delete acts on.

        The rows look marked but do not join :attr:`marked_entries`, so a
        second operation never takes them for the user's selection.
        """
        for entry in entries:
            if running:
                self._in_use.append((entry, self._provider, self._entries_path))
            else:
                used = next((item for item in self._in_use if item[0] is entry), None)
                if used is not None:
                    self._in_use.remove(used)
        self._show_rows_in_use(self._entries, self._entries_path)
        self._notify("viewmodel")

    def _show_rows_in_use(self, rows: list[EntryVM], path: PathRef | None) -> None:
        in_use = {
            entry.name
            for entry, provider, base in self._in_use
            if provider is self._provider and base == path
        }
        for row in rows:
            row.set_in_operation(row.name in in_use)

    def move_cursor_to(self, target_index: int) -> None:
        """Place the cursor directly at ``target_index`` (clamped). Used by
        view-side input adapters that translate a click coordinate into a
        filtered-row index without computing a delta themselves."""
        if not self._filtered:
            return
        clamped = max(0, min(target_index, len(self._filtered) - 1))
        if clamped == self._cursor_index:
            return
        self._cursor_index = clamped
        self._notify("cursor_index")

    async def delete_marked(self) -> None:
        """Delete every marked entry; reload regardless of partial failure.

        Per-entry errors are collected and re-raised as an aggregate
        once every target has been attempted. Without this, a mid-
        batch failure (transient permission blip, network glitch)
        used to silently abort the remaining entries AND skip the
        reload, leaving the pane showing all M entries as marked
        with the first ``N-1`` already gone — UI / storage drift
        with zero diagnostic. The ``finally`` reload is guaranteed
        so the user always sees the post-deletion truth.

        Cancellation is retained while the final reload is shielded
        and drained. Callers still receive ``CancelledError``, but the
        pane never remains stranded in ``LOADING``."""
        targets = [e.entry.name for e in self.marked_entries]
        if not targets:
            return
        # Bind the directory and provider ONCE. This runs in a worker while the
        # UI stays live, so reading ``self._path``/``self._provider`` per
        # iteration lets a navigation between two awaits redirect the remaining
        # deletes into whatever directory the pane moved to — destroying
        # same-named files the user never selected, with no error raised.
        provider = self._provider
        base = self._path
        failures: list[tuple[str, BaseException]] = []
        try:
            for name in targets:
                try:
                    await provider.delete(base.join(name))
                except (OSError, ProviderError) as exc:
                    failures.append((name, exc))
        finally:
            reload_task = asyncio.create_task(self._reload())
            cancellation: asyncio.CancelledError | None = None
            while not reload_task.done():
                try:
                    await asyncio.shield(reload_task)
                except asyncio.CancelledError as exc:
                    cancellation = cancellation or exc
                except BaseException:
                    break
            try:
                reload_task.result()
            except BaseException as exc:
                if cancellation is not None:
                    cancellation.add_note(
                        f"pane reload failed during cancellation: {type(exc).__name__}: {exc}"
                    )
                    raise cancellation from exc
                raise
            if cancellation is not None:
                raise cancellation
        if failures:
            first_name, first_exc = failures[0]
            if len(failures) == 1:
                raise type(first_exc)(
                    redact_text(f"failed to delete {first_name!r}: {first_exc}")
                ) from first_exc
            names = ", ".join(n for n, _ in failures)
            raise ProviderError(
                redact_text(
                    f"failed to delete {len(failures)} of {len(targets)} entries: {names}; "
                    f"first failure: {first_exc}"
                )
            ) from first_exc

    async def make_directory(self, name: str) -> None:
        if not name:
            return
        _require_single_segment(name)
        if self._disposed or self.state not in {PaneState.IDLE, PaneState.EMPTY}:
            raise ProviderError("folder location is no longer ready")
        provider, base = self._provider, self._path
        path = base.join(name)
        try:
            try:
                await provider.stat(path)
            except NotFoundError:
                pass
            else:
                raise ConflictError(f"entry already exists: {path.as_posix()}")
            await provider.mkdir(path)
        finally:
            await self.refresh_after_mutation(provider, base)

    async def rename_cursor(self, new_name: str) -> None:
        target = self._cursor_target()
        if target is None or not new_name:
            return
        await self.rename_entry(target, new_name)

    async def rename_entry(self, target: EntryVM, new_name: str) -> None:
        """Rename the captured entry, regardless of which row has the cursor."""
        _require_single_segment(new_name)
        if (
            self._disposed
            or self.state not in {PaneState.IDLE, PaneState.EMPTY}
            or target.is_parent_link
            or not any(entry is target for entry in self._entries)
        ):
            raise ProviderError("rename target is no longer in the current listing")
        provider, base = self._provider, self._path
        try:
            await provider.rename(base.join(target.entry.name), base.join(new_name))
        finally:
            await self.refresh_after_mutation(provider, base, renamed=(target, new_name))

    async def refresh_after_mutation(
        self,
        provider: FileSystemProvider,
        base: PathRef,
        *,
        renamed: tuple[EntryVM, str] | None = None,
    ) -> None:
        """Refresh the affected location without selecting a different user's row."""

        def current() -> bool:
            return not self._disposed and self._provider is provider and self._path == base

        async def refresh() -> None:
            if not current():
                return
            cursor = self.selected_entry
            cursor_name = cursor.entry.name if cursor is not None else None
            renamed_cursor = renamed is not None and cursor is renamed[0]
            marks = {entry.entry.name for entry in self._entries if entry.is_marked}
            if renamed is not None and renamed[0].is_marked:
                # A marked entry that was renamed keeps its mark under its new name.
                marks.discard(renamed[0].entry.name)
                marks.add(renamed[1])
            generation = self._reload_generation + 1
            await self._reload()
            if not current() or self._reload_generation != generation:
                return
            self.set_marked_entries(
                (entry for entry in self._entries if entry.entry.name in marks), marked=True
            )
            if (
                renamed_cursor
                and renamed is not None
                and not any(entry.entry.name == cursor_name for entry in self._entries)
            ):
                cursor_name = renamed[1]
            index = next(
                (
                    i
                    for i, entry in enumerate(self.filtered_entries)
                    if entry.entry.name == cursor_name
                ),
                None,
            )
            if index is not None:
                self.move_cursor_to(index)

        task = asyncio.create_task(refresh())
        cancelled = False
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                cancelled = True
        task.result()
        if cancelled:
            raise asyncio.CancelledError

    # ── Internal: listing & state ───────────────────────────────────────────

    async def _reload(self, *, strict_missing: bool = False) -> None:
        self._reload_generation += 1
        generation = self._reload_generation
        provider = self._provider
        path = self._path
        # Clear the prior error text BEFORE entering LOADING so a
        # retry after a prior failure doesn't render the LOADING
        # placeholder as ``"loading...: <stale error>"`` (see
        # ``_placeholder_for_current_state`` which appends
        # ``_error_text`` to every non-IDLE placeholder). The
        # error-recovery branches below re-populate it from the
        # fresh exception; the success path drops it explicitly
        # at the end of the method.
        self._error_text = None
        self._listing_notice = None
        self._clear_marks()
        self._set_state(PaneState.LOADING)
        request = _ListingRequest(generation, provider, path, strict_missing)
        self._listing_request = request
        try:
            if self._listing.state.status is AsyncResourceStatus.IDLE:
                await self._listing.load()
            else:
                await self._listing.reload()
        except asyncio.CancelledError:
            await self._drain_listing(request)
            self._settle_cancelled_listing(generation, provider, path)
            raise
        if await self._drain_listing(request):
            self._settle_cancelled_listing(generation, provider, path)
            raise asyncio.CancelledError
        if not self._reload_is_current(generation, provider, path):
            return
        state = self._listing.state
        if isinstance(state, AsyncResourceError) and not isinstance(state.error, Exception):
            raise state.error
        if not isinstance(state, AsyncResourceReady) or state.value.generation != generation:
            # The listing call ended with CancelledError by itself, so no outcome exists.
            self._settle_cancelled_listing(generation, provider, path)
            raise asyncio.CancelledError
        if state.value.error is not None:
            self._apply_failure(state.value.error, strict_missing)
        else:
            self._apply_listing(state.value.entries, state.value.notice, path)

    @staticmethod
    async def _drain_listing(request: _ListingRequest) -> bool:
        """Wait until the provider call of ``request`` has ended.

        The resource stops waiting for a cancelled call, but a provider can ignore
        the cancellation. Callers that cancel a reload rely on its end. Return
        whether this task was cancelled while it waited.

        ``shield`` also raises ``CancelledError`` when the listing call itself ends
        cancelled, which is how the resource ends a superseded reload's call. Only
        a new cancellation request on the current task counts, so a superseded
        reload still ends normally.
        """
        task = request.task
        current = asyncio.current_task()
        requests_before = current.cancelling() if current is not None else 0
        cancelled = False
        while task is not None and not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                if current is not None and current.cancelling() > requests_before:
                    cancelled = True
            except Exception:
                break
        return cancelled

    def _settle_cancelled_listing(
        self,
        generation: int,
        provider: FileSystemProvider,
        path: PathRef,
    ) -> None:
        # A listing cancelled in flight has no reply left to end its LOADING state.
        if self._reload_is_current(generation, provider, path) and self._state is PaneState.LOADING:
            if self._entries_path != path:
                # These rows belong to the directory navigated away from.
                self._replace_entries([])
            self._set_state(PaneState.IDLE if self.entries else PaneState.EMPTY)

    async def _load_listing(self) -> _ListingOutcome:
        request = self._listing_request
        if request is None:
            raise RuntimeError("listing started without a request")
        request.task = asyncio.current_task()
        try:
            if request.strict_missing and isinstance(request.provider, DirectoryNavigationVerifier):
                await request.provider.verify_directory(request.path)
            raw, notice = await _list_for_display(request.provider, request.path)
        except Exception as error:
            return _ListingOutcome(request.generation, error=error)
        return _ListingOutcome(request.generation, entries=tuple(raw), notice=notice)

    def _apply_listing(
        self, entries: tuple[FileEntry, ...], notice: str | None, path: PathRef
    ) -> None:
        self._error_text = None
        self._listing_notice = notice
        materialized = self._materialize_entries(entries, self._path)
        self._replace_entries(materialized)
        self._entries_path = path
        # IDLE if at least one real entry; EMPTY only if neither real entries
        # nor a ".." row is present (i.e. truly root + empty bucket).
        self._set_state(PaneState.IDLE if materialized else PaneState.EMPTY)

    def _apply_failure(self, error: Exception, strict_missing: bool) -> None:
        if isinstance(error, NotFoundError):
            # Root listing: an unknown path at root means empty (e.g. an
            # empty bucket); deeper paths surface as ERROR. The root
            # branch intentionally leaves ``_error_text`` UNCHANGED
            # (versus the sibling branches below, which set it from
            # ``str(error)``) so the placeholder reads as the plain
            # "empty" copy rather than carrying the underlying error
            # string. See :class:`PaneState` docstring for the contract.
            if self._path.is_root and not strict_missing:
                self._replace_entries([])
                self._set_state(PaneState.EMPTY)
                return
            state = PaneState.ERROR
        elif isinstance(error, AuthRequiredError):
            state = PaneState.AUTH_REQUIRED
        elif isinstance(error, PermissionDeniedError):
            state = PaneState.FORBIDDEN
        elif isinstance(error, ProviderUnreachableError):
            state = PaneState.UNREACHABLE
        elif isinstance(error, ProviderError):
            state = PaneState.ERROR
        else:
            # Non-ProviderError escape — a programmer bug, an
            # OSError from the socket layer, or any other exception
            # not modelled by the provider taxonomy. Without this
            # net the failure would be swallowed by Textual's
            # ``run_worker`` machinery and the pane permanently
            # stuck on LOADING with no user path to recovery.
            self._error_text = redact_text(f"unexpected error: {error}")
            report_unexpected_service_error(
                self._hub,
                service="s3" if self._connection_key is not None else "localfs",
                operation="list",
                error=error,
                source=self._connection_key[1] if self._connection_key is not None else "local",
            )
            self._replace_entries([])
            self._set_state(PaneState.ERROR)
            return
        self._error_text = _visible_error_text(error)
        self._replace_entries([])
        self._set_state(state)

    def _materialize_entries(self, raw: Iterable[FileEntry], path: PathRef) -> list[EntryVM]:
        """Build pane children from one already-completed provider listing."""
        materialized = list(raw)
        if not path.is_root:
            materialized.insert(
                0,
                FileEntry(name="..", kind=EntryKind.DIRECTORY, size=None, modified=None),
            )
        rows = [
            EntryVM(
                entry=entry,
                hub=self._hub,
                dispatcher=self._dispatcher,
                id_prefix=f"{self._id_prefix}.entry",
            )
            for entry in materialized
        ]
        self._show_rows_in_use(rows, path)
        return rows

    def _reload_is_current(
        self,
        generation: int,
        provider: FileSystemProvider,
        path: PathRef,
    ) -> bool:
        return (
            generation == self._reload_generation
            and provider is self._provider
            and path == self._path
        )

    def _replace_entries(self, new_entries: list[EntryVM]) -> None:
        # ONE batch around both loops: ``CompositeVM.batch_update()`` is
        # ref-counted and suppresses the per-mutation events, emitting a
        # single ``CollectionChangedEvent(action="reset")`` on exit. Without
        # it a listing of N entries publishes 2N events, and the
        # ``FilteredCompositeVM`` this composite feeds recomputes its whole
        # visible list on every one of them — quadratic in the row count.
        # Its subscription is ``lambda _: self._recompute()``, so the
        # coalesced "reset" action costs exactly one recompute; no consumer
        # in this repo reads the event's ``action`` field.
        #
        # The batch stops at the loops on purpose — see the ordering note
        # below, which must run with the composite fully published.
        # Pinned structurally by
        # ``test_replace_entries_writes_the_cursor_only_after_a_filter_recompute``.
        with self._inner.batch_update():
            for child in self._entries:
                if child.inner in self._inner:
                    self._inner.remove(child.inner)
                child.dispose()
            self._entries = new_entries
            for child in self._entries:
                self._inner.append(child.inner)
        # ORDER MATTERS: ``_recompute_filtered()`` MUST run before
        # ``self._cursor_index = 0`` because the setter reads
        # ``self._filtered`` to map filtered-position → entry inner.
        # A ``_filtered`` still holding indices into the OLD entries
        # list makes the setter dereference past the end of a shorter
        # new one and raise IndexError (filter narrows to row 5 of 10,
        # refresh returns 3). ``test_a_stale_filtered_list_makes_the
        # _cursor_write_raise`` pins that mechanism directly.
        #
        # Defence in depth, not the only defence: leaving the batch
        # above already emits the coalesced ``action="reset"``, which
        # ``FilteredCompositeVM`` turns into a ``_recompute()`` and so
        # into ``_sync_filtered_from_composite()`` — ``_filtered`` is
        # therefore fresh by the time this line is reached, and a
        # ``set_predicate`` moved inside the batch would not be
        # suppressed either (it calls ``_recompute()`` directly rather
        # than through ``on_collection_changed``). Both regressions run
        # green end-to-end; keeping the sequence here and in this order
        # is what stops a later edit from landing the cursor write in
        # the one window — inside the batch, before any recompute —
        # where the IndexError is real. Sibling call site
        # ``_set_filter_text`` already has this ordering.
        self._recompute_filtered()
        self._cursor_index = 0
        self._notify("entries")

    def _set_state(self, value: PaneState) -> None:
        if self._state == value:
            return
        self._state = value
        self._notify("state")

    # ── Helpers ─────────────────────────────────────────────────────────────

    def _notify(self, *props: str) -> None:
        """Emit on BOTH the shared hub and this pane's own Observable.

        Each call publishes its names in order. When a name is an input of
        :attr:`viewmodel` and ``"viewmodel"`` is not among them, ``"viewmodel"``
        follows once, after the last name. A mutator therefore cannot forget it.

        Never either/or. The hub send is a published contract two app-level
        subscribers still depend on -- ``AwsTuiApp._on_hub_message_pane_state``
        routes ``"state"`` into the connection-reachability set and
        ``_on_hub_message_cursor`` recomputes the Commands chips off
        ``"cursor_index"``/``"viewmodel"``/``"entries"``, both filtering by
        ``isinstance(sender_object, PaneVM)`` across every pane in the app.
        The subject is what the bound :class:`~aws_tui.ui.widgets.pane.Pane`
        listens to.

        The guard stops a late caller from publishing a property change for
        a disposed view model, matching ``EntryVM._notify`` and
        ``JobRunDetailVM._notify``.
        """
        names = list(props)
        if "viewmodel" not in names and not _VIEWMODEL_INPUTS.isdisjoint(names):
            names.append("viewmodel")
        self._publish(*names)

    # ── Cursor / selection / filter ─────────────────────────────────────────

    def _cursor_target(self) -> EntryVM | None:
        if not self._filtered:
            return None
        idx = max(0, min(self._cursor_index, len(self._filtered) - 1))
        return self._entries[self._filtered[idx]]

    def _move_cursor(self, delta: int | None) -> None:
        if delta is None or not self._filtered:
            return
        new_index = self._cursor_index + delta
        new_index = max(0, min(new_index, len(self._filtered) - 1))
        if new_index == self._cursor_index:
            return
        self._cursor_index = new_index
        self._notify("cursor_index")

    def _toggle_select_cursor(self) -> None:
        target = self._cursor_target()
        if target is None:
            return
        if target.is_parent_link:
            return
        if not self._is_multiselect_mode:
            self._set_multiselect(True)
        target.toggle_mark()
        self._notify("viewmodel")

    def _set_multiselect(self, value: bool) -> None:
        if self._is_multiselect_mode == value:
            return
        self._is_multiselect_mode = value
        if not value:
            self._clear_marks()
        self._notify("is_multiselect_mode")

    def _select_all(self) -> None:
        if not self._filtered:
            return
        if not self._is_multiselect_mode:
            self._set_multiselect(True)
        for idx in self._filtered:
            entry = self._entries[idx]
            if not entry.is_parent_link:
                entry.set_marked(True)
        self._notify("viewmodel")

    def _clear_marks(self) -> None:
        for entry in self._entries:
            entry.set_marked(False)
        self._notify("viewmodel")

    def _set_filter_text(self, text: str | None) -> None:
        new = text or ""
        if new == self._filter_text:
            return
        self._filter_text = new
        self._recompute_filtered()
        self._cursor_index = 0
        self._notify("filter_text", "filtered_entries")

    def _filter_predicate(self, inner: ComponentVMOf[EntryState]) -> bool:
        """Predicate used by the inner :class:`FilteredCompositeVM`.

        Mirrors the substring-match semantics ``_recompute_filtered``
        used pre-round-3: an empty filter accepts all rows, a non-empty
        filter matches against ``inner.model.entry.name`` via
        ``_filter_matches``.
        """
        if inner.model.entry.name == ".." or not self._filter_text:
            return True
        return _filter_matches(inner.model.entry.name, self._filter_text)

    def _recompute_filtered(self) -> None:
        # Single source of truth: nudge the FilteredCompositeVM; its
        # ``on_changed`` subscription wired in __init__ re-derives
        # ``_filtered`` via _sync_filtered_from_composite. Pass a
        # FRESH closure each call to avoid retaining a stale filter
        # predicate if the VMx implementation ever optimizes
        # same-object predicate updates.
        def _live_predicate(inner: ComponentVMOf[EntryState]) -> bool:
            return self._filter_predicate(inner)

        self._filtered_composite.set_predicate(_live_predicate)

    def _sync_filtered_from_composite(self) -> None:
        """Re-derive ``_filtered`` from the composite's visible set."""
        visible_set = set(self._filtered_composite.visible)
        if not visible_set:
            self._filtered = ()
            return
        indices = [i for i, entry in enumerate(self._entries) if entry.inner in visible_set]
        if self._sort_field is not None:
            parents = [i for i in indices if self._entries[i].is_parent_link]
            real = [i for i in indices if not self._entries[i].is_parent_link]
            real.sort(key=lambda i: (self._entries[i].name.casefold(), self._entries[i].name))
            if self._sort_field is PaneSortField.NAME:
                if self._sort_descending:
                    real.reverse()
            else:

                def metadata(index: int) -> int | datetime | None:
                    entry = self._entries[index].entry
                    if self._sort_field is PaneSortField.SIZE:
                        return entry.size
                    modified = entry.modified
                    if modified is None:
                        return None
                    return (
                        modified.replace(tzinfo=UTC)
                        if modified.tzinfo is None
                        else modified.astimezone(UTC)
                    )

                known = [i for i in real if metadata(i) is not None]
                unknown = [i for i in real if metadata(i) is None]
                known.sort(key=lambda i: metadata(i) or 0, reverse=self._sort_descending)
                real = known + unknown
            indices = parents + real
        self._filtered = tuple(indices)

    # ── Composite children factory ─────────────────────────────────────────

    def _initial_children(self) -> Iterable[ComponentVMOf[EntryState]]:
        return tuple(e.inner for e in self._entries)


__all__ = ["PaneState", "PaneVM", "PaneViewModel"]
