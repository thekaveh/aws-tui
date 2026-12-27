# src/aws_tui/ui/widgets/emr_serverless/job_runs_pane.py
"""JobRunsPane — LEFT pane of the EMR page.

Pane chrome + state-filter chip row + column header + scrollable run
list. Master-detail; the parent ``EmrServerlessPage`` listens for
the ``RunSelected`` message and re-points the RIGHT detail pane.

Selection follows the cursor: ``Up`` / ``Down`` move the cursor AND
fire ``RunSelected`` (the detail follows immediately, no Enter
required — same UX as a list-master-detail UI). ``Enter`` and click
are also valid commits. ``r`` posts ``RefreshRequested``.

Wide rows align three columns:

         NAME              DATE & TIME UTC
    ●    nightly-job      2026-06-25 12:01
    ●    ad-hoc           2026-06-27 12:05
    ●    retry-7b3        2026-06-26 11:58

Compact rows omit the timestamp to reserve name/ID space. The detail
pane provides full identity, state and timestamp through keyboard
navigation at every width. State glyphs share the filter-chip legend.
"""

from __future__ import annotations

import asyncio
from datetime import UTC
from typing import ClassVar

from reactivex.abc import DisposableBase
from textual.app import ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Horizontal, VerticalScroll
from textual.css.query import NoMatches
from textual.events import Click
from textual.message import Message as TextualMessage
from textual.widget import Widget
from textual.widgets import Static

from aws_tui.domain.emr_serverless import JobRunState, JobRunSummary
from aws_tui.ui.control_chars import escape_controls
from aws_tui.ui.widgets._deferred_refresh import requeue_pending_refresh_on_screen_change
from aws_tui.vm.emr_serverless.job_runs_vm import JobRunsVM
from aws_tui.vm.file_manager.pane_vm import PaneState

#: Plain (non-markup) glyph per job-run state. Used by the chip
#: row at the top of the pane where filter-active styling already
#: drives the colour via CSS classes.
_STATE_GLYPH: dict[JobRunState, str] = {
    JobRunState.SUCCESS: "✓",
    JobRunState.RUNNING: "●",
    JobRunState.PENDING: "⏸",
    JobRunState.SUBMITTED: "↻",
    JobRunState.SCHEDULED: "↻",
    JobRunState.QUEUED: "↻",
    JobRunState.FAILED: "✗",
    JobRunState.CANCELLED: "⊘",
    JobRunState.CANCELLING: "⊘",
}

#: Colored Rich-markup glyph per job-run state, used as the
#: indicator cell in the runs list. Glyph SHAPES MUST mirror the
#: chip-row glyphs in :data:`_STATE_GLYPH` — the chip strip is
#: the visual legend, and the row indicators are the items the
#: legend describes. User feedback (post-PR-#92): "the green
#: indicator shown before each job run item doesn't match the
#: legend shown at the top of the runs pane … You need to use
#: indicators chosen from among the element items". Colour is
#: derived from semantics (green ✓ done, cyan ● running, yellow
#: ⏸/↻ waiting, red ✗ failed, dim ⊘ cancelled).
_STATE_MARKER: dict[JobRunState, str] = {
    JobRunState.SUCCESS: "[green]✓[/green]",
    JobRunState.RUNNING: "[cyan]●[/cyan]",
    JobRunState.PENDING: "[yellow]⏸[/yellow]",
    JobRunState.SUBMITTED: "[yellow]↻[/yellow]",
    JobRunState.SCHEDULED: "[yellow]↻[/yellow]",
    JobRunState.QUEUED: "[yellow]↻[/yellow]",
    JobRunState.FAILED: "[red]✗[/red]",
    JobRunState.CANCELLED: "[dim]⊘[/dim]",
    JobRunState.CANCELLING: "[dim]⊘[/dim]",
}

#: Human-readable label per chip (driven by the `1..5` key
#: bindings). Surfaced as the chip's hover tooltip so the user
#: discovers what each chip filters without having to memorise
#: glyphs. User feedback (post-PR-#92): "the legend shown at the
#: top of the runs pane … has no meaningful description for its
#: items". Pairs with the chip key in :data:`_KEY_TO_STATE`.
_CHIP_TOOLTIP: dict[JobRunState, str] = {
    JobRunState.SUCCESS: "Filter: SUCCESS  (press 1 to toggle)",
    JobRunState.RUNNING: "Filter: RUNNING  (press 2 to toggle)",
    JobRunState.PENDING: "Filter: PENDING  (press 3 to toggle)",
    JobRunState.FAILED: "Filter: FAILED  (press 4 to toggle)",
    JobRunState.CANCELLED: "Filter: CANCELLED  (press 5 to toggle)",
}

_KEY_TO_STATE: dict[str, JobRunState] = {
    "1": JobRunState.SUCCESS,
    "2": JobRunState.RUNNING,
    "3": JobRunState.PENDING,
    "4": JobRunState.FAILED,
    "5": JobRunState.CANCELLED,
}

#: Datetime column = ``YYYY-MM-DD HH:MM`` = 16 chars. The detail
#: pane carries the full ISO with seconds; the list shows
#: minute-resolution to keep the column compact.
_DATETIME_FORMAT: str = "%Y-%m-%d %H:%M"
_DATETIME_COL_WIDTH: int = 16
#: Indicator column = 1 visible cell for the glyph + breathing
#: room. Allocated 3 chars so the glyph sits centred.
_INDICATOR_COL_WIDTH: int = 3
# Full date + indicator + 12 name cells + row padding (2), name gap (1)
# and the scroll body's scrollbar (2). Smaller panes prioritize identity.
_FULL_ROW_MIN_WIDTH: int = _DATETIME_COL_WIDTH + _INDICATOR_COL_WIDTH + 12 + 5

#: What the runs list shows: a placeholder, the run rows, whether the Load more
#: row follows, and the safety-limit row. A refresh that would show the same
#: content leaves the mounted rows alone.
_RowsContent = tuple[str | None, tuple[JobRunSummary, ...], bool, str | None]


class _LoadMoreSentinel(Static):
    """Sentinel row appended at the bottom of the runs list when
    the VM has another page available (``has_more=True``). Click
    or PgDn invokes :meth:`JobRunsPane.action_load_more` and the
    VM appends the next page. Carries no run id — the pane's
    ``on_click`` matches by ``isinstance`` to route clicks here
    instead of treating them as a row selection."""

    pass


class _JobRunRow(Horizontal):
    """One job-run row, laid out as a 3-cell Horizontal so each
    column has its own width. Wide rows retain the datetime while
    compact rows reserve that space for NAME. Carries ``run_id`` so the pane's
    :meth:`JobRunsPane.on_click` can map a clicked row to the
    underlying run without sharing a Textual widget id between
    paint cycles (which would race ``remove_children`` / ``mount``
    and crash with ``DuplicateIds`` when the pane re-renders).
    """

    def __init__(
        self,
        run: JobRunSummary,
        *,
        run_id: str,
        classes: str | None = None,
    ) -> None:
        super().__init__(classes=classes)
        self.run_id: str = run_id
        self._run: JobRunSummary = run

    def compose(self) -> ComposeResult:
        marker = _STATE_MARKER.get(self._run.state, "?")
        name = self._run.name or self._run.job_run_id
        # The column header names the zone; the value is converted so it matches it.
        ts = self._run.created_at.astimezone(UTC).strftime(_DATETIME_FORMAT)
        # Indicator cell USES intentional Rich markup (the colored
        # glyph in ``_STATE_MARKER`` — e.g. ``[green]✓[/green]``)
        # so it stays markup-on. NAME is AWS-controlled — job
        # submitters can give a job any name including ``[brackets]``
        # and Rich's parser would crash on it. The name pattern also
        # allows control characters, so they are shown as escapes.
        # Datetime is safe but rendered with ``markup=False`` defensively.
        yield Static(marker, classes="runs-cell-indicator")
        yield Static(escape_controls(name), classes="runs-cell-name", markup=False)
        yield Static(ts, classes="runs-cell-datetime", markup=False)


class JobRunsPane(Widget, can_focus=True):
    DEFAULT_CSS: ClassVar[str] = f"""
    JobRunsPane {{
        height: 1fr;
        layout: vertical;
    }}
    JobRunsPane > .runs-chip-row {{
        height: 1;
        layout: horizontal;
        padding: 0 1;
    }}
    JobRunsPane > .runs-chip-row > .runs-chip {{
        width: auto;
        height: 1;
        padding: 0 1;
        margin: 0 1 0 0;
    }}
    JobRunsPane > .runs-column-header {{
        height: 1;
        padding: 0 1;
        layout: horizontal;
    }}
    JobRunsPane > VerticalScroll {{
        height: 1fr;
    }}
    /* Row = Horizontal of 3 cells (indicator | name | datetime).
       The indicator and datetime cells are fixed-width so the
       columns align across rows; the name cell takes the flex
       middle and ellipsizes long names without nudging the
       trailing datetime out of view. */
    JobRunsPane .runs-row {{
        height: 1;
        padding: 0 1;
        layout: horizontal;
    }}
    JobRunsPane .runs-cell-indicator {{
        width: {_INDICATOR_COL_WIDTH};
        height: 1;
        content-align: left middle;
    }}
    JobRunsPane .runs-cell-name {{
        width: 1fr;
        height: 1;
        padding-right: 1;
        text-overflow: ellipsis;
    }}
    JobRunsPane .runs-cell-datetime {{
        width: {_DATETIME_COL_WIDTH};
        height: 1;
        content-align: right middle;
    }}
    JobRunsPane.-compact .runs-cell-datetime {{
        display: none;
    }}
    /* "Load more" sentinel row sits at the bottom of the runs list
       when the VM has another page available. Dimmed + italic so
       it visually reads as an affordance, not a real run. */
    JobRunsPane .runs-load-more {{
        text-style: dim italic;
        content-align: center middle;
    }}
    """

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("up", "cursor_up", "Up", show=False),
        Binding("down", "cursor_down", "Down", show=False),
        Binding("enter", "commit_selection", "Open"),
        Binding("r", "request_refresh", "Refresh"),
        # PgDn = "load more". Shows in the hint legend so the user
        # discovers the affordance without having to hover the
        # sentinel row at the bottom of the list.
        Binding("pagedown", "load_more", "More"),
        *[
            Binding(k, f"toggle_state_filter('{s.value}')", show=False)
            for k, s in _KEY_TO_STATE.items()
        ],
    ]

    class RunSelected(TextualMessage):
        def __init__(self, run_id: str) -> None:
            super().__init__()
            self.run_id = run_id

    class RefreshRequested(TextualMessage):
        pass

    class LoadMoreRequested(TextualMessage):
        """User asked for the next page of runs (PgDn or click on
        the "Load more" sentinel row). The page widget runs
        :meth:`JobRunsVM.load_more` and the new rows append into
        the existing list."""

        pass

    def __init__(
        self,
        vm: JobRunsVM,
        *,
        id: str | None = None,
        classes: str | None = None,
    ) -> None:
        super().__init__(id=id, classes=classes)
        self._vm: JobRunsVM = vm
        # Round-3 directive §9.bis.11: the View no longer holds a
        # hand-rolled cursor index. The position is derived on demand
        # from ``vm.selected_id`` (the VM-owned canonical slot).
        # Arrow / click handlers call ``vm.select_by_id(next_id)`` which
        # mutates the composite's ``current`` slot; the resulting
        # `selected_id` event drives the same `_repaint_selection`
        # path, plus we paint synchronously in the handler to avoid
        # an event-loop hop's worth of cursor-trail.
        self._sub: DisposableBase | None = None
        self._rows_lock = asyncio.Lock()
        # A poll notifies ``state`` (LOADING), maybe ``runs`` and ``state`` (IDLE)
        # in one burst. They share one queued refresh.
        self._rows_refresh_pending = False
        self._rendered_rows: _RowsContent | None = None

    def compose(self) -> ComposeResult:
        with Horizontal(classes="runs-chip-row"):
            for state in (
                JobRunState.SUCCESS,
                JobRunState.RUNNING,
                JobRunState.PENDING,
                JobRunState.FAILED,
                JobRunState.CANCELLED,
            ):
                chip = Static(
                    f" {_STATE_GLYPH[state]} ",
                    classes=f"runs-chip runs-chip-{state.value.lower()}",
                    id=f"runs-chip-{state.value.lower()}",
                )
                chip.tooltip = _CHIP_TOOLTIP[state]
                yield chip
        with Horizontal(classes="runs-column-header"):
            yield Static("", classes="runs-cell-indicator")
            yield Static("NAME", classes="runs-cell-name")
            yield Static("DATE & TIME UTC", classes="runs-cell-datetime")
        # The pane owns keyboard focus. A focused scroll body would take a
        # click on a row and handle PgDn itself, as a scroll, not a load.
        yield VerticalScroll(id="runs-body", can_focus=False)

    async def on_mount(self) -> None:
        self.border_title = "runs"
        self._refresh_chips()
        # Round-3 directive §9.bis.11 / PR #103 retirement: subscribe
        # to JobRunsVM's per-instance Observable. This Subject only
        # fires for THIS VM, so no `sender_object` filtering is
        # needed against cross-VM `state` echoes from sibling EMR
        # VMs sharing the hub.
        self._sub = self._vm.on_property_changed.subscribe(on_next=self._on_vm_property_changed)
        requeue_pending_refresh_on_screen_change(
            self, lambda: self._rows_refresh_pending, self._flush_rows_refresh
        )
        await self._refresh_rows()

    def on_resize(self) -> None:
        self._sync_compact()
        self.call_after_refresh(self._reveal_selection)

    def watch_virtual_size(self) -> None:
        # Textual can send this pane no Resize for a new size: a layout map rebuilt
        # between the mount and the next layout pass already holds the pane, so that
        # pass finds nothing new or resized. The size still changes, and with it the
        # virtual size, so decide here as well, once the layout pass has finished.
        self.call_later(self._sync_compact)

    def _sync_compact(self) -> None:
        # Reserve identity before spending 16 cells on a timestamp. The
        # selected run's full time remains available in keyboard detail.
        width = self.content_size.width
        if width:
            self.set_class(width < _FULL_ROW_MIN_WIDTH, "-compact")

    def on_unmount(self) -> None:
        if self._sub is not None:
            self._sub.dispose()
            self._sub = None

    # ── Actions ─────────────────────────────────────────────────────────────

    def action_toggle_state_filter(self, state_value: str) -> None:
        self._vm.toggle_state_filter(JobRunState(state_value))

    def _cursor_index(self) -> int:
        """Derived cursor index over ``vm.selected_id``. Returns 0
        when no run is selected (the default ENTER target)."""
        runs = self._vm.runs
        if not runs:
            return 0
        sel = self._vm.selected_id
        if sel is None:
            return 0
        for idx, r in enumerate(runs):
            if r.job_run_id == sel:
                return idx
        return 0

    def _cursor_is_on_visible_row(self) -> bool:
        """True when ``vm.selected_id`` actually points at a row in
        the current ``vm.runs`` projection. False when no selection,
        or when a state-filter chip toggle hid the selected row (the
        VM's selection is intentionally non-destructive over filter
        projections — see test_state_filter_does_not_lose_selection_on
        _filter_change)."""
        sel = self._vm.selected_id
        if sel is None:
            return False
        return any(r.job_run_id == sel for r in self._vm.runs)

    def action_cursor_up(self) -> None:
        runs = self._vm.runs
        if not runs:
            return
        # When the prior selection is hidden by the active state
        # filter, ``_cursor_index()`` reports 0 even though no row
        # is visually cursored — pressing Up would silently no-op.
        # Snap to the LAST visible row so Up has the intuitive "wrap
        # in from below" effect on a stale-selection list.
        if not self._cursor_is_on_visible_row():
            target_id = runs[-1].job_run_id
            self._vm.select_by_id(target_id)
            self._repaint_selection()
            self._post_run_selected_for_cursor()
            return
        cur = self._cursor_index()
        if cur <= 0:
            return
        target_id = runs[cur - 1].job_run_id
        # Mutate the VM (the canonical cursor slot) BEFORE painting
        # so a subsequent _repaint_selection reads the new selected
        # id from the VM. Same lightweight class-flip repaint, same
        # master-detail RunSelected post — only the cursor source of
        # truth moved.
        self._vm.select_by_id(target_id)
        self._repaint_selection()
        self._post_run_selected_for_cursor()

    def action_cursor_down(self) -> None:
        runs = self._vm.runs
        if not runs:
            return
        # Same hidden-selection handling as ``action_cursor_up`` — snap
        # to the first visible row so Down works symmetrically.
        if not self._cursor_is_on_visible_row():
            target_id = runs[0].job_run_id
            self._vm.select_by_id(target_id)
            self._repaint_selection()
            self._post_run_selected_for_cursor()
            return
        cur = self._cursor_index()
        if cur + 1 >= len(runs):
            return
        target_id = runs[cur + 1].job_run_id
        self._vm.select_by_id(target_id)
        self._repaint_selection()
        self._post_run_selected_for_cursor()

    def action_commit_selection(self) -> None:
        # Enter is a no-op-vs-Up/Down: the cursor-move already fired
        # RunSelected. We still post it on commit so a click or Enter
        # without any prior arrow press also lands the detail.
        self._post_run_selected_for_cursor()

    def _post_run_selected_for_cursor(self) -> None:
        runs = self._vm.runs
        idx = self._cursor_index()
        if not runs or not (0 <= idx < len(runs)):
            return
        run_id = runs[idx].job_run_id
        self.post_message(self.RunSelected(run_id))

    def action_request_refresh(self) -> None:
        self.post_message(self.RefreshRequested())

    def action_load_more(self) -> None:
        """Post LoadMoreRequested if the VM has another page. No-op
        when the list is already fully drained — the user can
        still press PgDn idly without triggering a wasted call."""
        if self._vm.has_more:
            self.post_message(self.LoadMoreRequested())

    # ── Mouse ───────────────────────────────────────────────────────────────

    def on_click(self, event: Click) -> None:
        """Click on a row → move cursor to that row + select it.

        Mirrors S3's pane click behaviour. Click on the "Load more"
        sentinel row at the bottom fires :class:`LoadMoreRequested`
        instead of a selection. Rows mount as :class:`_JobRunRow`
        widgets carrying ``run_id`` as a Python attribute; the
        sentinel is a :class:`_LoadMoreSentinel` (matched by
        ``isinstance`` so it can't collide with a row). We walk the
        event widget chain to find whichever marker comes first.
        """
        target: object | None = event.widget
        while target is not None:
            if isinstance(target, _LoadMoreSentinel):
                self.action_load_more()
                return
            if isinstance(target, _JobRunRow):
                # Click → cursor moves to that run via the VM's
                # canonical select_by_id() slot; same downstream paint +
                # post as the arrow path.
                self._vm.select_by_id(target.run_id)
                self._repaint_selection()
                self.post_message(self.RunSelected(target.run_id))
                return
            target = getattr(target, "parent", None)

    # ── Internal ────────────────────────────────────────────────────────────

    def _on_vm_property_changed(self, prop: str) -> None:
        """Round-3 directive: per-VM Observable subscription. The
        cross-VM `state` collision the PR #103 hub-filter was
        guarding against can't reach this handler because the
        Subject is scoped to JobRunsVM only.

        Selection changes only repaint/reveal existing rows. Rebuilding
        them on every arrow press would cause visible flicker.
        """
        if prop == "selected_id":
            self._repaint_selection()
        elif prop == "state_filter":
            self.call_after_refresh(self._refresh_chips)
            self._schedule_rows_refresh()
        elif prop in {"runs", "state"}:
            self._schedule_rows_refresh()

    def _schedule_rows_refresh(self) -> None:
        if self._rows_refresh_pending:
            return
        self._rows_refresh_pending = True
        self.call_after_refresh(self._flush_rows_refresh)

    async def _flush_rows_refresh(self) -> None:
        self._rows_refresh_pending = False
        await self._refresh_rows()

    def _refresh_chips(self) -> None:
        active = self._vm.state_filter
        for state in (
            JobRunState.SUCCESS,
            JobRunState.RUNNING,
            JobRunState.PENDING,
            JobRunState.FAILED,
            JobRunState.CANCELLED,
        ):
            try:
                chip = self.query_one(f"#runs-chip-{state.value.lower()}", Static)
            except NoMatches:
                continue
            if state in active:
                chip.add_class("-active")
            else:
                chip.remove_class("-active")

    def _repaint_selection(self) -> None:
        """Flip the ``-selected`` class on the rows so the visible
        cursor matches the VM's `selected_id` — WITHOUT re-mounting.
        Used by arrow / click handlers where only the cursor
        position changed; the underlying run rows are unchanged so
        wiping them and rebuilding (``_refresh_rows``) is pure
        flicker. Under round-3 (§9.bis.11) the cursor source of
        truth is the VM's `selected_id`; the View is a derived
        projection."""
        target_run_id = self._vm.selected_id
        for row in self.query(_JobRunRow):
            row.set_class(row.run_id == target_run_id, "-selected")
        self._reveal_selection()

    def _reveal_selection(self) -> None:
        """Reveal the current mounted selection without changing its identity."""
        if not self.is_attached or not self._vm.is_constructed:
            return
        body = self.query_one("#runs-body", VerticalScroll)
        for row in body.query(_JobRunRow):
            if row.run_id == self._vm.selected_id:
                body.scroll_to_widget(row, animate=False, immediate=True)
                break

    def _rows_content(self) -> _RowsContent:
        """Return what the runs list shows for the VM's current state."""
        vm = self._vm
        state = vm.state
        # Order mirrors ``JobRunDetailPane._refresh``: PROVIDER-error
        # states FIRST (UNREACHABLE / AUTH_REQUIRED / FORBIDDEN /
        # ERROR), then LOADING, then EMPTY / empty-cache fallback,
        # then the rows. The old ordering checked ``EMPTY or not
        # runs`` before the error branches, so an UNREACHABLE pane
        # with an empty ``runs`` cache (the typical post-error case)
        # silently rendered "(no runs)" instead of the actionable
        # placeholder.
        # A background poll sets LOADING on rows that are already loaded; keep them shown and
        # show the placeholder only when there is nothing to show yet.
        if state is PaneState.LOADING and not vm.loaded_count:
            return "loading…", (), False, None
        # The error text can quote AWS data, so its control characters are shown as escapes.
        if state is PaneState.UNREACHABLE:
            text = vm.error_text or "endpoint unreachable — press r to retry"
            return escape_controls(text), (), False, None
        if state is PaneState.AUTH_REQUIRED:
            return "authentication required — aws sso login --profile <X>", (), False, None
        if state is PaneState.FORBIDDEN:
            text = vm.error_text or "permission denied — check IAM policy"
            return escape_controls(text), (), False, None
        if state is PaneState.ERROR:
            return escape_controls(vm.error_text or "error — press r to retry"), (), False, None
        # The footer follows the loaded runs, not the filtered ones: a filter
        # that hides every loaded run still leaves the next page to load.
        limit_text = (
            f"Showing first {vm.loaded_count} runs · safety limit"
            if not vm.has_more and vm.limit_reached
            else None
        )
        runs = vm.runs
        if runs:
            return None, runs, vm.has_more, limit_text
        placeholder = "(no runs match the filter)" if vm.loaded_count else "(no runs)"
        return placeholder, (), vm.has_more, limit_text

    async def _refresh_rows(self) -> None:
        # Initial mount and queued state/runs notifications share this DOM.
        async with self._rows_lock:
            await self._replace_rows()

    async def _replace_rows(self) -> None:
        if not self.is_attached or not self._vm.is_constructed:
            return
        try:
            body = self.query_one("#runs-body", VerticalScroll)
        except Exception:
            return
        content = self._rows_content()
        # A poll that changed nothing must not rebuild the list: with 1,000 runs
        # each rebuild takes more than a second on the event loop.
        if content == self._rendered_rows:
            # A refresh still brings the selected run back into view, as a rebuild does.
            self.call_after_refresh(self._reveal_selection)
            return
        self._rendered_rows = None
        await body.remove_children()
        if not self.is_attached or not self._vm.is_constructed:
            return
        placeholder, runs, load_more, limit_text = content
        # ``markup=False`` on every placeholder Static. The error
        # branches embed VM ``error_text`` (mapped from boto /
        # OSError) which routinely contains ``[…]`` — Rich would
        # crash the runs pane render. Sibling JobRunDetailPane /
        # JobRunLogsPane already guard their analogue branches; this
        # was the asymmetric holdout. Static-string branches get
        # the guard too for parity.
        rows: list[Widget] = []
        if placeholder is not None:
            rows.append(Static(placeholder, classes="runs-placeholder", markup=False))
        # The cursor position is derived from `vm.selected_id`; on
        # first mount or after a refresh that clears the prior
        # selection, the VM-side restore logic re-points current
        # (or leaves it None). Either way, paint via id match —
        # there is no View-side fallback clamp needed.
        cursor_run_id = self._vm.selected_id
        for r in runs:
            row_classes = "runs-row"
            if r.job_run_id == cursor_run_id:
                row_classes += " -selected"
            rows.append(_JobRunRow(r, run_id=r.job_run_id, classes=row_classes))
        if load_more:
            rows.append(
                _LoadMoreSentinel(
                    "↓  Load more  (PgDn)",
                    classes="runs-row runs-load-more",
                )
            )
        elif limit_text is not None:
            rows.append(Static(limit_text, classes="runs-row runs-load-more", markup=False))
        await body.mount_all(rows)
        self._rendered_rows = content
        # Resolve current identity after actual mounting and the next layout;
        # selection may have changed while the children were being mounted.
        self.call_after_refresh(self._repaint_selection)


__all__ = ["JobRunsPane"]
