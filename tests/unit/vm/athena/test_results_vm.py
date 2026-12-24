from __future__ import annotations

import asyncio
import traceback
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path

import pytest
from vmx import NULL_DISPATCHER, ConstructionStatus, Message, MessageHub, PropertyChangedMessage

from aws_tui.domain.filesystem import ProviderError
from aws_tui.domain.query import QueryContext, ResultColumn, ResultPage
from aws_tui.infra.crash_dump import CrashDump
from aws_tui.vm._component import IsolatedComponentVM
from aws_tui.vm.athena._pager_compat import SnapshotTokenPager
from aws_tui.vm.athena.results_vm import AthenaResultsSnapshot, AthenaResultsVM
from aws_tui.vm.file_manager.pane_vm import PaneState
from aws_tui.vm.messages import ServiceOperationFailedMessage
from tests.pager_helpers import assert_pager_disposed, assert_pager_live

_ID = ResultColumn("id", "varchar", "NULLABLE")
_VALUE = ResultColumn("value", "varchar", "NULLABLE")
_CONTEXT = QueryContext(
    "dev",
    "us-east-1",
    "analytics",
    "AwsDataCatalog",
    "events",
)


class ResultClient:
    def __init__(
        self,
        pages: dict[tuple[str, str | None], ResultPage],
    ) -> None:
        self.pages = pages
        self.calls: list[tuple[str, str | None]] = []
        self.failures: dict[tuple[str, str | None], Exception] = {}
        self.blocked_execution: str | None = None
        self.blocked_request: tuple[str, str | None] | None = None
        self.fetch_started = asyncio.Event()
        self.release_fetch = asyncio.Event()
        self.ignore_cancellation = False

    async def get_results_page(
        self,
        execution_id: str,
        *,
        start_token: str | None = None,
    ) -> ResultPage:
        self.calls.append((execution_id, start_token))
        if (
            execution_id == self.blocked_execution
            or (execution_id, start_token) == self.blocked_request
        ):
            self.fetch_started.set()
            try:
                await self.release_fetch.wait()
            except asyncio.CancelledError:
                if not self.ignore_cancellation:
                    raise
                await self.release_fetch.wait()
        failure = self.failures.get((execution_id, start_token))
        if failure is not None:
            raise failure
        return self.pages[(execution_id, start_token)]


def make_results_vm(client: ResultClient) -> AthenaResultsVM:
    hub: MessageHub[Message] = MessageHub()
    vm = AthenaResultsVM(
        client=client,
        context=_CONTEXT,
        hub=hub,
        dispatcher=NULL_DISPATCHER,
    )
    vm.construct()
    return vm


async def _results_snapshot_failure_artifacts(
    vm: AthenaResultsVM,
    snapshot: object,
    crash_dir: Path,
) -> tuple[str, str, str]:
    try:
        await vm.restore_snapshot(snapshot)  # type: ignore[arg-type]
    except ValueError as error:
        snapshot = None
        rendered = "".join(
            traceback.TracebackException.from_exception(
                error,
                capture_locals=True,
            ).format()
        )
        crash_path = CrashDump(base_dir=crash_dir).write(exc=error)
        return str(error), rendered, crash_path.read_text(encoding="utf-8")
    raise AssertionError("hostile snapshot should fail closed")


@pytest.mark.asyncio
async def test_results_use_token_paging_without_eager_materialization() -> None:
    client = ResultClient(
        {
            ("q-1", None): ResultPage((_ID,), (("one",),), "next"),
            ("q-1", "next"): ResultPage((_ID,), (("two",),), None),
        }
    )
    vm = make_results_vm(client)

    await vm.load("q-1")

    assert isinstance(vm._pager, SnapshotTokenPager)  # type: ignore[attr-defined]
    assert vm.columns == (_ID,)
    assert vm.rows == (("one",),)
    assert vm.has_more
    assert client.calls == [("q-1", None)]

    await vm.load_more()

    assert vm.rows == (("one",), ("two",))
    assert not vm.has_more
    assert client.calls == [("q-1", None), ("q-1", "next")]


@pytest.mark.asyncio
async def test_results_stop_paging_at_cumulative_row_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from aws_tui.vm.athena import results_vm

    monkeypatch.setattr(results_vm, "_MAX_RESULT_ROWS", 1, raising=False)
    client = ResultClient(
        {
            ("q-1", None): ResultPage((_ID,), (("one",),), "next"),
            ("q-1", "next"): ResultPage((_ID,), (("two",),), "more"),
        }
    )
    vm = make_results_vm(client)
    await vm.load("q-1")

    await vm.load_more()

    assert vm.rows == (("one",),)
    assert vm.state is PaneState.IDLE
    assert vm.error_text is None
    assert vm.limit_reached
    assert not vm.has_more

    destination = make_results_vm(ResultClient({}))
    await destination.restore_snapshot(vm.export_snapshot())

    assert destination.rows == vm.rows
    assert destination.limit_reached


@pytest.mark.asyncio
async def test_a_page_that_would_cross_the_row_budget_keeps_rows_and_warns_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Crossing the row ceiling is a scope warning, not a failed load.

    Real Athena reaches this: 1,000-row pages with the header dropped from page
    one leave 9,999 rows, and the next Load more would cross 10,000. The pager
    drops that page; the results pane turned it into ERROR "Athena result row
    safety limit reached" although the loaded rows were still good.
    """
    from aws_tui.vm.athena import results_vm

    monkeypatch.setattr(results_vm, "_MAX_RESULT_ROWS", 3, raising=False)
    client = ResultClient(
        {
            ("q-1", None): ResultPage((_ID,), (("a",), ("b",)), "next"),
            ("q-1", "next"): ResultPage((_ID,), (("c",), ("d",)), "more"),
        }
    )
    vm = make_results_vm(client)
    await vm.load("q-1")
    changed: list[str] = []
    vm.on_property_changed.subscribe(changed.append)

    await vm.load_more()

    assert vm.state is PaneState.IDLE
    assert vm.error_text is None
    assert vm.rows == (("a",), ("b",))
    assert vm.limit_reached
    assert not vm.has_more
    assert {"rows", "has_more", "limit_reached"} <= set(changed)
    destination = make_results_vm(ResultClient({}))
    await destination.restore_snapshot(vm.export_snapshot())
    assert destination.rows == vm.rows
    assert destination.limit_reached


@pytest.mark.asyncio
async def test_a_first_page_over_the_row_budget_is_not_a_failed_load(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The first-page branch treats the ceiling as the load-more branch does."""
    from aws_tui.vm.athena import results_vm

    monkeypatch.setattr(results_vm, "_MAX_RESULT_ROWS", 1, raising=False)
    client = ResultClient({("q-1", None): ResultPage((_ID,), (("a",), ("b",)), None)})
    vm = make_results_vm(client)

    await vm.load("q-1")

    assert vm.state is PaneState.EMPTY
    assert vm.error_text is None
    assert vm.rows == ()
    assert vm.export_snapshot().state is PaneState.EMPTY


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [ProviderError("access denied"), RuntimeError("unexpected client failure")],
)
async def test_failed_first_page_leaves_the_pane_in_error_not_loading(
    failure: Exception,
) -> None:
    """A failing initial fetch must surface an error, not spin forever.

    ``load()`` sets ``PaneState.LOADING`` before awaiting the first page and
    only leaves it via one of its four ``except`` arms. None of those arms was
    pinned by any test: neutralising the ``ProviderError`` handler left 336
    tests green while the results pane sat in LOADING with no message and no
    recovery path. ``_load_more``'s equivalent handler IS covered, which is what
    made the gap easy to miss.
    """
    client = ResultClient({})
    client.failures[("q-1", None)] = failure
    vm = make_results_vm(client)

    await vm.load("q-1")

    assert vm.state is not PaneState.LOADING, "results pane stuck in LOADING"
    assert vm.state is PaneState.ERROR
    assert vm.error_text, "error state carries no message for the user"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "expected_diagnostics"),
    [
        (ProviderError("access denied"), 0),
        (RuntimeError("unexpected client failure"), 1),
    ],
)
async def test_result_handoff_only_reports_unexpected_client_failures(
    error: Exception,
    expected_diagnostics: int,
) -> None:
    client = ResultClient({("q-1", None): ResultPage((_ID,), (("one",),), None)})

    async def fail_detail(_execution_id: str) -> object:
        raise error

    client.get_query_execution = fail_detail  # type: ignore[attr-defined]
    vm = make_results_vm(client)
    await vm.load("q-1")
    messages: list[Message] = []
    subscription = vm.hub.messages.subscribe(messages.append)
    try:
        assert not await vm.open_s3_location()
    finally:
        subscription.dispose()

    diagnostics = [
        message for message in messages if isinstance(message, ServiceOperationFailedMessage)
    ]
    assert len(diagnostics) == expected_diagnostics


@pytest.mark.asyncio
async def test_results_snapshot_restores_loaded_page_without_provider_fetch() -> None:
    source_client = ResultClient(
        {
            ("RESULT_EXECUTION_SECRET", None): ResultPage(
                (_ID,),
                (("RESULT_ROW_SECRET",),),
                "RESULT_TOKEN_SECRET",
            ),
        }
    )
    source = make_results_vm(source_client)
    await source.load("RESULT_EXECUTION_SECRET")
    snapshot = source.export_snapshot()

    destination_client = ResultClient({})
    destination = make_results_vm(destination_client)
    await destination.restore_snapshot(snapshot)

    assert destination.execution_id == "RESULT_EXECUTION_SECRET"
    assert destination.columns == (_ID,)
    assert destination.rows == (("RESULT_ROW_SECRET",),)
    assert destination.has_more
    assert destination.state is PaneState.IDLE
    assert destination.error_text is None
    assert not destination.is_loading_more
    assert destination_client.calls == []
    rendered = repr(snapshot)
    assert "RESULT_EXECUTION_SECRET" not in rendered
    assert "RESULT_ROW_SECRET" not in rendered
    assert "RESULT_TOKEN_SECRET" not in rendered


@pytest.mark.asyncio
async def test_results_snapshot_rejects_unowned_loading_state() -> None:
    snapshot = AthenaResultsSnapshot(
        execution_id="RESULT_EXECUTION_SECRET",
        columns=(_VALUE,),
        rows=(("RESULT_ROW_SECRET",),),
        next_token="RESULT_TOKEN_SECRET",
        state=PaneState.ERROR,
        error_text="RESULT_ERROR_SECRET",
        is_loading_more=True,
    )
    destination_client = ResultClient({})
    destination = make_results_vm(destination_client)

    with pytest.raises(ValueError, match=r"^Athena results snapshot is invalid$"):
        await destination.restore_snapshot(snapshot)

    assert destination.execution_id is None
    assert destination.rows == ()
    assert destination.state is PaneState.EMPTY
    assert not destination.is_loading_more
    assert destination_client.calls == []
    rendered = repr(snapshot)
    for marker in (
        "RESULT_EXECUTION_SECRET",
        "RESULT_ROW_SECRET",
        "RESULT_TOKEN_SECRET",
        "RESULT_ERROR_SECRET",
    ):
        assert marker not in rendered


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "snapshot",
    [
        AthenaResultsSnapshot(
            execution_id="q-1",
            columns=(_ID,),
            rows=(("one", "too-wide"),),
            next_token=None,
            state=PaneState.IDLE,
            error_text=None,
            is_loading_more=False,
        ),
        AthenaResultsSnapshot(
            execution_id="q-1",
            columns=(_ID,),
            rows=((1,),),  # type: ignore[arg-type]
            next_token=None,
            state=PaneState.IDLE,
            error_text=None,
            is_loading_more=False,
        ),
        AthenaResultsSnapshot(
            execution_id=None,
            columns=(),
            rows=(),
            next_token="next",
            state=PaneState.EMPTY,
            error_text=None,
            is_loading_more=False,
        ),
        AthenaResultsSnapshot(
            execution_id="q-1",
            columns=(_ID,),
            rows=(("one",),),
            next_token="",
            state=PaneState.IDLE,
            error_text=None,
            is_loading_more=False,
        ),
        AthenaResultsSnapshot(
            execution_id="q-1",
            columns=(_ID,),
            rows=(),
            next_token="next",
            state=PaneState.EMPTY,
            error_text=None,
            is_loading_more=False,
        ),
        AthenaResultsSnapshot(
            execution_id="q-1",
            columns=(_ID,),
            rows=(("one",),),
            next_token=None,
            state=PaneState.LOADING,
            error_text=None,
            is_loading_more=False,
        ),
        AthenaResultsSnapshot(
            execution_id="q-1",
            columns=(_ID,),
            rows=(("one",),),
            next_token=None,
            state=PaneState.ERROR,
            error_text=None,
            is_loading_more=False,
        ),
        AthenaResultsSnapshot(
            execution_id="q-1",
            columns=(_ID,),
            rows=(("one",),),
            next_token=None,
            state=PaneState.IDLE,
            error_text="unexpected",
            is_loading_more=False,
        ),
        AthenaResultsSnapshot(
            execution_id="q-1",
            columns=(_ID,),
            rows=(),
            next_token="next",
            state=PaneState.ERROR,
            error_text="request failed",
            is_loading_more=False,
        ),
    ],
)
async def test_results_snapshot_rejects_structurally_incoherent_data(
    snapshot: AthenaResultsSnapshot,
) -> None:
    destination = make_results_vm(ResultClient({}))

    with pytest.raises(ValueError, match=r"^Athena results snapshot is invalid$"):
        await destination.restore_snapshot(snapshot)

    assert destination.execution_id is None
    assert destination.rows == ()


@pytest.mark.asyncio
async def test_results_snapshot_preserves_retryable_error_with_owned_rows() -> None:
    snapshot = AthenaResultsSnapshot(
        execution_id="q-1",
        columns=(_ID,),
        rows=(("one",),),
        next_token="next",
        state=PaneState.ERROR,
        error_text="request failed",
        is_loading_more=False,
    )
    destination_client = ResultClient({})
    destination = make_results_vm(destination_client)

    await destination.restore_snapshot(snapshot)

    assert destination.export_snapshot() == snapshot
    assert destination.has_more
    assert destination_client.calls == []


@pytest.mark.asyncio
async def test_results_snapshot_preserves_duplicate_column_names() -> None:
    duplicate = replace(_VALUE, name="duplicate")
    snapshot = AthenaResultsSnapshot(
        execution_id="q-duplicate",
        columns=(duplicate, duplicate),
        rows=(("left", "right"),),
        next_token=None,
        state=PaneState.IDLE,
        error_text=None,
        is_loading_more=False,
    )
    destination = make_results_vm(ResultClient({}))

    await destination.restore_snapshot(snapshot)

    assert destination.columns == (duplicate, duplicate)
    assert destination.rows == (("left", "right"),)


@pytest.mark.asyncio
async def test_results_snapshot_rejection_is_value_free_for_arbitrary_and_exact_payloads(
    tmp_path: Path,
) -> None:
    marker = "RESULTS_SNAPSHOT_PAYLOAD_SECRET"

    class HostileSnapshot:
        def __repr__(self) -> str:
            return marker

    exact = AthenaResultsSnapshot(
        execution_id=marker,
        columns=(_VALUE,),
        rows=((marker,),),
        next_token=marker,
        state=PaneState.LOADING,
        error_text=marker,
        is_loading_more=True,
    )
    assert repr(exact) == "AthenaResultsSnapshot()"

    for index, payload in enumerate((HostileSnapshot(), exact)):
        destination = make_results_vm(ResultClient({}))
        error_text, rendered, crash = await _results_snapshot_failure_artifacts(
            destination,
            payload,
            tmp_path / f"crash-{index}",
        )

        assert error_text == "Athena results snapshot is invalid"
        assert marker not in rendered
        assert marker not in crash


def test_results_snapshot_export_rejects_active_page_load() -> None:
    vm = make_results_vm(ResultClient({}))
    vm._is_loading_more = True  # type: ignore[attr-defined]

    with pytest.raises(ValueError, match=r"^Athena results are busy$"):
        vm.export_snapshot()


@pytest.mark.asyncio
async def test_results_load_more_exposes_busy_state_for_the_continuation_page() -> None:
    client = ResultClient(
        {
            ("q-1", None): ResultPage((_ID,), (("one",),), "next"),
            ("q-1", "next"): ResultPage((_ID,), (("two",),), None),
        }
    )
    vm = make_results_vm(client)
    await vm.load("q-1")
    client.blocked_request = ("q-1", "next")

    loading = asyncio.create_task(vm.load_more())
    await client.fetch_started.wait()

    assert vm.is_loading_more
    assert client.calls[-1] == ("q-1", "next")

    client.release_fetch.set()
    await loading

    assert not vm.is_loading_more


@pytest.mark.asyncio
async def test_results_load_more_retry_clears_stale_error() -> None:
    client = ResultClient(
        {
            ("q-1", None): ResultPage((_ID,), (("one",),), "next"),
            ("q-1", "next"): ResultPage((_ID,), (("two",),), None),
        }
    )
    vm = make_results_vm(client)
    await vm.load("q-1")
    client.failures[("q-1", "next")] = ProviderError("temporary failure")

    await vm.load_more()

    assert vm.state is PaneState.ERROR
    assert vm.error_text == "Athena results request failed"

    del client.failures[("q-1", "next")]
    await vm.load_more()

    assert vm.state is PaneState.IDLE
    assert vm.error_text is None


@pytest.mark.asyncio
async def test_results_retry_keeps_error_until_a_continuation_succeeds() -> None:
    client = ResultClient(
        {
            ("q-1", None): ResultPage((_ID,), (("one",),), "next"),
            ("q-1", "next"): ResultPage((_ID,), (("two",),), None),
        }
    )
    vm = make_results_vm(client)
    await vm.load("q-1")
    client.failures[("q-1", "next")] = ProviderError("temporary failure")

    await vm.load_more()

    assert vm.state is PaneState.ERROR
    assert vm.error_text == "Athena results request failed"

    client.blocked_request = ("q-1", "next")
    client.fetch_started.clear()
    retry = asyncio.create_task(vm.load_more())
    await client.fetch_started.wait()

    assert vm.is_loading_more
    assert vm.state is PaneState.ERROR
    assert vm.error_text == "Athena results request failed"

    client.release_fetch.set()
    await retry

    assert not vm.is_loading_more
    assert vm.state is PaneState.ERROR
    assert vm.error_text == "Athena results request failed"

    del client.failures[("q-1", "next")]
    client.blocked_request = ("q-1", "next")
    client.fetch_started.clear()
    client.release_fetch.clear()
    retry = asyncio.create_task(vm.load_more())
    await client.fetch_started.wait()

    assert vm.is_loading_more
    assert vm.state is PaneState.ERROR
    assert vm.error_text == "Athena results request failed"

    client.release_fetch.set()
    await retry

    assert not vm.is_loading_more
    assert vm.state is PaneState.IDLE
    assert vm.error_text is None


@pytest.mark.asyncio
async def test_results_preserve_null_empty_and_literal_null_values() -> None:
    client = ResultClient(
        {
            ("q-1", None): ResultPage(
                (_ID, _VALUE),
                ((None, ""), ("NULL", "false")),
                None,
            )
        }
    )
    vm = make_results_vm(client)

    await vm.load("q-1")

    assert vm.rows == ((None, ""), ("NULL", "false"))
    null_cell, empty_cell = vm.rendered_rows[0]
    literal_null, boolean_text = vm.rendered_rows[1]
    assert (null_cell.text, null_cell.is_null) == ("NULL", True)
    assert (empty_cell.text, empty_cell.is_null) == ("", False)
    assert (literal_null.text, literal_null.is_null) == ("NULL", False)
    assert (boolean_text.text, boolean_text.is_null) == ("false", False)


@pytest.mark.asyncio
async def test_results_reject_column_changes_between_pages_without_losing_rows() -> None:
    changed = ResultColumn("different", "varchar", "NULLABLE")
    client = ResultClient(
        {
            ("q-1", None): ResultPage((_ID,), (("one",),), "next"),
            ("q-1", "next"): ResultPage((changed,), (("two",),), None),
        }
    )
    vm = make_results_vm(client)
    await vm.load("q-1")

    await vm.load_more()

    assert vm.rows == (("one",),)
    assert vm.state is PaneState.ERROR
    assert vm.error_text == "Athena returned inconsistent result columns"


@pytest.mark.asyncio
async def test_result_load_replacement_discards_stale_completion() -> None:
    client = ResultClient(
        {
            ("q-old", None): ResultPage((_ID,), (("old-secret",),), None),
            ("q-new", None): ResultPage((_VALUE,), (("new",),), None),
        }
    )
    client.blocked_execution = "q-old"
    client.ignore_cancellation = True
    vm = make_results_vm(client)

    old_load = asyncio.create_task(vm.load("q-old"))
    await client.fetch_started.wait()
    await vm.load("q-new")
    client.release_fetch.set()
    await old_load

    assert vm.execution_id == "q-new"
    assert vm.columns == (_VALUE,)
    assert vm.rows == (("new",),)


@pytest.mark.asyncio
async def test_replacement_load_more_uses_new_generation_while_old_page_is_blocked() -> None:
    client = ResultClient(
        {
            ("q-old", None): ResultPage((_ID,), (("old-first",),), "old-next"),
            ("q-old", "old-next"): ResultPage((_ID,), (("old-late",),), None),
            ("q-new", None): ResultPage((_VALUE,), (("new-first",),), "new-next"),
            ("q-new", "new-next"): ResultPage(
                (_VALUE,),
                (("new-second",),),
                None,
            ),
        }
    )
    vm = make_results_vm(client)
    await vm.load("q-old")
    old_command = vm.load_more_command
    client.blocked_request = ("q-old", "old-next")
    client.ignore_cancellation = True
    old_load_more = asyncio.create_task(vm.load_more())
    await client.fetch_started.wait()

    await vm.load("q-new")
    new_command = vm.load_more_command
    await vm.load_more()
    client.release_fetch.set()
    await old_load_more

    assert new_command is not old_command
    assert vm.execution_id == "q-new"
    assert vm.columns == (_VALUE,)
    assert vm.rows == (("new-first",), ("new-second",))
    assert client.calls == [
        ("q-old", None),
        ("q-old", "old-next"),
        ("q-new", None),
        ("q-new", "new-next"),
    ]


def test_retired_result_worker_cannot_clear_current_busy_state() -> None:
    vm = make_results_vm(ResultClient({}))
    old_worker = vm._worker  # type: ignore[attr-defined]
    vm._begin_loading_more(old_worker)  # type: ignore[attr-defined]

    vm.clear()
    current_worker = vm._worker  # type: ignore[attr-defined]
    vm._begin_loading_more(current_worker)  # type: ignore[attr-defined]
    vm._finish_loading_more(old_worker)  # type: ignore[attr-defined]

    assert vm.is_loading_more
    vm._finish_loading_more(current_worker)  # type: ignore[attr-defined]
    assert not vm.is_loading_more
    vm.dispose()


@pytest.mark.asyncio
async def test_shutdown_drains_retired_generation_that_ignores_cancellation() -> None:
    client = ResultClient(
        {
            ("q-old", None): ResultPage((_ID,), (("old-first",),), "old-next"),
            ("q-old", "old-next"): ResultPage((_ID,), (("old-late",),), None),
            ("q-new", None): ResultPage((_VALUE,), (("new-first",),), None),
        }
    )
    vm = make_results_vm(client)
    await vm.load("q-old")
    client.blocked_request = ("q-old", "old-next")
    client.ignore_cancellation = True
    old_load_more = asyncio.create_task(vm.load_more())
    await client.fetch_started.wait()
    await vm.load("q-new")

    shutdown = asyncio.create_task(vm.shutdown())
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    shutdown_waited_for_old_worker = not shutdown.done()
    client.release_fetch.set()
    await shutdown
    await old_load_more

    assert shutdown_waited_for_old_worker
    assert vm.execution_id is None
    assert vm.rows == ()
    assert not vm.load_more_command.can_execute()


@pytest.mark.asyncio
async def test_result_failure_is_pane_local_and_does_not_expose_values() -> None:
    client = ResultClient(
        {
            ("q-1", None): ResultPage((_ID,), (("ROW_SECRET",),), "next"),
        }
    )
    client.failures[("q-1", "next")] = ProviderError("result ROW_SECRET could not be loaded")
    vm = make_results_vm(client)
    await vm.load("q-1")

    await vm.load_more()

    assert vm.rows == (("ROW_SECRET",),)
    assert vm.state is PaneState.ERROR
    assert vm.error_text == "Athena results request failed"
    assert "ROW_SECRET" not in repr(vm)
    assert "ROW_SECRET" not in repr(vm.rendered_rows[0][0])


@pytest.mark.asyncio
async def test_dispose_invalidates_blocked_result_load_and_all_commands() -> None:
    client = ResultClient(
        {
            ("q-1", None): ResultPage((_ID,), (("late",),), None),
        }
    )
    client.blocked_execution = "q-1"
    client.ignore_cancellation = True
    vm = make_results_vm(client)
    notifications: list[str] = []
    subscription = vm.on_property_changed.subscribe(notifications.append)

    load = asyncio.create_task(vm.load("q-1"))
    await client.fetch_started.wait()
    notifications.clear()
    pager = vm._pager  # type: ignore[attr-defined]
    vm.dispose()
    client.release_fetch.set()
    await load

    assert [name for name in notifications if name not in {"status", "is_constructed"}] == []
    assert_pager_disposed(pager)
    subscription.dispose()


def test_clear_replaces_pager_and_erases_execution_scoped_state() -> None:
    client = ResultClient({})
    vm = make_results_vm(client)
    old_pager = vm._pager  # type: ignore[attr-defined]
    assert_pager_live(old_pager)

    vm.clear()

    assert vm.execution_id is None
    assert vm.columns == ()
    assert vm.rows == ()
    assert vm.state is PaneState.EMPTY
    assert_pager_disposed(old_pager)


def _page(
    columns: Sequence[ResultColumn],
    rows: Sequence[tuple[str | None, ...]],
    next_token: str | None = None,
) -> ResultPage:
    return ResultPage(tuple(columns), tuple(rows), next_token)


@pytest.mark.asyncio
async def test_loaded_projection_preserves_snapshot_pager_and_original_selection() -> None:
    duplicate = replace(_VALUE, name="duplicate")
    original = (("z", "keep\n[bold]雪[/bold]"), ("a", None), ("b", "keep"))
    client = ResultClient(
        {
            ("q-1", None): ResultPage((duplicate, duplicate), original, "next"),
            ("q-1", "next"): ResultPage((duplicate, duplicate), (("0", "keep"),), None),
        }
    )
    vm = make_results_vm(client)
    await vm.load("q-1")
    snapshot = vm.export_snapshot()
    generation = vm.projection_generation
    assert vm.selection is None
    assert vm.selected_cell is None
    assert vm.selected_row is None
    assert vm.select_cell(0, 1, generation=generation)

    vm.set_filter("KEEP")
    assert vm.set_sort(0)

    assert vm.visible_row_indices == (2, 0)
    assert vm.visible_rows == (original[2], original[0])
    assert vm.selection == (0, 1)
    assert vm.selected_cell == "keep\n[bold]雪[/bold]"
    assert vm.selected_row == original[0]
    assert vm.rows == original
    assert vm.export_snapshot() == snapshot
    assert vm.has_more
    assert vm.projection_generation == generation
    assert client.calls == [("q-1", None)]

    await vm.load_more()

    assert vm.rows == (*original, ("0", "keep"))
    assert vm.visible_row_indices == (3, 2, 0)
    assert vm.selection == (0, 1)
    assert vm.selected_cell == original[0][1]
    assert vm.projection_generation == generation
    assert not vm.has_more
    assert client.calls == [("q-1", None), ("q-1", "next")]

    assert vm.select_cell(0, 1)
    assert vm.selection == (3, 1)
    assert vm.set_sort(1, "descending")
    assert vm.selection == (3, 1)
    vm.reset_projection()
    assert vm.filter_text == ""
    assert vm.sort_column is None
    assert vm.sort_direction == "ascending"
    assert vm.visible_row_indices == (0, 1, 2, 3)
    assert vm.selection == (3, 1)
    assert client.calls == [("q-1", None), ("q-1", "next")]


@pytest.mark.asyncio
async def test_projection_hidden_selection_and_zero_matches_do_not_select_stale_cells() -> None:
    client = ResultClient({("q-1", None): ResultPage((_ID,), ((None,), ("",), ("NULL",)), None)})
    vm = make_results_vm(client)
    await vm.load("q-1")
    assert vm.select_cell(0, 0)
    assert vm.selection == (0, 0)
    assert vm.selected_cell is None
    assert vm.selected_row == (None,)
    assert vm.select_cell(1, 0)
    assert vm.selected_cell == ""
    vm.set_filter("null")
    assert vm.selection is None
    assert vm.selected_cell is None
    assert vm.selected_row is None
    assert vm.visible_row_indices == (0, 2)
    vm.set_filter("missing")
    assert vm.visible_rows == ()
    assert not vm.select_cell(0, 0)
    assert vm.selection is None
    vm.reset_projection()
    assert vm.visible_rows == vm.rows
    assert vm.selection is None


@pytest.mark.asyncio
async def test_projection_rejects_invalid_columns_coordinates_and_retired_generation() -> None:
    client = ResultClient({("q-1", None): ResultPage((_ID,), (("one",),), None)})
    vm = make_results_vm(client)
    assert not vm.select_cell(0, 0)
    assert not vm.set_sort(0)
    await vm.load("q-1")
    generation = vm.projection_generation
    vm.set_filter("one")
    assert vm.set_sort(0, "descending")
    assert vm.select_cell(0, 0)
    for row, column in ((-1, 0), (1, 0), (0, -1), (0, 1)):
        assert not vm.select_cell(row, column)
    assert not vm.select_cell(0, 0, generation=generation - 1)
    assert vm.selection == (0, 0)
    for column in (-1, 1):
        assert not vm.set_sort(column)
        assert vm.sort_column == 0
        assert vm.sort_direction == "descending"
        assert vm.selection == (0, 0)
    assert vm.set_sort(None, "descending")
    assert vm.sort_column is None
    assert vm.sort_direction == "ascending"
    assert vm.filter_text == "one"
    assert vm.visible_row_indices == (0,)


@pytest.mark.asyncio
async def test_projection_mutation_notifications_are_value_free(
    caplog: pytest.LogCaptureFixture,
) -> None:
    marker = "PROJECTION_PRIVATE_VALUE"
    client = ResultClient({("q-1", None): ResultPage((_ID,), ((marker,), ("other",)), None)})
    vm = make_results_vm(client)
    await vm.load("q-1")
    notifications: list[str] = []
    subscription = vm.on_property_changed.subscribe(notifications.append)
    vm.select_cell(0, 0)
    vm.set_filter(marker)
    vm.set_sort(0, "descending")
    vm.reset_projection()
    assert {
        "filter_text",
        "sort_column",
        "sort_direction",
        "visible_row_indices",
        "visible_rows",
        "selection",
        "selected_cell",
        "selected_row",
    } <= set(notifications)
    assert marker not in repr(notifications)
    assert marker not in repr(vm)
    assert marker not in repr(vm.export_snapshot())
    assert marker not in caplog.text
    subscription.dispose()


@pytest.mark.asyncio
async def test_projection_same_context_preserves_state_and_snapshot_restore_resets_without_fetch() -> (
    None
):
    client = ResultClient({("q-1", None): ResultPage((_ID,), (("one",),), "next")})
    vm = make_results_vm(client)
    await vm.load("q-1")
    snapshot = vm.export_snapshot()
    generation = vm.projection_generation
    vm.select_cell(0, 0)
    vm.set_filter("one")
    vm.set_sort(0, "descending")
    vm.set_context(replace(_CONTEXT))
    assert vm.projection_generation == generation
    assert vm.selection == (0, 0)
    assert vm.filter_text == "one"
    assert vm.sort_column == 0
    assert vm.sort_direction == "descending"

    await vm.restore_snapshot(snapshot)

    assert vm.projection_generation > generation
    assert vm.selection is None
    assert vm.filter_text == ""
    assert vm.sort_column is None
    assert vm.sort_direction == "ascending"
    assert vm.export_snapshot() == snapshot
    assert not vm.select_cell(0, 0, generation=generation)
    assert client.calls == [("q-1", None)]


@pytest.mark.asyncio
@pytest.mark.parametrize("transition", ["reload", "clear", "context", "shutdown", "dispose"])
async def test_projection_lifecycle_resets_all_transient_state(transition: str) -> None:
    client = ResultClient({("q-1", None): ResultPage((_ID,), (("one",),), "next")})
    vm = make_results_vm(client)
    await vm.load("q-1")
    generation = vm.projection_generation
    vm.select_cell(0, 0)
    vm.set_filter("one")
    vm.set_sort(0, "descending")
    if transition == "reload":
        await vm.load("q-1")
    elif transition == "clear":
        vm.clear()
    elif transition == "context":
        vm.set_context(replace(_CONTEXT, region="us-west-2"))
    elif transition == "shutdown":
        await vm.shutdown()
    else:
        vm.dispose()
    assert vm.projection_generation > generation
    assert vm.filter_text == ""
    assert vm.sort_column is None
    assert vm.sort_direction == "ascending"
    assert vm.selection is None
    assert vm.selected_cell is None
    assert vm.selected_row is None
    assert not vm.select_cell(0, 0, generation=generation)
    if transition != "reload":
        assert vm.execution_id is None
        assert vm.rows == ()
        assert not vm.has_more
        assert not vm.load_more_command.can_execute()
        assert vm.visible_rows == ()
    if transition in {"shutdown", "dispose"}:
        vm.set_filter("late")
        assert not vm.set_sort(0)
        assert vm.filter_text == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("transition", ["execution", "context"])
async def test_projection_retired_continuation_cannot_restore_values_or_selection(
    transition: str,
) -> None:
    client = ResultClient(
        {
            ("q-old", None): ResultPage((_ID,), (("old-first",),), "old-next"),
            ("q-old", "old-next"): ResultPage((_ID,), (("retired-late",),), None),
            ("q-new", None): ResultPage((_VALUE,), (("new",),), None),
        }
    )
    vm = make_results_vm(client)
    await vm.load("q-old")
    vm.select_cell(0, 0)
    vm.set_filter("old")
    vm.set_sort(0, "descending")
    old_generation = vm.projection_generation
    client.blocked_request = ("q-old", "old-next")
    client.ignore_cancellation = True
    loading = asyncio.create_task(vm.load_more())
    await client.fetch_started.wait()
    try:
        if transition == "context":
            vm.set_context(replace(_CONTEXT, region="us-west-2"))
            assert vm.execution_id is None
            assert vm.rows == ()
            assert not vm.has_more
            assert not vm.is_loading_more
        else:
            await vm.load("q-new")
        assert vm.projection_generation > old_generation
        assert vm.filter_text == ""
        assert vm.sort_column is None
        assert vm.sort_direction == "ascending"
        assert vm.selection is None
        assert not vm.select_cell(0, 0, generation=old_generation)
        if transition == "context":
            await vm.load("q-new")
        assert vm.select_cell(0, 0)
        new_generation = vm.projection_generation
    finally:
        client.release_fetch.set()
        await loading
    assert vm.execution_id == "q-new"
    assert vm.rows == (("new",),)
    assert vm.visible_rows == (("new",),)
    assert vm.projection_generation == new_generation
    assert vm.selection == (0, 0)
    assert vm.selected_cell == "new"
    assert client.calls == [("q-old", None), ("q-old", "old-next"), ("q-new", None)]


def test_results_vm_is_a_component_with_a_full_lifecycle() -> None:
    vm = make_results_vm(ResultClient({}))
    assert isinstance(vm, IsolatedComponentVM)
    assert vm.status is ConstructionStatus.CONSTRUCTED
    vm.destruct()
    assert vm.status is ConstructionStatus.DESTRUCTED
    vm.construct()
    vm.dispose()
    assert vm.status is ConstructionStatus.DISPOSED


def test_results_vm_publishes_names_on_hub_and_stream() -> None:
    vm = make_results_vm(ResultClient({}))
    stream: list[str] = []
    hub_messages: list[PropertyChangedMessage[object]] = []
    vm.on_property_changed.subscribe(stream.append)
    vm.hub.messages.subscribe(
        lambda message: (
            hub_messages.append(message)
            if isinstance(message, PropertyChangedMessage) and message.sender is vm
            else None
        )
    )
    vm._publish("state")
    assert stream == ["state"]
    assert [(m.sender_name, m.property_name) for m in hub_messages] == [("athena.results", "state")]
    vm.dispose()


def test_results_vm_publishes_nothing_after_dispose() -> None:
    vm = make_results_vm(ResultClient({}))
    stream: list[str] = []
    vm.on_property_changed.subscribe(stream.append)
    vm.dispose()
    stream.clear()
    vm._publish("state")
    assert stream == []


@pytest.mark.asyncio
async def test_cancelled_result_load_does_not_leave_the_pane_loading() -> None:
    """A load cancelled in flight stayed LOADING, so later snapshots reported busy."""
    client = ResultClient({("q-1", None): ResultPage((_ID,), (("row",),), None)})
    client.blocked_execution = "q-1"
    vm = make_results_vm(client)

    load = asyncio.create_task(vm.load("q-1"))
    await client.fetch_started.wait()
    assert vm.state is PaneState.LOADING

    load.cancel()
    with pytest.raises(asyncio.CancelledError):
        await load

    assert vm.state is not PaneState.LOADING


@pytest.mark.asyncio
async def test_failed_location_read_records_its_reason_instead_of_an_invalid_location() -> None:
    """A failed detail read reported "no valid S3 result location" for a valid output.

    The failure is not an invalid location. The reason is recorded for the caller to show.
    """
    client = ResultClient({("q-1", None): ResultPage((_ID,), (("one",),), None)})

    async def fail_detail(_execution_id: str) -> object:
        raise ProviderError("credentials expired for analyst profile")

    client.get_query_execution = fail_detail  # type: ignore[attr-defined]
    vm = make_results_vm(client)
    await vm.load("q-1")

    assert not await vm.open_s3_location()

    assert vm.location_error_text is not None
    assert "credentials expired" not in vm.location_error_text
    assert "S3 result location" not in vm.location_error_text
