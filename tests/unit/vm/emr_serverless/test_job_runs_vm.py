"""JobRunsVM tests — application-scoped, state-filtered, selection-aware."""

from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest
from vmx import NULL_DISPATCHER, ComponentVMOf, ConstructionStatus, Message, MessageHub

from aws_tui.demo.in_memory_emr import DEMO_NOW
from aws_tui.demo.in_memory_emr import InMemoryEmr as _InMemoryEmr
from aws_tui.domain.emr_serverless import JobRunState, JobRunSummary
from aws_tui.domain.filesystem import ProviderError, ProviderUnreachableError
from aws_tui.vm._component import IsolatedComponentVM
from aws_tui.vm.emr_serverless.job_runs_vm import _ACTIVE_STATES, JobRunsVM
from aws_tui.vm.file_manager.pane_vm import PaneState
from tests.helpers import record_properties


def _seed_runs(fake: _InMemoryEmr, app: str) -> None:
    fake.add_application(app_id=app, name="etl")
    fake.add_job_run(application_id=app, job_run_id="r1", state=JobRunState.SUCCESS)
    fake.add_job_run(application_id=app, job_run_id="r2", state=JobRunState.RUNNING)
    fake.add_job_run(application_id=app, job_run_id="r3", state=JobRunState.FAILED)
    fake.add_job_run(application_id=app, job_run_id="r4", state=JobRunState.CANCELLED)


def _make() -> tuple[JobRunsVM, _InMemoryEmr]:
    fake = _InMemoryEmr()
    hub: MessageHub[Message] = MessageHub()
    vm = JobRunsVM(client=fake, hub=hub, dispatcher=NULL_DISPATCHER)
    vm.construct()
    return vm, fake


@pytest.mark.asyncio
async def test_set_application_loads_runs() -> None:
    vm, fake = _make()
    _seed_runs(fake, "a1")
    vm.set_application("a1")
    await vm.refresh()
    assert vm.state is PaneState.IDLE
    assert {r.job_run_id for r in vm.runs} == {"r1", "r2", "r3", "r4"}


@pytest.mark.asyncio
async def test_job_runs_uses_vmx_token_pager() -> None:
    from vmx import TokenPagedComposition

    vm, _fake = _make()
    try:
        assert isinstance(vm._pager, TokenPagedComposition)
    finally:
        vm.dispose()


@pytest.mark.asyncio
async def test_state_filter_drops_runs_not_matching() -> None:
    vm, fake = _make()
    _seed_runs(fake, "a1")
    vm.set_application("a1")
    vm.set_state_filter(frozenset({JobRunState.SUCCESS, JobRunState.RUNNING}))
    await vm.refresh()
    assert {r.job_run_id for r in vm.runs} == {"r1", "r2"}


@pytest.mark.asyncio
async def test_toggle_state_filter_flips_membership() -> None:
    vm, fake = _make()
    _seed_runs(fake, "a1")
    vm.set_application("a1")
    await vm.refresh()
    vm.toggle_state_filter(JobRunState.FAILED)
    assert JobRunState.FAILED not in vm.state_filter
    vm.toggle_state_filter(JobRunState.FAILED)
    assert JobRunState.FAILED in vm.state_filter


@pytest.mark.asyncio
async def test_select_routes_change_notification() -> None:
    vm, fake = _make()
    _seed_runs(fake, "a1")
    vm.set_application("a1")
    await vm.refresh()
    notified: list[str] = []
    sub = vm.hub.messages.subscribe(
        on_next=lambda m: notified.append(getattr(m, "property_name", ""))
    )
    try:
        vm.select_by_id("r2")
        assert vm.selected_id == "r2"
        assert "selected_id" in notified
    finally:
        sub.dispose()


@pytest.mark.asyncio
async def test_selection_survives_a_refresh_that_changes_the_list() -> None:
    """Polling with a new run keeps the user's row, detail and logs selection."""
    vm, fake = _make()
    _seed_runs(fake, "a1")
    vm.set_application("a1")
    await vm.refresh()

    try:
        vm.select_by_id("r1")
        first_inner = vm._inner.current
        assert first_inner is not None
        fake.add_job_run(
            application_id="a1", job_run_id="r5", state=JobRunState.RUNNING, created_at=DEMO_NOW
        )
        await vm.refresh()

        assert vm.runs[0].job_run_id == "r5"
        assert vm._inner.current is first_inner
        assert vm.selected_id == "r1", "poll silently moved the user's selection"
    finally:
        vm.dispose()


@pytest.mark.asyncio
async def test_refresh_add_remove_emits_one_reset() -> None:
    vm, fake = _make()
    _seed_runs(fake, "a1")
    vm.set_application("a1")
    await vm.refresh()
    vm.select_by_id("r1")
    survivor, removed, *_ = vm._inner
    events: list[str] = []
    sub = vm._inner.on_collection_changed.subscribe(lambda event: events.append(event.action))
    try:
        fake._runs["a1"].pop("r2")
        added = fake.add_job_run(application_id="a1", job_run_id="r5")
        await vm.refresh()

        assert [run.job_run_id for run in vm.runs] == ["r1", "r3", "r4", "r5"]
        assert removed.status is ConstructionStatus.DISPOSED
        assert events == ["reset"]
        assert vm._inner[0] is survivor
        assert vm._inner.current is survivor
        assert vm._inner[3].model == added
        assert vm._inner[3].status is ConstructionStatus.CONSTRUCTED

        events.clear()
        await vm.refresh()
        assert events == []
    finally:
        sub.dispose()
        vm.dispose()


@pytest.mark.asyncio
async def test_run_model_change_emits_no_collection_event() -> None:
    vm, fake = _make()
    _seed_runs(fake, "a1")
    vm.set_application("a1")
    await vm.refresh()
    vm.select_by_id("r2")
    selected = vm._inner.current
    assert selected is not None
    events: list[str] = []
    sub = vm._inner.on_collection_changed.subscribe(lambda event: events.append(event.action))
    try:
        fake._set_run_state("a1", "r2", JobRunState.SUCCESS, advance_seconds=1)
        await vm.refresh()

        assert vm.runs[1].state is JobRunState.SUCCESS
        assert vm.selected_summary == vm.runs[1]
        assert vm._inner.current is selected
        assert events == []
    finally:
        sub.dispose()
        vm.dispose()


@pytest.mark.asyncio
async def test_unchanged_poll_builds_no_row(monkeypatch: pytest.MonkeyPatch) -> None:
    vm, fake = _make()
    _seed_runs(fake, "a1")
    vm.set_application("a1")
    await vm.refresh()
    assert len(vm._inner) == len(vm.runs) == 4
    calls = 0
    original = vm._new_row

    def count_creation(summary: JobRunSummary) -> ComponentVMOf[JobRunSummary]:
        nonlocal calls
        calls += 1
        return original(summary)

    monkeypatch.setattr(vm, "_new_row", count_creation)
    try:
        await vm.refresh()

        assert calls == 0
    finally:
        vm.dispose()


@pytest.mark.asyncio
async def test_set_application_with_none_clears_list() -> None:
    vm, fake = _make()
    _seed_runs(fake, "a1")
    vm.set_application("a1")
    await vm.refresh()
    vm.set_application(None)
    assert vm.runs == ()
    assert vm.selected_id is None
    assert vm.state is PaneState.EMPTY


# ── has_active_runs() — used by EmrServerlessPage's cadence-decay poller ────


@pytest.mark.parametrize(
    "active_state",
    sorted(_ACTIVE_STATES, key=lambda s: s.value),
)
async def test_has_active_runs_true_for_each_active_state(
    active_state: JobRunState,
) -> None:
    """``has_active_runs()`` reports True if ANY cached run is in a
    pre-terminal state — the page-VM poller uses this to switch
    between the 10-s and 60-s cadence (see ``_ACTIVE_STATES`` in
    ``job_runs_vm.py``). One run in the given pre-terminal state is
    sufficient to count as active.

    Pass-2 L-2 (test-review): the parametrize iterates the imported
    ``_ACTIVE_STATES`` frozenset so a new pre-terminal state added
    upstream (e.g. a future ``PROVISIONING``) is automatically
    exercised without a parallel edit here."""
    vm, fake = _make()
    fake.add_application(app_id="a1", name="etl")
    fake.add_job_run(application_id="a1", job_run_id="r1", state=active_state)
    vm.set_application("a1")
    await vm.refresh()
    assert vm.has_active_runs() is True


@pytest.mark.parametrize(
    "terminal_state",
    [JobRunState.SUCCESS, JobRunState.FAILED, JobRunState.CANCELLED],
)
async def test_has_active_runs_false_when_only_terminal_runs(
    terminal_state: JobRunState,
) -> None:
    """If every cached run is terminal, the poller may safely back
    off to the 60-s cadence — ``has_active_runs()`` returns False."""
    vm, fake = _make()
    fake.add_application(app_id="a1", name="etl")
    fake.add_job_run(application_id="a1", job_run_id="r1", state=terminal_state)
    vm.set_application("a1")
    await vm.refresh()
    assert vm.has_active_runs() is False


async def test_has_active_runs_false_when_cache_empty() -> None:
    """No cached runs at all → no active runs."""
    vm, _fake = _make()
    assert vm.has_active_runs() is False


async def test_has_active_runs_uses_unfiltered_cache_not_state_filter() -> None:
    """The cadence decision must reflect what's ACTUALLY happening at
    the provider, not what the UI is currently filtering down to —
    otherwise filtering RUNNING out of the chip row would make the
    poller back off and the user would miss state transitions on the
    runs they explicitly de-selected from view."""
    vm, fake = _make()
    fake.add_application(app_id="a1", name="etl")
    fake.add_job_run(application_id="a1", job_run_id="r1", state=JobRunState.RUNNING)
    vm.set_application("a1")
    await vm.refresh()
    # Filter RUNNING out of view; the cache still holds an active run.
    vm.set_state_filter(frozenset({JobRunState.SUCCESS}))
    assert vm.runs == ()  # filtered out of the public list
    assert vm.has_active_runs() is True  # but the cache still says active


# ── Pagination (load_more / has_more) ─────────────────────────────────────────


@pytest.mark.asyncio
async def test_refresh_starts_at_first_page_has_more_when_more_available() -> None:
    """Refresh fetches ONE page. ``has_more`` reflects the server's
    next-token; pinned so the pane's "Load more" sentinel stays
    in lockstep with the VM's paging state."""
    vm, fake = _make()
    fake.add_application(app_id="a1", name="etl")
    fake.page_size = 2  # force multi-page over 4 runs
    fake.add_job_run(application_id="a1", job_run_id="r1", state=JobRunState.SUCCESS)
    fake.add_job_run(application_id="a1", job_run_id="r2", state=JobRunState.RUNNING)
    fake.add_job_run(application_id="a1", job_run_id="r3", state=JobRunState.FAILED)
    fake.add_job_run(application_id="a1", job_run_id="r4", state=JobRunState.CANCELLED)
    vm.set_application("a1")
    await vm.refresh()
    assert vm.has_more is True
    assert len(vm.runs) == 2  # first page only


@pytest.mark.asyncio
async def test_load_more_appends_next_page_then_clears_has_more() -> None:
    vm, fake = _make()
    fake.add_application(app_id="a1", name="etl")
    fake.page_size = 2
    fake.add_job_run(application_id="a1", job_run_id="r1", state=JobRunState.SUCCESS)
    fake.add_job_run(application_id="a1", job_run_id="r2", state=JobRunState.RUNNING)
    fake.add_job_run(application_id="a1", job_run_id="r3", state=JobRunState.FAILED)
    vm.set_application("a1")
    await vm.refresh()
    assert vm.has_more is True
    assert len(vm.runs) == 2
    await vm.load_more()
    # Second page appends — full list now visible.
    assert {r.job_run_id for r in vm.runs} == {"r1", "r2", "r3"}
    # Third call drains the token to None.
    assert vm.has_more is False


@pytest.mark.asyncio
async def test_load_more_keeps_current_and_emits_one_reset() -> None:
    vm, fake = _make()
    _seed_runs(fake, "a1")
    fake.page_size = 2
    vm.set_application("a1")
    await vm.refresh()
    vm.select_by_id("r2")
    first, second = vm._inner
    events: list[str] = []
    sub = vm._inner.on_collection_changed.subscribe(lambda event: events.append(event.action))
    try:
        await vm.load_more()

        assert [run.job_run_id for run in vm.runs] == ["r1", "r2", "r3", "r4"]
        assert vm._inner[0] is first
        assert vm._inner[1] is second
        assert vm._inner.current is second
        assert events == ["reset"]
    finally:
        sub.dispose()
        vm.dispose()


@pytest.mark.asyncio
async def test_load_more_keeps_first_row_for_duplicate_run_id() -> None:
    vm, fake = _make()
    _seed_runs(fake, "a1")
    fake.page_size = 2
    vm.set_application("a1")
    await vm.refresh()
    vm.select_by_id("r2")
    boundary_row = vm._inner[1]
    first_model = boundary_row.model
    try:
        fake.add_job_run(
            application_id="a1", job_run_id="r5", created_at=DEMO_NOW + timedelta(seconds=1)
        )
        fake._set_run_state("a1", "r2", JobRunState.SUCCESS, advance_seconds=1)
        await vm.load_more()

        assert [run.job_run_id for run in vm.runs] == ["r1", "r2", "r2", "r3"]
        assert vm.runs[1] == first_model
        assert vm.runs[2].state is JobRunState.SUCCESS
        assert [row.model.job_run_id for row in vm._inner] == ["r1", "r2", "r3"]
        assert vm._inner[1] is boundary_row
        assert vm._inner.current is boundary_row
        assert boundary_row.model is first_model
    finally:
        vm.dispose()


@pytest.mark.asyncio
async def test_load_more_stops_at_explicit_item_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from aws_tui.vm.emr_serverless import job_runs_vm

    monkeypatch.setattr(job_runs_vm, "_MAX_JOB_RUN_ITEMS", 2, raising=False)
    vm, fake = _make()
    fake.add_application(app_id="a1", name="etl")
    fake.page_size = 1
    for index in range(3):
        fake.add_job_run(
            application_id="a1",
            job_run_id=f"r{index}",
            state=JobRunState.SUCCESS,
        )
    vm.set_application("a1")
    await vm.refresh()

    await vm.load_more()

    assert len(vm.runs) == 2
    assert not vm.has_more
    assert vm.limit_reached
    assert vm.state is PaneState.IDLE


@pytest.mark.asyncio
async def test_load_more_is_noop_when_no_more_pages() -> None:
    """Defensive: the pane keeps the PgDn binding even on
    fully-drained lists; calling load_more then must NOT re-fetch
    or alter state."""
    vm, fake = _make()
    fake.add_application(app_id="a1", name="etl")
    fake.page_size = 100
    fake.add_job_run(application_id="a1", job_run_id="r1", state=JobRunState.SUCCESS)
    vm.set_application("a1")
    await vm.refresh()
    assert vm.has_more is False
    before_calls = list(fake.calls)
    await vm.load_more()
    assert fake.calls == before_calls  # no new client call
    assert vm.has_more is False


@pytest.mark.asyncio
async def test_set_application_resets_paging_state() -> None:
    vm, fake = _make()
    fake.add_application(app_id="a1", name="etl")
    fake.add_application(app_id="a2", name="other")
    fake.page_size = 1
    fake.add_job_run(application_id="a1", job_run_id="r1", state=JobRunState.SUCCESS)
    fake.add_job_run(application_id="a1", job_run_id="r2", state=JobRunState.RUNNING)
    vm.set_application("a1")
    await vm.refresh()
    assert vm.has_more is True
    # Switch apps — paging state must reset; otherwise the new app
    # inherits an old next_token and load_more crashes / mis-fetches.
    vm.set_application("a2")
    assert vm.has_more is False
    assert vm.runs == ()


@pytest.mark.asyncio
async def test_set_application_replaces_pager_instead_of_mutating_private_storage() -> None:
    vm, fake = _make()
    fake.add_application(app_id="a1", name="etl")
    fake.add_application(app_id="a2", name="other")
    fake.page_size = 1
    fake.add_job_run(application_id="a1", job_run_id="r1", state=JobRunState.SUCCESS)
    fake.add_job_run(application_id="a1", job_run_id="r2", state=JobRunState.RUNNING)
    vm.set_application("a1")
    await vm.refresh()
    old_pager = vm._pager

    vm.set_application("a2")

    assert vm._pager is not old_pager
    assert vm.has_more is False
    assert vm.runs == ()


@pytest.mark.asyncio
async def test_load_more_error_suppresses_has_more_without_mutating_pager_token() -> None:
    class _PagingErrorClient(_InMemoryEmr):
        async def list_job_runs_page(self, *args: object, **kwargs: object) -> object:
            if kwargs.get("start_token") is not None:
                raise ProviderError("next page failed")
            return await super().list_job_runs_page(*args, **kwargs)  # type: ignore[arg-type]

    fake = _PagingErrorClient()
    hub: MessageHub[Message] = MessageHub()
    vm = JobRunsVM(client=fake, hub=hub, dispatcher=NULL_DISPATCHER)
    vm.construct()
    fake.add_application(app_id="a1", name="etl")
    fake.page_size = 1
    fake.add_job_run(application_id="a1", job_run_id="r1", state=JobRunState.SUCCESS)
    fake.add_job_run(application_id="a1", job_run_id="r2", state=JobRunState.RUNNING)
    vm.set_application("a1")
    await vm.refresh()
    token_before = vm._pager.current_token
    assert token_before is not None

    await vm.load_more()

    assert vm._pager.current_token == token_before
    assert vm.has_more is False
    assert vm.error_text == "next page failed"


@pytest.mark.asyncio
async def test_load_more_failure_kind_is_kept_until_the_next_refresh() -> None:
    """Credential recovery reads the failure kind; the pane state stays IDLE."""

    class _PagingErrorClient(_InMemoryEmr):
        fail_pages = True

        async def list_job_runs_page(self, *args: object, **kwargs: object) -> object:
            if self.fail_pages and kwargs.get("start_token") is not None:
                raise ProviderUnreachableError("next page unreachable")
            return await super().list_job_runs_page(*args, **kwargs)  # type: ignore[arg-type]

    fake = _PagingErrorClient()
    vm = JobRunsVM(client=fake, hub=MessageHub(), dispatcher=NULL_DISPATCHER)
    vm.construct()
    fake.add_application(app_id="a1", name="etl")
    fake.page_size = 1
    fake.add_job_run(application_id="a1", job_run_id="r1", state=JobRunState.SUCCESS)
    fake.add_job_run(application_id="a1", job_run_id="r2", state=JobRunState.RUNNING)
    vm.set_application("a1")
    await vm.refresh()
    assert vm.paging_failure_state is None

    await vm.load_more()

    assert vm.state is PaneState.IDLE
    assert vm.paging_failure_state is PaneState.UNREACHABLE

    await vm.refresh()

    assert vm.paging_failure_state is None
    await vm.load_more()
    fake.fail_pages = False
    vm.set_application(None)

    assert vm.paging_failure_state is None


@pytest.mark.asyncio
async def test_load_more_rejects_repeated_continuation_token() -> None:
    class _RepeatingTokenClient(_InMemoryEmr):
        async def list_job_runs_page(self, *args: object, **kwargs: object) -> object:
            page, token = await super().list_job_runs_page(*args, **kwargs)  # type: ignore[arg-type]
            start_token = kwargs.get("start_token")
            return page, start_token if start_token is not None else token

    fake = _RepeatingTokenClient()
    hub: MessageHub[Message] = MessageHub()
    vm = JobRunsVM(client=fake, hub=hub, dispatcher=NULL_DISPATCHER)
    vm.construct()
    fake.add_application(app_id="a1", name="etl")
    fake.page_size = 1
    fake.add_job_run(application_id="a1", job_run_id="r1", state=JobRunState.SUCCESS)
    fake.add_job_run(application_id="a1", job_run_id="r2", state=JobRunState.RUNNING)
    vm.set_application("a1")
    await vm.refresh()

    await vm.load_more()

    assert vm.has_more is False
    assert vm.error_text == "EMR Serverless repeated a job-run continuation token"


@pytest.mark.asyncio
async def test_load_more_rejects_multi_token_cycle_before_mutation() -> None:
    class _CyclicTokenClient(_InMemoryEmr):
        async def list_job_runs_page(self, *args: object, **kwargs: object) -> object:
            page, _token = await super().list_job_runs_page(  # type: ignore[arg-type]
                *args,
                **{**kwargs, "start_token": None},
            )
            lineage = {None: "A", "A": "B", "B": "A"}
            return page, lineage[kwargs.get("start_token")]

    fake = _CyclicTokenClient()
    hub: MessageHub[Message] = MessageHub()
    vm = JobRunsVM(client=fake, hub=hub, dispatcher=NULL_DISPATCHER)
    vm.construct()
    fake.add_application(app_id="a1", name="etl")
    fake.add_job_run(application_id="a1", job_run_id="r1", state=JobRunState.SUCCESS)
    vm.set_application("a1")
    await vm.refresh()
    await vm.load_more()
    before = vm.runs

    await vm.load_more()

    assert vm.runs == before
    assert vm.error_text == "EMR Serverless repeated a job-run continuation token"
    vm.dispose()


# -------------------- Phase 2: composite-backed selection (§4.2.1) --------------------


@pytest.mark.asyncio
async def test_selected_id_derives_from_composite_current() -> None:
    """selected_id is derived from ``_inner.current.model.job_run_id``;
    no hand-rolled ``_selected_id`` field exists after Phase 2."""
    vm, fake = _make()
    _seed_runs(fake, "a1")
    vm.set_application("a1")
    await vm.refresh()
    assert not hasattr(vm, "_selected_id"), (
        "JobRunsVM must not have a hand-rolled _selected_id field; "
        "selection lives in CompositeVM.current after Phase 2."
    )
    vm.select_by_id("r2")
    assert vm.selected_id == "r2"
    assert vm._inner.current is not None
    assert vm._inner.current.model.job_run_id == "r2"


@pytest.mark.asyncio
async def test_select_unknown_run_id_is_noop() -> None:
    vm, fake = _make()
    _seed_runs(fake, "a1")
    vm.set_application("a1")
    await vm.refresh()
    vm.select_by_id("r1")
    vm.select_by_id("does-not-exist")
    # Selection unchanged.
    assert vm.selected_id == "r1"


@pytest.mark.asyncio
async def test_reselecting_same_run_id_is_idempotent() -> None:
    """Re-selecting fires no ``selected_id`` PropertyChanged. Pins
    the §9.bis.9 PR #99(b) acceptance: no spurious notifications for
    a no-op cursor move."""
    vm, fake = _make()
    _seed_runs(fake, "a1")
    vm.set_application("a1")
    await vm.refresh()
    vm.select_by_id("r2")
    notified: list[str] = []
    sub = vm.hub.messages.subscribe(
        on_next=lambda m: notified.append(getattr(m, "property_name", ""))
    )
    try:
        vm.select_by_id("r2")
        assert "selected_id" not in notified
    finally:
        sub.dispose()


@pytest.mark.asyncio
async def test_refresh_restores_selection_when_run_id_still_present() -> None:
    """If the prior selection's id is still in the new page, the
    cursor restores to it across refresh — keeps View bindings stable
    across polls."""
    vm, fake = _make()
    _seed_runs(fake, "a1")
    vm.set_application("a1")
    await vm.refresh()
    vm.select_by_id("r2")
    await vm.refresh()
    # selected_id preserved across refresh.
    assert vm.selected_id == "r2"


@pytest.mark.asyncio
async def test_refresh_clears_selection_when_run_id_vanished() -> None:
    """If the prior selection is gone after refresh, cursor goes to
    None and the VM emits ``selected_id``."""
    vm, fake = _make()
    fake.add_application(app_id="a1", name="etl")
    fake.add_job_run(application_id="a1", job_run_id="r1", state=JobRunState.SUCCESS)
    fake.add_job_run(application_id="a1", job_run_id="r2", state=JobRunState.RUNNING)
    vm.set_application("a1")
    await vm.refresh()
    vm.select_by_id("r1")
    # Remove r1 from the fake (the fake's _runs is dict[app_id, dict[run_id, ...]]).
    fake._runs["a1"].pop("r1", None)  # type: ignore[attr-defined]
    notified: list[str] = []
    sub = vm.on_property_changed.subscribe(notified.append)
    try:
        await vm.refresh()
        assert vm.selected_id is None
        assert vm._inner.current is None
        assert [name for name in notified if name in {"runs", "selected_id"}] == [
            "selected_id",
            "runs",
        ]
    finally:
        sub.dispose()
        vm.dispose()


@pytest.mark.asyncio
async def test_composite_on_collection_changed_fires_on_refresh() -> None:
    """First refresh emits a collection event as it populates the composite."""
    vm, fake = _make()
    _seed_runs(fake, "a1")
    vm.set_application("a1")
    events: list[object] = []
    sub = vm._inner.on_collection_changed.subscribe(on_next=events.append)
    try:
        await vm.refresh()
        # Initial population publishes a single batched reset.
        assert len(events) > 0
    finally:
        sub.dispose()


@pytest.mark.asyncio
async def test_has_active_runs_tracks_refreshed_pages() -> None:
    """Active-run detection reflects the refreshed summaries in the pager."""
    vm, fake = _make()
    fake.add_application(app_id="a1", name="etl")
    fake.add_job_run(application_id="a1", job_run_id="r1", state=JobRunState.RUNNING)
    vm.set_application("a1")
    await vm.refresh()
    assert vm.has_active_runs() is True
    # Re-fetch with only terminal runs.
    fake._runs["a1"] = {}  # type: ignore[attr-defined]
    fake.add_job_run(application_id="a1", job_run_id="r2", state=JobRunState.SUCCESS)
    await vm.refresh()
    assert vm.has_active_runs() is False


@pytest.mark.asyncio
async def test_state_filter_does_not_lose_selection_on_filter_change() -> None:
    """Filter-text changes are projections; they must NOT clear the
    composite cursor. (Selection-clear-on-vanish only happens when
    the cache is rebuilt — refresh / set_application.)"""
    vm, fake = _make()
    _seed_runs(fake, "a1")
    vm.set_application("a1")
    await vm.refresh()
    vm.select_by_id("r1")  # SUCCESS
    # Narrow filter to exclude SUCCESS — cursor's identity unchanged.
    vm.set_state_filter(frozenset({JobRunState.RUNNING}))
    # selected_id is still "r1" (it's a property on the composite, not
    # on the filtered view).
    assert vm.selected_id == "r1"


@pytest.mark.asyncio
async def test_dispose_cleans_up_items() -> None:
    vm, fake = _make()
    _seed_runs(fake, "a1")
    vm.set_application("a1")
    await vm.refresh()
    assert len(vm._items) == 4  # type: ignore[attr-defined]
    vm.dispose()
    assert vm._items == []  # type: ignore[attr-defined]


# -------------------- Phase 2 dedup-on-set parity (§9.bis.9 Q-A) --------------------


@pytest.mark.asyncio
async def test_refresh_is_no_op_when_page_is_unchanged() -> None:
    """Dedup-on-set: a refresh that returns the SAME first page must
    NOT fire `runs`/`selected_id`/`on_collection_changed` events.
    Mirrors ApplicationsVM's PR #100(b) guard."""
    vm, fake = _make()
    _seed_runs(fake, "a1")
    vm.set_application("a1")
    await vm.refresh()
    notified: list[str] = []
    sub = vm.on_property_changed.subscribe(on_next=notified.append)
    composite_events: list[object] = []
    sub2 = vm._inner.on_collection_changed.subscribe(  # type: ignore[attr-defined]
        on_next=composite_events.append
    )
    try:
        await vm.refresh()  # same page
        # State LOADING→IDLE transitions still fire — that's fine; the
        # data-shape signal "runs" must NOT.
        assert "runs" not in notified, (
            "JobRunsVM did not absorb the no-change refresh — Phase 2 dedup parity regression"
        )
        assert "selected_id" not in notified
        assert composite_events == []
    finally:
        sub.dispose()
        sub2.dispose()


# -------------------- PR #103 retirement: per-VM Observable --------------------


@pytest.mark.asyncio
async def test_on_property_changed_fires_per_vm_instance() -> None:
    """Round-3 / PR #103 retirement path: the per-VM Observable
    fires scoped to THIS VM only."""
    vm, fake = _make()
    _seed_runs(fake, "a1")
    vm.set_application("a1")
    with record_properties(vm) as events:
        await vm.refresh()
        assert "state" in events
        assert "runs" in events


@pytest.mark.asyncio
async def test_on_property_changed_isolates_cross_vm_state_events() -> None:
    """The §9.bis.9 PR #103 acceptance criterion: constructing two
    JobRunsVMs on the same hub and triggering `state` on one must
    NOT fire events on the other VM's Observable. Structural —
    enforced by per-VM Subject identity, NOT by sender_object
    filtering."""
    vm1, _ = _make()
    fake2 = _InMemoryEmr()
    fake2.add_application(app_id="b1", name="other")
    hub: MessageHub[Message] = vm1.hub
    vm2 = JobRunsVM(client=fake2, hub=hub, dispatcher=NULL_DISPATCHER)
    vm2.construct()
    events_on_vm1: list[str] = []
    sub = vm1.on_property_changed.subscribe(on_next=events_on_vm1.append)
    try:
        vm2.set_application("b1")
        await vm2.refresh()
        # vm1 should not see any of vm2's events.
        assert events_on_vm1 == []
    finally:
        sub.dispose()
        vm2.dispose()


@pytest.mark.asyncio
async def test_selection_made_during_poll_survives_changed_rows(monkeypatch):
    vm, fake = _make()
    _seed_runs(fake, "a1")
    vm.set_application("a1")
    await vm.refresh()
    vm.select_by_id("r1")
    entered = asyncio.Event()
    release = asyncio.Event()
    original_list = fake.list_job_runs_page

    async def blocked_list(*args, **kwargs):
        entered.set()
        await release.wait()
        return await original_list(*args, **kwargs)

    monkeypatch.setattr(fake, "list_job_runs_page", blocked_list)
    poll = asyncio.create_task(vm.refresh())
    await entered.wait()
    vm.select_by_id("r2")
    fake.add_job_run(application_id="a1", job_run_id="r5", state=JobRunState.SUCCESS)
    release.set()
    await poll
    assert vm.selected_id == "r2"
    assert any(run.job_run_id == "r5" for run in vm.runs)
    vm.dispose()


@pytest.mark.asyncio
async def test_expected_application_is_checked_after_refresh_lock_admission():
    vm, fake = _make()
    _seed_runs(fake, "a1")
    _seed_runs(fake, "b1")
    vm.set_application("a1")
    await vm._paging_lock.acquire()
    task = None
    try:

        async def refresh_original():
            await vm.refresh(expected_application_id="a1")

        task = asyncio.create_task(refresh_original())
        await asyncio.sleep(0)
        vm.set_application("b1")
        before = list(fake.calls)
        vm._paging_lock.release()
        await task
        assert fake.calls == before
        assert vm.application_id == "b1"
        assert vm.runs == ()
    finally:
        if vm._paging_lock.locked():
            vm._paging_lock.release()
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)
        vm.dispose()
        fake.dispose()


@pytest.mark.asyncio
async def test_job_runs_vm_isolated_component_publishes_and_completes() -> None:
    vm, fake = _make()
    assert isinstance(vm, IsolatedComponentVM)
    _seed_runs(fake, "a1")
    names: list[str] = []
    completed: list[bool] = []
    vm.on_property_changed.subscribe(names.append, on_completed=lambda: completed.append(True))
    vm.set_application("a1")
    await vm.refresh()
    assert "runs" in names
    vm.dispose()
    assert vm.status is ConstructionStatus.DISPOSED
    assert completed == [True]


@pytest.mark.asyncio
async def test_poll_keeps_pages_loaded_with_load_more_and_their_selection() -> None:
    """Each poll cut the list back to its first page and cleared a selection beyond it."""
    vm, fake = _make()
    fake.add_application(app_id="a1", name="etl")
    fake.page_size = 2
    for index in range(5):
        fake.add_job_run(application_id="a1", job_run_id=f"r{index}", state=JobRunState.RUNNING)
    vm.set_application("a1")
    await vm.refresh()
    await vm.load_more()
    await vm.load_more()
    loaded = [run.job_run_id for run in vm.runs]
    assert len(loaded) == 5
    vm.select_by_id(loaded[-1])
    selected_row = vm._inner.current
    try:
        fake.add_job_run(
            application_id="a1",
            job_run_id="r-new",
            state=JobRunState.RUNNING,
            created_at=DEMO_NOW + timedelta(seconds=1),
        )
        with record_properties(vm) as events:
            await vm.refresh()

        assert [run.job_run_id for run in vm.runs] == ["r-new", *loaded]
        assert vm.selected_id == loaded[-1]
        assert vm._inner.current is selected_row
        assert "selected_id" not in events
        assert vm.state is PaneState.IDLE
        assert vm.has_more is False
    finally:
        vm.dispose()


@pytest.mark.asyncio
async def test_poll_cancelled_during_its_page_reread_keeps_the_pages_for_the_next_poll(
    monkeypatch,
) -> None:
    """A poll cancelled while it re-read the loaded pages left the next poll one page.

    The next poll then cut the list to the pages it read and dropped a selection
    beyond them.
    """
    vm, fake = _make()
    fake.add_application(app_id="a1", name="etl")
    fake.page_size = 2
    for index in range(6):
        fake.add_job_run(application_id="a1", job_run_id=f"r{index}", state=JobRunState.RUNNING)
    vm.set_application("a1")
    await vm.refresh()
    await vm.load_more()
    await vm.load_more()
    loaded = [run.job_run_id for run in vm.runs]
    assert len(loaded) == 6
    vm.select_by_id(loaded[-1])
    selected_row = vm._inner.current
    entered = asyncio.Event()
    blocking = True
    original_list = fake.list_job_runs_page

    async def blocked_later_page(*args, **kwargs):
        if blocking and kwargs.get("start_token") is not None:
            entered.set()
            await asyncio.Event().wait()
        return await original_list(*args, **kwargs)

    monkeypatch.setattr(fake, "list_job_runs_page", blocked_later_page)
    cancelled = asyncio.create_task(vm.refresh())
    try:
        await asyncio.wait_for(entered.wait(), 5)
        cancelled.cancel()
        await asyncio.gather(cancelled, return_exceptions=True)
        blocking = False

        with record_properties(vm) as events:
            await vm.refresh()

        assert [run.job_run_id for run in vm.runs] == loaded
        assert vm.selected_id == loaded[-1]
        assert vm._inner.current is selected_row
        assert "selected_id" not in events
        assert vm.state is PaneState.IDLE
    finally:
        cancelled.cancel()
        await asyncio.gather(cancelled, return_exceptions=True)
        vm.dispose()


@pytest.mark.asyncio
async def test_load_more_cancelled_after_its_page_landed_is_not_read_twice(monkeypatch) -> None:
    """A load_more cancelled after the pager appended its page left the pager ahead of the rows.

    The next poll kept that page with the first page's token, so the next
    load_more read the second page again and listed its runs twice.
    """
    vm, fake = _make()
    fake.add_application(app_id="a1", name="etl")
    fake.page_size = 2
    for index in range(6):
        fake.add_job_run(application_id="a1", job_run_id=f"r{index}", state=JobRunState.SUCCESS)
    vm.set_application("a1")
    await vm.refresh()
    first_page = [run.job_run_id for run in vm.runs]
    original_list = fake.list_job_runs_page
    armed = True
    task: asyncio.Task[None] | None = None

    async def cancel_after_the_page(*args, **kwargs):
        nonlocal armed
        result = await original_list(*args, **kwargs)
        if armed and kwargs.get("start_token") is not None:
            armed = False
            # The page lands in the pager; the caller is cancelled before it
            # reconciles the rows.
            assert task is not None
            asyncio.get_running_loop().call_soon(task.cancel)
        return result

    monkeypatch.setattr(fake, "list_job_runs_page", cancel_after_the_page)
    task = asyncio.create_task(vm.load_more())
    try:
        await asyncio.gather(task, return_exceptions=True)
        assert task.cancelled()
        assert [run.job_run_id for run in vm._reconciled_items] == first_page
        assert len(vm._pager.items) > len(first_page)

        await vm.refresh()
        await vm.load_more()
        await vm.load_more()

        assert [run.job_run_id for run in vm.runs] == [f"r{index}" for index in range(6)]
        assert vm.has_more is False
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        vm.dispose()


@pytest.mark.asyncio
async def test_poll_reads_at_most_one_page_past_the_loaded_list_for_a_lost_selection() -> None:
    """A selection that new runs pushed far down must not make every poll page the whole list.

    The poll keeps the pages that were loaded and looks one page further for the
    selected run; past that, the selection is dropped, as before the poll kept pages.
    """
    vm, fake = _make()
    fake.add_application(app_id="a1", name="etl")
    fake.page_size = 2
    for index in range(2):
        fake.add_job_run(application_id="a1", job_run_id=f"r{index}", state=JobRunState.RUNNING)
    vm.set_application("a1")
    await vm.refresh()
    vm.select_by_id([run.job_run_id for run in vm.runs][-1])
    try:
        for index in range(8):
            fake.add_job_run(
                application_id="a1",
                job_run_id=f"new{index}",
                state=JobRunState.RUNNING,
                created_at=DEMO_NOW + timedelta(seconds=index + 1),
            )
        before = sum(1 for name, _ in fake.calls if name == "list_job_runs_page")

        await vm.refresh()

        pages = sum(1 for name, _ in fake.calls if name == "list_job_runs_page") - before
        assert pages == 2
        assert vm.selected_id is None
        assert len(vm.runs) == 4
        assert vm.state is PaneState.IDLE
    finally:
        vm.dispose()


@pytest.mark.asyncio
async def test_superseded_load_more_page_does_not_publish_into_the_new_list(monkeypatch) -> None:
    """An application switch and back during a page read left the stale read to publish rows."""
    vm, fake = _make()
    fake.add_application(app_id="a1", name="etl")
    fake.add_application(app_id="b1", name="other")
    fake.page_size = 1
    fake.add_job_run(application_id="a1", job_run_id="r1", state=JobRunState.SUCCESS)
    fake.add_job_run(application_id="a1", job_run_id="r2", state=JobRunState.SUCCESS)
    vm.set_application("a1")
    await vm.refresh()
    entered, release = asyncio.Event(), asyncio.Event()
    original_list = fake.list_job_runs_page

    async def blocked_list(*args, **kwargs):
        entered.set()
        await release.wait()
        return await original_list(*args, **kwargs)

    monkeypatch.setattr(fake, "list_job_runs_page", blocked_list)
    paging = asyncio.create_task(vm.load_more())
    try:
        await entered.wait()
        vm.set_application("b1")
        vm.set_application("a1")
        with record_properties(vm) as events:
            release.set()
            await paging

        assert events == []
        assert vm.runs == ()
        assert vm.state is PaneState.LOADING
    finally:
        release.set()
        await asyncio.gather(paging, return_exceptions=True)
        vm.dispose()
