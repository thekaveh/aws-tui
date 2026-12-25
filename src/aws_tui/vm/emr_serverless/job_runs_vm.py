"""JobRunsVM — LEFT pane's run-list state.

Scoped to one application at a time. State-filter chips are
multi-select with all-on default; toggling a chip re-applies the
filter against the cached list — no API call.

The token pager stores summaries in provider order. A private
:class:`CompositeVM` owns one :class:`ComponentVMOf` row per run id
and retains surviving rows on refresh and load more. Selection is
projected from the composite's ``current`` row.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence

from vmx import (
    ComponentVMOf,
    CompositeVM,
    ConstructionStatus,
    Dispatcher,
    Message,
    MessageHub,
)

from aws_tui.domain.emr_serverless import (
    EmrServerlessClientProtocol,
    JobRunState,
    JobRunSummary,
)
from aws_tui.domain.filesystem import ProviderError
from aws_tui.infra.redaction import redact_text
from aws_tui.vm._component import IsolatedComponentVM
from aws_tui.vm._reconcile import reconcile_rows
from aws_tui.vm._token_paging import reject_token_cycles
from aws_tui.vm.emr_serverless._errors import map_provider_error
from aws_tui.vm.file_manager.pane_vm import PaneState
from aws_tui.vm.paging import BoundedTokenPagedComposition
from aws_tui.vm.service_diagnostics import report_unexpected_service_error

_ALL_STATES: frozenset[JobRunState] = frozenset(JobRunState)
_MAX_JOB_RUN_ITEMS = 1_000

# Pre-terminal states the poller uses to keep the active (60-s)
# cadence. See ``has_active_runs`` for the rationale; ``CANCELLING``
# is included because the user just requested a cancel and the state
# landing on ``CANCELLED`` is the signal they're waiting on.
_ACTIVE_STATES: frozenset[JobRunState] = frozenset(
    {
        JobRunState.SUBMITTED,
        JobRunState.PENDING,
        JobRunState.SCHEDULED,
        JobRunState.QUEUED,
        JobRunState.RUNNING,
        JobRunState.CANCELLING,
    }
)


class JobRunsVM(IsolatedComponentVM):
    def __init__(
        self,
        *,
        client: EmrServerlessClientProtocol,
        hub: MessageHub[Message],
        dispatcher: Dispatcher,
    ) -> None:
        super().__init__(name="emr.job_runs", hub=hub, dispatcher=dispatcher)
        self._client = client
        self._hub: MessageHub[Message] = hub
        self._dispatcher: Dispatcher = dispatcher
        self._application_id: str | None = None
        self._pager_refresh_existing_count: int = 0
        self._paging_identity: tuple[str | None, str | None] | None = None
        self._pager: BoundedTokenPagedComposition[JobRunSummary, str] = self._new_pager()
        # The runs the rows were last reconciled from. A refresh cancelled while
        # it re-reads the later pages leaves the pager with fewer runs than the rows.
        self._reconciled_items: list[JobRunSummary] = []
        self._has_more_suppressed: bool = False
        self._paging_failure_state: PaneState | None = None
        self._state: PaneState = PaneState.EMPTY
        self._error_text: str | None = None
        self._state_filter: frozenset[JobRunState] = _ALL_STATES
        self._paging_lock = asyncio.Lock()
        # CompositeVM owns the per-row VMs + the canonical ``current``
        # slot. ``selected_id`` is derived; the composite is NOT
        # exposed in the public surface (round-3 directive §9.bis.11).
        self._inner: CompositeVM[ComponentVMOf[JobRunSummary]] = (
            CompositeVM[ComponentVMOf[JobRunSummary]]
            .builder()
            .name("emr.job_runs")
            .services(hub, dispatcher)
            .children(lambda: ())
            .auto_construct_on_add(True)
            .build()
        )
        self._own(self._inner)

    # ── Public surface ──────────────────────────────────────────────────────

    @property
    def runs(self) -> tuple[JobRunSummary, ...]:
        return tuple(run for run in self._items if run.state in self._state_filter)

    @property
    def _items(self) -> list[JobRunSummary]:
        return self._pager.items

    @property
    def loaded_count(self) -> int:
        """How many runs are loaded, including the runs the state filter hides."""
        return len(self._items)

    def has_loaded_run(self, run_id: str) -> bool:
        """Whether ``run_id`` is loaded, including a run the state filter hides."""
        return any(run.job_run_id == run_id for run in self._items)

    @property
    def selected_id(self) -> str | None:
        current = self._inner.current
        if current is None:
            return None
        return current.model.job_run_id

    @property
    def selected_summary(self) -> JobRunSummary | None:
        current = self._inner.current
        return current.model if current is not None else None

    @property
    def state(self) -> PaneState:
        return self._state

    @property
    def state_filter(self) -> frozenset[JobRunState]:
        return self._state_filter

    @property
    def application_id(self) -> str | None:
        return self._application_id

    @property
    def error_text(self) -> str | None:
        return self._error_text

    @property
    def has_more(self) -> bool:
        """``True`` when at least one more page of runs is available
        for the current application. The pane shows a "load more"
        sentinel row in that case; ``PgDn`` triggers ``load_more``."""
        return self._pager.has_more and not self._has_more_suppressed

    @property
    def paging_failure_state(self) -> PaneState | None:
        """Typed failure of the last ``load_more`` read, or ``None``.

        A paging failure keeps ``state`` unchanged so the loaded rows stay
        visible. Credential recovery still needs to know which kind of
        read failed, so the failure kind is kept here until the next
        refresh or application switch."""
        return self._paging_failure_state

    @property
    def limit_reached(self) -> bool:
        return self._pager.limit_reached

    def set_application(self, app_id: str | None) -> None:
        """Re-scope to a new application. Clears selection + cache;
        caller must subsequently call :meth:`refresh`."""
        if self._application_id == app_id:
            return
        self._application_id = app_id
        prior_selected_id = self.selected_id
        self._clear_items()
        self._has_more_suppressed = False
        self._paging_failure_state = None
        # Clear the prior app's error text — without this the
        # window between set_application and refresh's next state
        # write briefly carries the OLD app's error_text alongside
        # the NEW state. Sibling parity with JobRunLogsVM.set_target
        # and PaneVM._reload, both of which clear error_text at
        # the equivalent seam.
        self._error_text = None
        if prior_selected_id is not None:
            # Removing the current row already cleared the composite selection.
            self._notify("selected_id")
        self._notify("runs")
        self._set_state(PaneState.LOADING if app_id is not None else PaneState.EMPTY)

    def select_by_id(self, run_id: str) -> None:
        if self.selected_id == run_id:
            return
        for row in self._inner:
            if row.model.job_run_id == run_id:
                self._inner.current = row
                self._notify("selected_id")
                return

    def set_state_filter(self, states: frozenset[JobRunState]) -> None:
        if states == self._state_filter:
            return
        self._state_filter = states
        self._notify("state_filter")
        self._notify("runs")

    def toggle_state_filter(self, state: JobRunState) -> None:
        states = set(self._state_filter)
        if state in states:
            states.discard(state)
        else:
            states.add(state)
        self.set_state_filter(frozenset(states))

    async def refresh(self, *, expected_application_id: str | None = None) -> None:
        async with self._paging_lock:
            if (
                expected_application_id is not None
                and self._application_id != expected_application_id
            ):
                return
            await self._refresh_locked()

    async def _refresh_locked(self) -> None:
        """Re-read the first page of runs, then the pages already loaded.

        An application switch arrives with an empty list, so it reads one
        boto page through :meth:`list_job_runs_page`. A refresh of a loaded
        list (manual ``r``, the periodic poller) replaces the list with the
        fresh first page and then follows its continuation tokens until the
        list again holds as many runs as before, and at most one page more to
        find the selected run. Pages added with ``load_more`` and a selection on
        one of them survive the poll; the rows are reconciled once, after the
        last page. A later page that fails ends the re-read there: the list keeps
        the pages read so far and reports the page error."""
        if self._application_id is None:
            self._clear_items()
            self._set_state(PaneState.EMPTY)
            return
        # Capture the target identity BEFORE the await so a
        # concurrent ``set_application(B)`` (from picker / Shift+A)
        # that lands while ``list_job_runs_page`` is in flight
        # doesn't let app A's late response write into the
        # accumulator under app B's identity. The pollers
        # (``_tick_runs``) and user actions (``select_application``,
        # ``cycle_application``) run in DIFFERENT Textual worker
        # groups, so ``exclusive=True`` does not protect against
        # cross-group interleaving.
        target_app_id = self._application_id
        pager = self._pager
        self._set_state(PaneState.LOADING)
        self._has_more_suppressed = False
        self._paging_failure_state = None
        # The baseline is the list the rows show, not the pager: a refresh cancelled
        # during its re-read must not make this one cut the list short.
        prior_items = self._reconciled_items
        self._pager_refresh_existing_count = len(prior_items)
        self._paging_identity = (target_app_id, None)
        try:
            await pager.refresh_command.execute_async()
        except ProviderError as exc:
            if not self._owns_paging(pager, target_app_id):
                return  # target changed mid-flight; drop the stale error
            new_state, self._error_text = map_provider_error(exc)
            self._set_state(new_state)
            return
        except Exception as exc:  # defensive
            # Non-ProviderError escape (botocore param-validation,
            # OSError, programmer bug). Same shield JobRunLogsVM
            # already has — without it the worker exception is
            # swallowed by Textual's run_worker and the runs pane
            # is permanently stuck on LOADING.
            if not self._owns_paging(pager, target_app_id):
                return
            self._error_text = redact_text(f"unexpected error: {exc}")
            report_unexpected_service_error(
                self._hub, service="emr-serverless", operation="list_job_runs", error=exc
            )
            self._set_state(PaneState.ERROR)
            return
        finally:
            self._paging_identity = None
        # The rows are not reconciled yet, so the selection still names its row
        # even when the fresh first page no longer holds it. The search for it
        # stops one page past the loaded list: a run that new runs pushed further
        # down is dropped, so a poll never pages the whole list.
        selection_bound = len(prior_items) + max(len(self._items), 1)
        while (
            self._owns_paging(pager, target_app_id)
            and self.has_more
            and (
                len(self._items) < len(prior_items)
                or (
                    self.selected_id is not None
                    and not self.has_loaded_run(self.selected_id)
                    and len(self._items) < selection_bound
                )
            )
        ):
            if not await self._append_page_locked(target_app_id):
                break
        if not self._owns_paging(pager, target_app_id):
            return  # target changed mid-flight; drop the stale response

        # An equal page may still carry a new token, which the pager retains.
        # A failed later page changes the load-more sentinel.
        if self._items != prior_items or self._paging_failure_state is not None:
            self._reconcile_rows()
            self._notify("runs")
        # Success path — drop any error text carried forward from a
        # prior failed poll (sibling parity with PaneVM._reload). A failed
        # later page keeps its own text, as ``load_more`` does.
        if self._paging_failure_state is None:
            self._error_text = None
        # Provider emptiness is independent of the local state-filter projection.
        self._set_state(PaneState.IDLE if self._items else PaneState.EMPTY)

    async def load_more(self) -> None:
        async with self._paging_lock:
            await self._load_more_locked()

    async def _load_more_locked(self) -> None:
        """Fetch the next page using ``next_token`` and append to
        the accumulator. No-op when ``has_more`` is False or no
        application is selected. Errors map the same way as
        :meth:`refresh`; on error we KEEP the existing accumulated
        runs (no destructive reset on a paging failure)."""
        if self._application_id is None or not self.has_more:
            return
        # Capture the app and the pager before the await. An application
        # switch replaces the pager, and its stale page or error must not land.
        target_app_id = self._application_id
        pager = self._pager
        prior_items = self._items
        appended = await self._append_page_locked(target_app_id)
        if not self._owns_paging(pager, target_app_id):
            return  # pagination identity changed mid-flight; drop the stale response
        if not appended or self._items == prior_items:
            # A failed read drops the sentinel. An empty page or a stale no-op
            # may still have changed the token.
            self._notify("runs")
            return
        self._reconcile_rows()
        self._notify("runs")

    async def _append_page_locked(self, target_app_id: str) -> bool:
        """Append the next page to the pager; return whether it was read.

        The caller reconciles the rows. ``False`` means the read failed or
        was superseded by an application switch."""
        pager = self._pager
        self._paging_identity = (target_app_id, pager.current_token)
        try:
            await pager.load_more_command.execute_async()
        except ProviderError as exc:
            # load_more is APPEND-only — a failure on the next-page
            # fetch must NOT destroy the already-loaded rows by
            # transitioning the whole pane to ERROR/UNREACHABLE/
            # FORBIDDEN (the view would early-return on every
            # non-IDLE state and render only the placeholder,
            # hiding the user's existing 50 rows and cursor). Keep
            # the prior IDLE state intact; record the error text so
            # a future "retry pagination" surface can show it; drop
            # the token so the broken sentinel goes away. The user
            # can hit ``r`` to retry the whole list if they want
            # pagination back.
            if self._owns_paging(pager, target_app_id):
                self._paging_failure_state, self._error_text = map_provider_error(exc)
                self._has_more_suppressed = True
            return False
        except Exception as exc:  # defensive
            # Non-ProviderError escape (botocore param-validation,
            # OSError from socket layer, programmer bug). Same
            # shield the four refresh paths got in round 33. Without
            # it the worker exception is silently swallowed by
            # Textual's run_worker and PgDn appears to do nothing
            # with zero diagnostic.
            if self._owns_paging(pager, target_app_id):
                self._error_text = redact_text(f"unexpected error: {exc}")
                report_unexpected_service_error(
                    self._hub, service="emr-serverless", operation="list_job_runs", error=exc
                )
                self._paging_failure_state = PaneState.ERROR
                self._has_more_suppressed = True
            return False
        finally:
            self._paging_identity = None
        return self._owns_paging(pager, target_app_id)

    def _owns_paging(
        self, pager: BoundedTokenPagedComposition[JobRunSummary, str], app_id: str
    ) -> bool:
        """Whether ``pager`` still holds the list of ``app_id``."""
        return self._pager is pager and self._application_id == app_id

    def has_active_runs(self) -> bool:
        """Used by the page-VM poller to choose between the active
        (60-s) and idle (~6-min) cadences. ``Active'' means any
        pre-terminal state —
        ``SUBMITTED`` / ``PENDING`` / ``SCHEDULED`` / ``QUEUED`` /
        ``RUNNING`` (the user expects rapid updates while these
        churn) and ``CANCELLING`` (the user just hit cancel; the
        state landing on ``CANCELLED`` is the signal they're
        waiting for)."""
        return any(run.state in _ACTIVE_STATES for run in self._items)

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
        self._clear_items()
        self._pager.dispose()

    # ── Internal ────────────────────────────────────────────────────────────

    def _new_pager(self) -> BoundedTokenPagedComposition[JobRunSummary, str]:
        return BoundedTokenPagedComposition(
            reject_token_cycles(
                self._fetch_page,
                message="EMR Serverless repeated a job-run continuation token",
            ),
            max_items=_MAX_JOB_RUN_ITEMS,
            pages_equal=self._pages_equal,
        )

    def _pages_equal(
        self,
        fresh: Sequence[JobRunSummary],
        current_prefix: Sequence[JobRunSummary],
    ) -> bool:
        if self._pager_refresh_existing_count != len(fresh):
            return False
        # A load_more cancelled after its page landed leaves the pager longer than
        # the rows. Equal pages keep the pager's runs with the first page's token,
        # so the next load_more would read that page again.
        if len(self._pager.items) != len(fresh):
            return False
        return list(fresh) == list(current_prefix)

    async def _fetch_page(self, token: str | None) -> tuple[tuple[JobRunSummary, ...], str | None]:
        target_app_id = self._application_id
        if target_app_id is None:
            return (), None
        runs, next_token = await self._client.list_job_runs_page(
            target_app_id,
            start_token=token,
            states=None,
        )
        if self._paging_identity is not None:
            app_id, expected_token = self._paging_identity
            if token is None and self._application_id != app_id:
                return tuple(self._pager.items), self._pager.current_token
            if token is not None and (self._application_id, self._pager.current_token) != (
                app_id,
                expected_token,
            ):
                return (), self._pager.current_token
        return tuple(runs), next_token

    def _new_row(self, summary: JobRunSummary) -> ComponentVMOf[JobRunSummary]:
        return (
            ComponentVMOf[JobRunSummary]
            .builder()
            .name(f"emr.job_run.{summary.job_run_id}")
            .model(summary)
            .services(self._hub, self._dispatcher)
            .build()
        )

    def _clear_items(self) -> None:
        reconcile_rows(self._inner, (), key=lambda run: run.job_run_id, create=self._new_row)
        self._reconciled_items = []
        self._pager.dispose()
        self._pager = self._new_pager()

    def _reconcile_rows(self) -> None:
        prior_selected_id = self.selected_id
        reconcile_rows(
            self._inner, self._items, key=lambda run: run.job_run_id, create=self._new_row
        )
        self._reconciled_items = self._items
        if prior_selected_id is not None and self.selected_id != prior_selected_id:
            self._notify("selected_id")

    def _notify(self, prop: str) -> None:
        self._publish(prop)

    def _set_state(self, state: PaneState) -> None:
        if self._state == state:
            return
        self._state = state
        self._notify("state")


__all__ = ["JobRunsVM"]
