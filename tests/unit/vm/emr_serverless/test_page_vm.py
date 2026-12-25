"""EmrServerlessPageVM tests — orchestration of three child VMs."""

from __future__ import annotations

import asyncio
from dataclasses import replace

import pytest
from vmx import NULL_DISPATCHER, ConstructionStatus, Message, MessageHub

from aws_tui.demo.in_memory_emr import InMemoryEmr as _InMemoryEmr
from aws_tui.domain.emr_serverless import (
    EMR_BOTO_CONFIG,
    ApplicationState,
    ApplicationSummary,
    JobRunState,
    JobRunSummary,
)
from aws_tui.domain.filesystem import (
    AuthRequiredError,
    PermissionDeniedError,
    ProviderError,
    ProviderUnreachableError,
)
from aws_tui.infra.connection_resolver import Connection
from aws_tui.services.emr_serverless.service import EmrServerlessService
from aws_tui.vm._component import IsolatedComponentVM
from aws_tui.vm.emr_serverless.job_run_logs_vm import LogsState
from aws_tui.vm.emr_serverless.page_vm import EmrCredentialRecoverySnapshot, EmrServerlessPageVM
from aws_tui.vm.file_manager.pane_vm import PaneState
from aws_tui.vm.service_source_vm import SelectionScope, ServiceSelectionStore
from tests.helpers import EVENT_TIMEOUT_SECONDS


def _make(
    *,
    fake: _InMemoryEmr | None = None,
    selection_store: ServiceSelectionStore | None = None,
) -> tuple[EmrServerlessPageVM, _InMemoryEmr]:
    fake = fake or _InMemoryEmr()
    hub: MessageHub[Message] = MessageHub()
    page = EmrServerlessPageVM(
        client=fake,
        logs_client=fake.make_logs_client(),
        hub=hub,
        dispatcher=NULL_DISPATCHER,
        connection=Connection(
            name="dev", kind="aws", region="us-east-1", source="config", profile="dev"
        ),
        selection_store=selection_store,
    )
    page.construct()
    return page, fake


@pytest.mark.asyncio
async def test_credential_recovery_refreshes_focused_read_without_submission() -> None:
    page, fake = _make()
    fake.add_application(app_id="a1", name="etl")
    await page.setup()
    fake.calls.clear()

    state = await page.refresh_for_credential_recovery("applications")

    assert state is PaneState.IDLE
    assert [name for name, _args in fake.calls] == ["list_applications"]
    assert all(name != "start_job_run" for name, _args in fake.calls)
    page.dispose()
    fake.dispose()


@pytest.mark.asyncio
async def test_credential_recovery_restores_a_selected_run_that_the_state_filter_hides() -> None:
    """The snapshot keeps the selection from all loaded runs, but the restore
    searched only the filtered list, paged to the end and reported failure."""
    page, fake = _make()
    fake.add_application(app_id="a1", name="etl")
    fake.add_job_run(application_id="a1", job_run_id="r-ok", state=JobRunState.SUCCESS)
    fake.add_job_run(application_id="a1", job_run_id="r-bad", state=JobRunState.FAILED)
    await page.setup()
    await page.select_job_run("r-bad")
    page.job_runs.set_state_filter(frozenset({JobRunState.SUCCESS}))
    snapshot = page.export_credential_recovery_snapshot()
    assert snapshot.job_run_id == "r-bad"

    candidate, _ = _make(fake=fake)
    state = await candidate.restore_and_refresh_for_credential_recovery(snapshot, "runs")

    assert state is not PaneState.ERROR
    assert candidate.job_runs.selected_id == "r-bad"
    for vm in (candidate, page):
        await vm.shutdown()
        vm.dispose()


_READ_FAILURES = pytest.mark.parametrize(
    ("error", "expected"),
    [
        (AuthRequiredError("expired"), PaneState.AUTH_REQUIRED),
        (PermissionDeniedError("denied"), PaneState.FORBIDDEN),
        (ProviderUnreachableError("network blip"), PaneState.UNREACHABLE),
    ],
    ids=["auth", "forbidden", "unreachable"],
)


async def _recovery_snapshot_for_run(
    fake: _InMemoryEmr, run_id: str
) -> EmrCredentialRecoverySnapshot:
    page, _ = _make(fake=fake)
    await page.setup()
    await page.select_job_run(run_id)
    snapshot = page.export_credential_recovery_snapshot()
    assert (snapshot.application_id, snapshot.job_run_id) == ("a1", run_id)
    await page.shutdown()
    page.dispose()
    return snapshot


@_READ_FAILURES
@pytest.mark.parametrize("selected", [True, False], ids=["selected-run", "no-application"])
@pytest.mark.asyncio
async def test_credential_recovery_restore_returns_typed_applications_failure(
    monkeypatch: pytest.MonkeyPatch, error: ProviderError, expected: PaneState, selected: bool
) -> None:
    """A failed application re-read gave a bare ERROR, so the user got generic guidance.

    With no application selected (the live page's own first read failed), the
    failure was not checked at all: the runs re-read had nothing to read and
    recovery reported success while ListApplications still failed.
    """
    fake = _InMemoryEmr()
    fake.add_application(app_id="a1", name="etl")
    fake.add_job_run(application_id="a1", job_run_id="r1", state=JobRunState.SUCCESS)
    snapshot = await _recovery_snapshot_for_run(fake, "r1")
    if not selected:
        snapshot = replace(snapshot, application_id=None, job_run_id=None)

    async def fail_list_applications() -> list[ApplicationSummary]:
        raise error

    monkeypatch.setattr(fake, "list_applications", fail_list_applications)
    candidate, _ = _make(fake=fake)

    state = await candidate.restore_and_refresh_for_credential_recovery(snapshot, "runs")

    assert state is expected
    await candidate.shutdown()
    candidate.dispose()
    fake.dispose()


@_READ_FAILURES
@pytest.mark.asyncio
async def test_credential_recovery_restore_returns_typed_job_runs_failure(
    monkeypatch: pytest.MonkeyPatch, error: ProviderError, expected: PaneState
) -> None:
    """A failed job-runs re-read gave a bare ERROR, so the user got generic guidance."""
    fake = _InMemoryEmr()
    fake.add_application(app_id="a1", name="etl")
    fake.add_job_run(application_id="a1", job_run_id="r1", state=JobRunState.SUCCESS)
    snapshot = await _recovery_snapshot_for_run(fake, "r1")

    async def fail_list_job_runs_page(
        application_id: str, **_kwargs: object
    ) -> tuple[list[JobRunSummary], str | None]:
        raise error

    monkeypatch.setattr(fake, "list_job_runs_page", fail_list_job_runs_page)
    candidate, _ = _make(fake=fake)

    state = await candidate.restore_and_refresh_for_credential_recovery(snapshot, "runs")

    assert state is expected
    await candidate.shutdown()
    candidate.dispose()
    fake.dispose()


@_READ_FAILURES
@pytest.mark.asyncio
async def test_credential_recovery_restore_returns_typed_job_runs_paging_failure(
    monkeypatch: pytest.MonkeyPatch, error: ProviderError, expected: PaneState
) -> None:
    """A failed read of a later runs page gave a bare ERROR, so the user got generic guidance."""
    fake = _InMemoryEmr()
    fake.page_size = 1
    fake.add_application(app_id="a1", name="etl")
    fake.add_job_run(application_id="a1", job_run_id="r-old", state=JobRunState.SUCCESS)
    fake.add_job_run(application_id="a1", job_run_id="r-new", state=JobRunState.SUCCESS)
    page, _ = _make(fake=fake)
    await page.setup()
    await page.load_more_job_runs()
    target = next(run.job_run_id for run in page.job_runs.runs[1:])
    await page.select_job_run(target)
    snapshot = page.export_credential_recovery_snapshot()
    await page.shutdown()
    page.dispose()
    original = fake.list_job_runs_page

    async def fail_later_pages(
        application_id: str, *, start_token: str | None = None, **kwargs: object
    ) -> tuple[list[JobRunSummary], str | None]:
        if start_token is not None:
            raise error
        return await original(application_id, start_token=start_token, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(fake, "list_job_runs_page", fail_later_pages)
    candidate, _ = _make(fake=fake)

    state = await candidate.restore_and_refresh_for_credential_recovery(snapshot, "runs")

    assert state is expected
    await candidate.shutdown()
    candidate.dispose()
    fake.dispose()


@pytest.mark.asyncio
async def test_credential_recovery_restore_reports_a_vanished_run_as_error() -> None:
    """A run that is gone after a successful re-read is not a credential failure."""
    fake = _InMemoryEmr()
    fake.add_application(app_id="a1", name="etl")
    fake.add_job_run(application_id="a1", job_run_id="r1", state=JobRunState.SUCCESS)
    snapshot = await _recovery_snapshot_for_run(fake, "r1")
    candidate, _ = _make(fake=fake)

    state = await candidate.restore_and_refresh_for_credential_recovery(
        replace(snapshot, job_run_id="r-gone"), "runs"
    )

    assert state is PaneState.ERROR
    await candidate.shutdown()
    candidate.dispose()
    fake.dispose()


@_READ_FAILURES
@pytest.mark.parametrize("log_source", ["s3", "none"])
@pytest.mark.asyncio
async def test_credential_recovery_restore_with_logs_focus_returns_typed_detail_failure(
    monkeypatch: pytest.MonkeyPatch, error: ProviderError, expected: PaneState, log_source: str
) -> None:
    """A failed detail re-read gave ERROR (S3 logs) or IDLE (no log source) with logs focused."""
    fake = _InMemoryEmr()
    fake.add_application(app_id="a1", name="etl")
    fake.add_job_run(application_id="a1", job_run_id="r1", state=JobRunState.SUCCESS)
    if log_source == "s3":
        fake.add_job_run_detail(
            application_id="a1", job_run_id="r1", s3_monitoring_log_uri="s3://b/logs"
        )
    snapshot = await _recovery_snapshot_for_run(fake, "r1")
    assert (snapshot.log_source is None) is (log_source == "none")

    async def fail_get_job_run(application_id: str, job_run_id: str) -> object:
        raise error

    monkeypatch.setattr(fake, "get_job_run", fail_get_job_run)
    candidate, _ = _make(fake=fake)

    state = await candidate.restore_and_refresh_for_credential_recovery(snapshot, "logs")

    assert candidate.job_run_detail.state is expected
    assert state is expected
    await candidate.shutdown()
    candidate.dispose()
    fake.dispose()


@pytest.mark.asyncio
async def test_credential_recovery_returns_typed_logs_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    page, fake = _make()

    async def _load(*, use_cache: bool = True) -> None:
        assert use_cache is False

    monkeypatch.setattr(page.job_run_logs, "load", _load)
    page.job_run_logs._state = LogsState.ERROR  # type: ignore[attr-defined]
    page.job_run_logs._failure_state = PaneState.FORBIDDEN  # type: ignore[attr-defined]

    state = await page.refresh_for_credential_recovery("logs")

    assert state is PaneState.FORBIDDEN
    page.dispose()
    fake.dispose()


def test_page_vm_threads_emr_boto_config_into_logs_client() -> None:
    page, _ = _make()
    assert page.source.connection_key == ("dev", "us-east-1")
    assert page.source.label == "dev \u00b7 us-east-1"
    assert page.job_run_logs._client.boto_config is EMR_BOTO_CONFIG  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_setup_loads_applications_and_auto_selects_first() -> None:
    page, fake = _make()
    fake.add_application(app_id="a1", name="etl")
    fake.add_application(app_id="a2", name="ad-hoc")
    await page.setup()
    assert {a.id for a in page.applications.applications} == {"a1", "a2"}
    # Auto-select the first app so the LEFT pane has something to load.
    assert page.applications.selected_id in {"a1", "a2"}


@pytest.mark.asyncio
async def test_setup_handles_empty_initial_application_list() -> None:
    page, _ = _make()

    await page.setup()

    assert page.applications.state is PaneState.EMPTY
    assert page.applications.selected_id is None
    assert page.job_runs.application_id is None


@pytest.mark.asyncio
async def test_setup_handles_failed_initial_application_load(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    page, fake = _make()

    async def fail_list_applications() -> list[ApplicationSummary]:
        raise ProviderUnreachableError("network blip")

    monkeypatch.setattr(fake, "list_applications", fail_list_applications)

    await page.setup()

    assert page.applications.state is PaneState.UNREACHABLE
    assert page.applications.selected_id is None
    assert page.job_runs.application_id is None


@pytest.mark.asyncio
async def test_select_application_propagates_to_job_runs() -> None:
    page, fake = _make()
    fake.add_application(app_id="a1", name="etl")
    fake.add_application(app_id="a2", name="ad-hoc")
    fake.add_job_run(application_id="a2", job_run_id="r9", state=JobRunState.RUNNING)
    fake.add_job_run_detail(application_id="a2", job_run_id="r9", entry_point="s3://b/y.py")
    await page.setup()
    await page.select_application("a2")
    assert page.applications.selected_id == "a2"
    assert page.job_runs.application_id == "a2"
    assert {r.job_run_id for r in page.job_runs.runs} == {"r9"}


@pytest.mark.asyncio
async def test_stale_application_selection_does_not_retarget_runs() -> None:
    page, fake = _make()
    fake.add_application(app_id="a1", name="etl")
    await page.setup()

    await page.select_application("removed")

    assert page.applications.selected_id == "a1"
    assert page.job_runs.application_id == "a1"


@pytest.mark.asyncio
async def test_selection_actions_are_inert_after_shutdown() -> None:
    page, fake = _make()
    fake.add_application(app_id="a1", name="one")
    fake.add_application(app_id="a2", name="two")
    await page.setup()
    selected = page.applications.selected_id
    runs_target = page.job_runs.application_id
    await page.shutdown()

    await page.select_application("a2" if selected == "a1" else "a1")
    await page.select_job_run("late-run")

    assert page.applications.selected_id == selected
    assert page.job_runs.application_id == runs_target
    assert page.job_run_detail.detail is None
    page.dispose()


@pytest.mark.asyncio
async def test_successful_application_selection_is_stored_for_the_connection() -> None:
    store = ServiceSelectionStore()
    page, fake = _make(selection_store=store)
    fake.add_application(app_id="a1", name="alpha")
    fake.add_application(app_id="a2", name="beta")

    await page.setup()
    await page.select_application("a2")

    assert store.get(SelectionScope("emr-serverless", "dev", "us-east-1"), "application_id") == "a2"


@pytest.mark.asyncio
async def test_setup_restores_stored_application_when_it_still_exists() -> None:
    store = ServiceSelectionStore()
    page, fake = _make(selection_store=store)
    fake.add_application(app_id="a1", name="alpha")
    fake.add_application(app_id="a2", name="beta")
    await page.setup()
    await page.select_application("a2")
    page.dispose()

    replacement, _ = _make(fake=fake, selection_store=store)
    await replacement.setup()

    assert replacement.applications.selected_id == "a2"


@pytest.mark.asyncio
async def test_service_reuses_selection_store_across_replacement_pages() -> None:
    fake = _InMemoryEmr()
    hub: MessageHub[Message] = MessageHub()
    service = EmrServerlessService(
        hub=hub,
        dispatcher=NULL_DISPATCHER,
        emr_client_factory=lambda _connection: fake,
        emr_logs_client_factory=lambda _connection: fake.make_logs_client(),
    )
    connection = Connection(
        name="dev", kind="aws", region="us-east-1", source="config", profile="dev"
    )
    first = service.build_vm(connection)
    first.construct()
    fake.add_application(app_id="a1", name="alpha")
    fake.add_application(app_id="a2", name="beta")
    await first.setup()
    await first.select_application("a2")
    first.dispose()

    replacement = service.build_vm(connection)
    replacement.construct()
    await replacement.setup()

    assert replacement.applications.selected_id == "a2"


@pytest.mark.asyncio
async def test_setup_ignores_stored_application_that_is_no_longer_available() -> None:
    store = ServiceSelectionStore()
    page, fake = _make(selection_store=store)
    fake.add_application(app_id="a1", name="alpha")
    store.set(SelectionScope("emr-serverless", "dev", "us-east-1"), "application_id", "vanished")

    await page.setup()

    assert page.applications.selected_id == "a1"


@pytest.mark.asyncio
async def test_select_job_run_propagates_to_detail() -> None:
    page, fake = _make()
    fake.add_application(app_id="a1", name="etl")
    fake.add_job_run(application_id="a1", job_run_id="r1")
    fake.add_job_run_detail(application_id="a1", job_run_id="r1", entry_point="s3://b/x.py")
    await page.setup()
    # set_application is implicit in setup() if there's only one app.
    await page.select_job_run("r1")
    assert page.job_run_detail.detail is not None
    assert page.job_run_detail.detail.entry_point == "s3://b/x.py"


@pytest.mark.asyncio
async def test_stale_job_run_selection_does_not_retarget_detail_or_logs() -> None:
    page, fake = _make()
    fake.add_application(app_id="a1", name="etl")
    fake.add_job_run(application_id="a1", job_run_id="r1")
    fake.add_job_run_detail(
        application_id="a1",
        job_run_id="r1",
        s3_monitoring_log_uri="s3://logs/original",
    )
    await page.setup()

    await page.select_job_run("removed")

    assert page.job_runs.selected_id == "r1"
    assert page.job_run_detail.detail is not None
    assert page.job_run_detail.detail.job_run_id == "r1"
    assert page.job_run_logs.job_run_id == "r1"


@pytest.mark.asyncio
async def test_overlapping_run_selections_keep_latest_log_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    page, fake = _make()
    fake.add_application(app_id="a1", name="etl")
    fake.add_job_run(application_id="a1", job_run_id="r1")
    fake.add_job_run_detail(
        application_id="a1", job_run_id="r1", s3_monitoring_log_uri="s3://logs/one"
    )
    fake.add_job_run(application_id="a1", job_run_id="r2")
    fake.add_job_run_detail(
        application_id="a1", job_run_id="r2", s3_monitoring_log_uri="s3://logs/two"
    )
    await page.setup()
    original_get = fake.get_job_run
    first_started = asyncio.Event()
    release_first = asyncio.Event()

    async def delayed_get(application_id: str, run_id: str):  # type: ignore[no-untyped-def]
        if run_id == "r1":
            first_started.set()
            await release_first.wait()
        return await original_get(application_id, run_id)

    monkeypatch.setattr(fake, "get_job_run", delayed_get)
    first = asyncio.create_task(page.select_job_run("r1"))
    await asyncio.wait_for(first_started.wait(), timeout=EVENT_TIMEOUT_SECONDS)
    await page.select_job_run("r2")
    release_first.set()
    await first

    assert page.job_run_logs.job_run_id == "r2"
    assert page.job_run_detail.detail is not None
    assert page.job_run_detail.detail.job_run_id == "r2"


@pytest.mark.asyncio
async def test_shutdown_cancels_and_drains_owned_setup_operation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    page, fake = _make()
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def blocked_list() -> list[ApplicationSummary]:
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    monkeypatch.setattr(fake, "list_applications", blocked_list)
    setup = asyncio.create_task(page.setup())
    await asyncio.wait_for(started.wait(), timeout=EVENT_TIMEOUT_SECONDS)

    await page.shutdown()
    await setup

    assert cancelled.is_set()
    assert not page._operations.tasks  # type: ignore[attr-defined]
    page.dispose()


@pytest.mark.asyncio
async def test_shutdown_cancels_and_drains_owned_detail_refresh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    page, fake = _make()
    started = asyncio.Event()
    cancelled = asyncio.Event()
    page.job_run_detail.set_target("a1", "r1")

    async def blocked_get(_application_id: str, _run_id: str):  # type: ignore[no-untyped-def]
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    monkeypatch.setattr(fake, "get_job_run", blocked_get)
    refresh = asyncio.create_task(page.refresh_job_run_detail())
    await asyncio.wait_for(started.wait(), timeout=EVENT_TIMEOUT_SECONDS)

    await page.shutdown()
    await refresh

    assert cancelled.is_set()
    assert not page._operations.tasks  # type: ignore[attr-defined]
    page.dispose()


@pytest.mark.asyncio
async def test_shutdown_cancels_and_drains_owned_pagination(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    page, _ = _make()
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def blocked_load_more() -> None:
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    monkeypatch.setattr(page.job_runs, "load_more", blocked_load_more)
    load_more = asyncio.create_task(page.load_more_job_runs())
    await asyncio.wait_for(started.wait(), timeout=EVENT_TIMEOUT_SECONDS)

    await page.shutdown()
    await load_more

    assert cancelled.is_set()
    assert not page._operations.tasks  # type: ignore[attr-defined]
    page.dispose()


@pytest.mark.asyncio
async def test_dispose_cascades_to_children() -> None:
    """``dispose()`` must reach the four child VMs (applications /
    job_runs / job_run_detail / job_run_logs) — the prior body only
    asserted "didn't raise on double-dispose", which would silently
    pass a regression that disposed ``_inner`` while skipping the
    children. ``ApplicationsVM`` / ``JobRunsVM`` expose ``status``
    proxies; ``JobRunDetailVM`` / ``JobRunLogsVM`` do not, so we
    read their inner status via test-only dunder access — the
    cascade is what matters, not the public surface."""
    from vmx import ConstructionStatus

    page, _ = _make()
    assert page.applications.status is ConstructionStatus.CONSTRUCTED
    assert page.job_runs.status is ConstructionStatus.CONSTRUCTED
    page.dispose()
    assert page.applications.status is ConstructionStatus.DISPOSED
    assert page.job_runs.status is ConstructionStatus.DISPOSED
    assert page.job_run_detail._inner.status is ConstructionStatus.DISPOSED  # type: ignore[attr-defined]
    assert page.job_run_logs.status is ConstructionStatus.DISPOSED
    page.dispose()  # idempotent


@pytest.mark.asyncio
async def test_cycle_application_wraps_at_end_and_cascades() -> None:
    """Pin Shift+A behaviour: ``cycle_application(1)`` selects the
    next app and wraps at the end. The full ``select_application``
    cascade runs so JobRuns + Detail panes refresh in lockstep —
    user feedback: "shift + s … doesn't result in an actual app
    switching" (pre-fix it just opened the picker).
    """
    page, fake = _make()
    fake.add_application(app_id="a1", name="etl")
    fake.add_application(app_id="a2", name="ad-hoc")
    fake.add_application(app_id="a3", name="ml")
    fake.add_job_run(application_id="a2", job_run_id="r-1", state=JobRunState.SUCCESS)
    fake.add_job_run_detail(application_id="a2", job_run_id="r-1")
    await page.setup()
    # Cycle source-of-truth is the SORTED list (STARTED first, then
    # alphabetical); the dropdown listing and Shift+S ring stay in
    # lockstep.
    apps_in_order = [a.id for a in page.applications.sorted_applications]
    # ``setup()`` auto-selected the first app.
    first = page.applications.selected_id
    assert first is not None
    # Cycle forward: should land on the next id in the picker's list.
    await page.cycle_application(1)
    current_idx = apps_in_order.index(first)
    expected_next = apps_in_order[(current_idx + 1) % len(apps_in_order)]
    assert page.applications.selected_id == expected_next
    # Cascade ran: JobRunsVM is re-scoped to the new app id.
    assert page.job_runs.application_id == expected_next
    # Wrap around — keep cycling until we land back on ``first``.
    for _ in range(len(apps_in_order)):
        await page.cycle_application(1)
    assert page.applications.selected_id == expected_next, (
        "After ``len(apps)`` more cycles starting from ``expected_next``, "
        "we should be back at ``expected_next`` (one full lap around the ring)."
    )


@pytest.mark.asyncio
async def test_cycle_application_walks_the_picker_sort_not_raw_order() -> None:
    """User feedback: "make sure this newly ordered list of
    applications is the source of truth through which switch app
    command cycles".

    Seeds three apps in a deliberately-wrong raw order — STOPPED
    first, TERMINATED second, STARTED last. After ``setup()``
    auto-selects the first app of the sorted list (the STARTED
    one), each ``cycle_application(1)`` MUST visit the next entry
    in :attr:`ApplicationsVM.sorted_applications` — STARTED →
    STOPPED → TERMINATED → STARTED. The raw-order ring would
    visit STOPPED → TERMINATED → STARTED which is the bug we're
    pinning against.
    """
    page, fake = _make()
    fake.add_application(app_id="dead", name="killed", state=ApplicationState.TERMINATED)
    fake.add_application(app_id="off", name="snoozy", state=ApplicationState.STOPPED)
    fake.add_application(app_id="live", name="alpha", state=ApplicationState.STARTED)
    await page.setup()
    sorted_ids = [a.id for a in page.applications.sorted_applications]
    assert sorted_ids == ["live", "off", "dead"], (
        "Sanity: STARTED first, then STOPPED, then TERMINATED."
    )
    # setup() auto-selects the FIRST entry — which is the sorted
    # first, not the raw first. That's "live" (STARTED).
    assert page.applications.selected_id == "live"
    await page.cycle_application(1)
    assert page.applications.selected_id == "off"
    await page.cycle_application(1)
    assert page.applications.selected_id == "dead"
    await page.cycle_application(1)
    assert page.applications.selected_id == "live", "wraps around"
    # Reverse direction also walks the sorted order.
    await page.cycle_application(-1)
    assert page.applications.selected_id == "dead"


@pytest.mark.asyncio
async def test_cycle_application_with_fewer_than_two_apps_is_noop() -> None:
    """One-app case: nothing to cycle to; the call is a no-op.
    Zero-app case: same."""
    page, fake = _make()
    fake.add_application(app_id="solo", name="only")
    await page.setup()
    before = page.applications.selected_id
    await page.cycle_application(1)
    assert page.applications.selected_id == before


@pytest.mark.asyncio
async def test_applications_refresh_reselects_when_current_app_disappears() -> None:
    """Application refresh must keep the page-level master/detail state coherent.

    Poller/manual application refreshes call through ``refresh_focused("applications")``.
    If the currently-selected application vanishes, the page should select the next
    sorted app and re-scope runs/detail/logs instead of leaving them on the removed app.
    """
    page, fake = _make()
    fake.add_application(app_id="a1", name="alpha")
    fake.add_application(app_id="b2", name="beta")
    fake.add_job_run(application_id="a1", job_run_id="r-old")
    fake.add_job_run_detail(application_id="a1", job_run_id="r-old")
    fake.add_job_run(application_id="b2", job_run_id="r-new")
    fake.add_job_run_detail(application_id="b2", job_run_id="r-new")
    await page.setup()
    assert page.applications.selected_id == "a1"
    assert page.job_runs.application_id == "a1"

    fake._apps.pop("a1")  # type: ignore[attr-defined]

    await page.refresh_focused("applications")

    assert page.applications.selected_id == "b2"
    assert page.job_runs.application_id == "b2"
    assert [r.job_run_id for r in page.job_runs.runs] == ["r-new"]
    assert page.job_run_detail.detail is not None
    assert page.job_run_detail.detail.job_run_id == "r-new"
    assert page.job_run_logs.application_id == "b2"
    assert page.job_run_logs.job_run_id == "r-new"


@pytest.mark.asyncio
async def test_select_job_run_cascades_to_logs_vm_with_log_uri() -> None:
    """When select_job_run cascades to logs VM, it should transition
    to LogsState.IDLE if the detail has s3_monitoring_log_uri."""
    page, fake = _make()
    fake.add_application(app_id="a1", name="app")
    fake.add_job_run(application_id="a1", job_run_id="r1")
    fake.add_job_run_detail(
        application_id="a1",
        job_run_id="r1",
        entry_point="s3://b/x.py",
        s3_monitoring_log_uri="s3://logs-bucket/app-logs/",
    )
    await page.setup()
    await page.select_job_run("r1")
    assert page.job_run_logs.state is LogsState.IDLE


@pytest.mark.asyncio
async def test_reselecting_the_current_run_leaves_its_logs_untouched() -> None:
    """Enter or a click on the selected row posts the same run again; that
    used to clear the loaded log lines and stop follow."""
    from tests.helpers import record_properties

    page, fake = _make()
    fake.add_application(app_id="a1", name="app")
    fake.add_job_run(application_id="a1", job_run_id="r1")
    fake.add_job_run_detail(
        application_id="a1",
        job_run_id="r1",
        entry_point="s3://b/x.py",
        s3_monitoring_log_uri="s3://logs-bucket/app-logs/",
    )
    await page.setup()
    await page.select_job_run("r1")
    assert page.job_run_logs.state is LogsState.IDLE

    with record_properties(page.job_run_logs) as changes:
        await page.select_job_run("r1")

    assert changes == []
    assert page.job_run_logs.state is LogsState.IDLE


@pytest.mark.asyncio
async def test_recommitting_the_current_application_keeps_its_run_and_logs() -> None:
    """The picker commits the application already shown; that used to move the
    selection to the first run and clear the loaded log lines and follow."""
    from tests.helpers import record_properties

    page, fake = _make()
    fake.add_application(app_id="a1", name="app")
    for run_id in ("r1", "r2"):
        fake.add_job_run(application_id="a1", job_run_id=run_id)
        fake.add_job_run_detail(
            application_id="a1",
            job_run_id=run_id,
            entry_point="s3://b/x.py",
            s3_monitoring_log_uri="s3://logs-bucket/app-logs/",
        )
    await page.setup()
    chosen = page.job_runs.runs[-1].job_run_id
    await page.select_job_run(chosen)
    assert page.job_run_logs.state is LogsState.IDLE
    fake.add_job_run(application_id="a1", job_run_id="r-new")

    with record_properties(page.job_run_logs) as changes:
        await page.select_application("a1")

    assert page.job_runs.selected_id == chosen
    assert page.job_run_logs.job_run_id == chosen
    assert changes == []
    assert page.job_runs.has_loaded_run("r-new")
    page.dispose()
    fake.dispose()


@pytest.mark.asyncio
async def test_recommitting_an_application_reloads_a_detail_the_cancelled_commit_left_loading(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A second commit cancels the first in get_job_run; the detail stayed LOADING until the tick."""
    page, fake = _make()
    for app_id in ("a1", "a2"):
        fake.add_application(app_id=app_id, name=app_id)
        fake.add_job_run(application_id=app_id, job_run_id=f"{app_id}-r")
        fake.add_job_run_detail(
            application_id=app_id,
            job_run_id=f"{app_id}-r",
            s3_monitoring_log_uri=f"s3://logs/{app_id}",
        )
    await page.setup()
    other = next(
        app.id for app in page.applications.applications if app.id != page.applications.selected_id
    )
    original = fake.get_job_run
    started, release = asyncio.Event(), asyncio.Event()

    async def blocked(application_id: str, job_run_id: str):  # type: ignore[no-untyped-def]
        if not release.is_set():
            started.set()
            await release.wait()
        return await original(application_id, job_run_id)

    monkeypatch.setattr(fake, "get_job_run", blocked)
    first = asyncio.create_task(page.select_application(other))
    await asyncio.wait_for(started.wait(), EVENT_TIMEOUT_SECONDS)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert page.job_run_detail.state is PaneState.LOADING
    release.set()

    await page.select_application(other)

    assert page.job_runs.selected_id == f"{other}-r"
    assert page.job_run_detail.state is PaneState.IDLE
    assert page.job_run_detail.detail is not None
    assert page.job_run_detail.detail.job_run_id == f"{other}-r"
    assert page.job_run_logs._log_uri == f"s3://logs/{other}"  # type: ignore[attr-defined]
    await page.shutdown()
    page.dispose()
    fake.dispose()


@pytest.mark.asyncio
async def test_select_job_run_cascades_to_logs_vm_without_log_uri() -> None:
    """When select_job_run cascades to logs VM, it should transition
    to LogsState.NO_LOG_CONFIG if the detail has no s3_monitoring_log_uri."""
    page, fake = _make()
    fake.add_application(app_id="a1", name="app")
    fake.add_job_run(application_id="a1", job_run_id="r1")
    fake.add_job_run_detail(
        application_id="a1",
        job_run_id="r1",
        entry_point="s3://b/x.py",
        s3_monitoring_log_uri=None,
    )
    await page.setup()
    await page.select_job_run("r1")
    assert page.job_run_logs.state is LogsState.NO_LOG_CONFIG


@pytest.mark.asyncio
async def test_failed_detail_refresh_retargets_logs_away_from_previous_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    page, fake = _make()
    fake.add_application(app_id="a1", name="app")
    for run_id in ("r1", "r2"):
        fake.add_job_run(application_id="a1", job_run_id=run_id)
        fake.add_job_run_detail(
            application_id="a1",
            job_run_id=run_id,
            s3_monitoring_log_uri=f"s3://logs/{run_id}",
        )
    await page.setup()
    await page.select_job_run("r1")
    assert page.job_run_logs.job_run_id == "r1"

    original_get_job_run = fake.get_job_run

    async def fail_second_detail(application_id: str, job_run_id: str):  # type: ignore[no-untyped-def]
        if job_run_id == "r2":
            raise ProviderUnreachableError("network blip")
        return await original_get_job_run(application_id, job_run_id)

    monkeypatch.setattr(fake, "get_job_run", fail_second_detail)

    await page.select_job_run("r2")

    assert page.job_run_detail.state is PaneState.UNREACHABLE
    assert page.job_run_detail.detail is None
    assert page.job_run_logs.application_id == "a1"
    assert page.job_run_logs.job_run_id == "r2"
    from aws_tui.vm.emr_serverless.job_run_logs_vm import LogSourceState

    assert page.job_run_logs.state is LogsState.IDLE
    assert len(page.job_run_logs.sources) == 2
    assert all(source.state is LogSourceState.UNKNOWN for source in page.job_run_logs.sources)
    assert page.job_run_logs.lines == ()
    assert page.job_run_logs.current_file is None
    assert page.job_run_logs.current_stream is None


@pytest.mark.asyncio
@pytest.mark.parametrize("initial_uri", [None, "s3://logs/old"])
async def test_refresh_job_run_detail_synchronizes_changed_log_uri(
    initial_uri: str | None,
) -> None:
    page, fake = _make()
    fake.add_application(app_id="a1", name="app")
    fake.add_job_run(application_id="a1", job_run_id="r1")
    fake.add_job_run_detail(
        application_id="a1",
        job_run_id="r1",
        s3_monitoring_log_uri=initial_uri,
    )
    await page.setup()
    detail = fake._details[("a1", "r1")]  # type: ignore[attr-defined]
    fake._details[("a1", "r1")] = replace(  # type: ignore[attr-defined]
        detail,
        s3_monitoring_log_uri="s3://logs/new",
    )

    await page.refresh_job_run_detail()

    assert page.job_run_logs._log_uri == "s3://logs/new"  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_refresh_job_runs_reselects_when_current_run_disappears() -> None:
    page, fake = _make()
    fake.add_application(app_id="a1", name="app")
    fake.add_job_run(application_id="a1", job_run_id="r1")
    fake.add_job_run_detail(application_id="a1", job_run_id="r1")
    fake.add_job_run(application_id="a1", job_run_id="r2")
    fake.add_job_run_detail(application_id="a1", job_run_id="r2")
    await page.setup()
    await page.select_job_run("r1")

    fake._runs["a1"].pop("r1")  # type: ignore[attr-defined]
    fake._details.pop(("a1", "r1"))  # type: ignore[attr-defined]
    await page.refresh_job_runs()

    assert page.job_runs.selected_id == "r2"
    assert page.job_run_detail.detail is not None
    assert page.job_run_detail.detail.job_run_id == "r2"
    assert page.job_run_logs.job_run_id == "r2"


@pytest.mark.asyncio
async def test_refresh_job_runs_clears_detail_and_logs_when_all_runs_disappear() -> None:
    page, fake = _make()
    fake.add_application(app_id="a1", name="app")
    fake.add_job_run(application_id="a1", job_run_id="r1")
    fake.add_job_run_detail(application_id="a1", job_run_id="r1")
    await page.setup()
    await page.select_job_run("r1")

    fake._runs["a1"].clear()  # type: ignore[attr-defined]
    fake._details.clear()  # type: ignore[attr-defined]
    await page.refresh_job_runs()

    assert page.job_runs.selected_id is None
    assert page.job_run_detail.detail is None
    assert page.job_run_logs.application_id is None
    assert page.job_run_logs.job_run_id is None


async def test_clone_source_guard_tracks_selection_and_disposal() -> None:
    page, fake = _make()
    fake.add_application(app_id="a1", name="first")
    fake.add_application(app_id="a2", name="second")
    fake.add_job_run_detail(application_id="a1", job_run_id="r1")
    try:
        await page.setup()
        assert page.can_clone_source("a1", "r1")
        assert not page.can_clone_source("a1", "different")
        await page.select_application("a2")
        assert not page.can_clone_source("a1", "r1")
        await page.select_application("a1")
        assert page.can_clone_source("a1", "r1")
        page.dispose()
        assert not page.can_clone_source("a1", "r1")
    finally:
        page.dispose()
        fake.dispose()


@pytest.mark.parametrize("explicit_default", [False, True])
async def test_cloudwatch_detail_target_and_recovery_exact_stream(monkeypatch, explicit_default):
    from aws_tui.domain.emr_cloudwatch_logs import CloudWatchLogEvent, CloudWatchLogStream
    from aws_tui.domain.emr_serverless import CloudWatchLogConfiguration
    from aws_tui.vm.emr_serverless import job_run_logs_vm as module
    from aws_tui.vm.emr_serverless.job_run_logs_vm import LogSource

    monkeypatch.setattr(module, "_now_ms", lambda: 2_000_000_000_000)
    page, fake = _make()
    fake.add_application(app_id="a", name="etl")
    fake.add_job_run(application_id="a", job_run_id="r")
    fake.add_job_run_detail(
        application_id="a", job_run_id="r", cloudwatch_monitoring=CloudWatchLogConfiguration(True)
    )
    name = "/applications/a/jobs/r/attempts/2/SPARK_DRIVER"
    stamp = int(fake._runs["a"]["r"].created_at.timestamp() * 1000)
    fake.add_cloudwatch_stream(
        application_id="a",
        job_run_id="r",
        log_group_name="/aws/emr-serverless",
        stream=CloudWatchLogStream(name, "SPARK_DRIVER", 2),
        events=(CloudWatchLogEvent("1", stamp, stamp, "ERROR recovery"),),
    )
    await page.setup()
    assert page.job_run_logs.selected_source is LogSource.CLOUDWATCH
    await page.job_run_logs.load()
    snapshot = page.export_credential_recovery_snapshot()
    assert snapshot.cloudwatch_stream_name == name
    assert snapshot.cloudwatch_configuration == CloudWatchLogConfiguration(True)
    assert "ERROR recovery" not in repr(snapshot)
    if explicit_default:
        from dataclasses import replace

        fake._details[("a", "r")] = replace(
            fake._details[("a", "r")],
            cloudwatch_monitoring=CloudWatchLogConfiguration(True, "/aws/emr-serverless"),
        )
    candidate, _ = _make(fake=fake)
    fake.calls.clear()
    assert (
        await candidate.restore_and_refresh_for_credential_recovery(snapshot, "logs")
        is PaneState.IDLE
    )
    reads = [args for call, args in fake.calls if call == "read_cloudwatch_events"]
    assert len(reads) == 1
    assert reads[0][1] == name
    assert candidate.job_run_logs.lines == ("ERROR recovery",)
    assert not candidate.job_run_logs.following
    await candidate.shutdown()
    candidate.dispose()
    await page.shutdown()
    page.dispose()


async def test_application_selection_invalidates_old_logs_before_list_wait(monkeypatch):
    page, fake = _make()
    fake.add_application(app_id="a", name="a")
    fake.add_application(app_id="b", name="b")
    fake.add_job_run(application_id="a", job_run_id="r")
    fake.add_job_run_detail(application_id="a", job_run_id="r", s3_monitoring_log_uri="s3://b/logs")
    await page.setup()
    started, release = asyncio.Event(), asyncio.Event()
    original = fake.list_job_runs_page

    async def blocked(*args, **kwargs):
        started.set()
        await release.wait()
        return await original(*args, **kwargs)

    monkeypatch.setattr(fake, "list_job_runs_page", blocked)
    task = asyncio.create_task(page.select_application("b"))
    await started.wait()
    assert page.job_run_logs.application_id != "a"
    assert not page.job_run_logs.following
    release.set()
    await task
    await page.shutdown()
    page.dispose()


@pytest.mark.asyncio
async def test_application_poll_never_repeats_a_completed_user_selection(monkeypatch):
    page, fake = _make()
    for app_id in ("a", "b"):
        fake.add_application(app_id=app_id, name=app_id)
        for run_id in (app_id + "1", app_id + "2"):
            fake.add_job_run(application_id=app_id, job_run_id=run_id)
            fake.add_job_run_detail(
                application_id=app_id, job_run_id=run_id, entry_point="s3://b/x.py"
            )
    await page.setup()
    await page.select_application("a")
    entered = asyncio.Event()
    release = asyncio.Event()
    original_list = fake.list_applications

    async def blocked_list():
        entered.set()
        await release.wait()
        return await original_list()

    monkeypatch.setattr(fake, "list_applications", blocked_list)
    poll = asyncio.create_task(page.refresh_applications())
    await entered.wait()
    await page.select_application("b")
    await page.select_job_run("b2")
    release.set()
    await poll
    assert page.applications.selected_id == "b"
    assert page.job_runs.selected_id == "b2"
    assert page.job_run_detail.detail is not None
    assert page.job_run_detail.detail.job_run_id == "b2"
    assert page.job_run_logs.job_run_id == "b2"
    await page.shutdown()
    page.dispose()
    fake.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("retarget", [False, True])
@pytest.mark.parametrize("provider_cancels", [False, True], ids=["external", "self"])
async def test_shutdown_waits_for_the_detail_read_cleanup(
    monkeypatch: pytest.MonkeyPatch, retarget: bool, provider_cancels: bool
) -> None:
    from aws_tui.domain.emr_serverless import JobRunDetail

    page, fake = _make()
    started = asyncio.Event()
    cleanup_entered = asyncio.Event()
    allow_cleanup = asyncio.Event()
    done = asyncio.Event()
    finished = asyncio.Event()
    blocked = asyncio.Event()
    page.job_run_detail.set_target("a1", "r1")

    async def blocked_get(_app_id: str, _run_id: str) -> JobRunDetail:
        started.set()
        try:
            if provider_cancels:
                task = asyncio.current_task()
                assert task is not None
                task.cancel("provider stopped")
            await blocked.wait()
            raise AssertionError("read should be cancelled")
        finally:
            cleanup_entered.set()
            try:
                await allow_cleanup.wait()
                done.set()
            finally:
                finished.set()

    monkeypatch.setattr(fake, "get_job_run", blocked_get)
    refresh = asyncio.create_task(page.refresh_job_run_detail())
    shutdown = None
    try:
        await asyncio.wait_for(started.wait(), timeout=EVENT_TIMEOUT_SECONDS)
        if provider_cancels:
            await asyncio.wait_for(cleanup_entered.wait(), timeout=EVENT_TIMEOUT_SECONDS)
        if retarget:
            page.job_run_detail.set_target("a1", "r2")
            await asyncio.wait_for(cleanup_entered.wait(), timeout=EVENT_TIMEOUT_SECONDS)
            await asyncio.wait_for(asyncio.shield(refresh), timeout=1)
            assert not done.is_set()

        shutdown = asyncio.create_task(page.shutdown())
        await asyncio.wait_for(cleanup_entered.wait(), timeout=EVENT_TIMEOUT_SECONDS)
        completed, _ = await asyncio.wait((shutdown,), timeout=0.05)
        assert not completed, "shutdown returned before detail read cleanup finished"
        assert not done.is_set()

        allow_cleanup.set()
        await asyncio.wait_for(shutdown, timeout=1)
        assert done.is_set()
        await asyncio.wait_for(refresh, timeout=1)
    finally:
        allow_cleanup.set()
        if shutdown is None:
            shutdown = asyncio.create_task(page.shutdown())
        await asyncio.gather(shutdown, refresh, return_exceptions=True)
        await asyncio.wait_for(finished.wait(), timeout=EVENT_TIMEOUT_SECONDS)
        page.dispose()
        fake.dispose()


def test_page_disposal_throwing_terminal_leaves_dashboard_disposed(
    caplog: pytest.LogCaptureFixture,
) -> None:
    page, _fake = _make()
    marker = "HOSTILE_EMR_DASHBOARD_DISPOSAL_MARKER"

    def fail() -> None:
        raise RuntimeError(marker)

    page.dashboards.on_property_changed.subscribe(on_completed=fail)
    page.dispose()

    assert page.dashboards.status is ConstructionStatus.DISPOSED
    assert marker not in caplog.text


def test_page_destruct_cascades_in_reverse_and_dispose_reaches_members() -> None:
    page, _ = _make()
    assert isinstance(page, IsolatedComponentVM)
    assert page.status is ConstructionStatus.CONSTRUCTED
    page.destruct()
    assert page.job_run_logs.status is ConstructionStatus.DESTRUCTED
    assert page.job_runs.status is ConstructionStatus.DESTRUCTED
    assert page.applications.status is ConstructionStatus.DESTRUCTED
    page.dispose()
    assert page.status is ConstructionStatus.DISPOSED
    assert page.applications.status is ConstructionStatus.DISPOSED
    assert page.job_runs.status is ConstructionStatus.DISPOSED
    assert page.job_run_logs.status is ConstructionStatus.DISPOSED


@pytest.mark.asyncio
async def test_backward_application_cycle_from_no_selection_lands_on_the_last_application() -> None:
    """With no selection, Shift+A backward landed on the second-to-last application.

    The index for "no selection" is -1, and (-1 - 1) % n is n - 2. Backward from nothing
    should reach the last application, as forward from nothing reaches the first.
    """
    page, fake = _make()
    for index, name in enumerate(("alpha", "bravo", "charlie")):
        fake.add_application(app_id=f"a{index}", name=name)
    await page.setup()
    page.applications._inner.current = None  # the no-selection state the cycle starts from
    assert page.applications.selected_id is None

    await page.cycle_application(-1)

    assert page.applications.selected_id == "a2"
    page.dispose()
    fake.dispose()


@pytest.mark.asyncio
async def test_runs_poll_keeps_a_selection_on_a_later_page_with_its_detail_and_logs() -> None:
    """The poll cut the runs back to the first page, so the page selected the
    newest run and moved the detail and logs away from the run the user chose."""
    fake = _InMemoryEmr()
    fake.page_size = 1
    fake.add_application(app_id="a1", name="etl")
    for run_id in ("r-old", "r-new"):
        fake.add_job_run(application_id="a1", job_run_id=run_id, state=JobRunState.RUNNING)
        fake.add_job_run_detail(
            application_id="a1",
            job_run_id=run_id,
            s3_monitoring_log_uri=f"s3://logs/{run_id}/",
        )
    page, _ = _make(fake=fake)
    try:
        await page.setup()
        await page.load_more_job_runs()
        loaded = [run.job_run_id for run in page.job_runs.runs]
        target = loaded[1]
        await page.select_job_run(target)
        assert page.job_run_logs.job_run_id == target

        await page.refresh_job_runs()

        assert [run.job_run_id for run in page.job_runs.runs] == loaded
        assert page.job_runs.selected_id == target
        assert page.job_run_detail.detail is not None
        assert page.job_run_detail.detail.job_run_id == target
        assert page.job_run_logs.job_run_id == target
    finally:
        await page.shutdown()
        page.dispose()
        fake.dispose()
