from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from textual.widgets import Button, DataTable, Static, TextArea

from aws_tui.app import AwsTuiApp
from aws_tui.composition import AppContext, build_app_context
from aws_tui.domain.data_catalog import TableRef
from aws_tui.domain.filesystem import ProviderError
from aws_tui.domain.query import QueryExecutionRef, QueryState, ResultColumn, ResultPage
from aws_tui.infra.keymap_store import KeymapStore
from aws_tui.services.athena import AthenaService
from aws_tui.ui.widgets.athena.page import AthenaPage
from aws_tui.ui.widgets.context_picker import ContextPicker
from aws_tui.ui.widgets.service_tab_strip import ServiceTabStrip
from aws_tui.vm.athena.page_vm import AthenaPageVM
from tests.helpers import drain_workers, focus_and_settle, seed_athena_sql, wait_until
from tests.integration.test_glue_page import open_service
from tests.unit.vm.athena.test_page_vm import PageClient

_MAX_SETTLE_ROUNDS = 20


async def _settle_page(app: AwsTuiApp, page: AthenaPage) -> None:
    """Run the page's queued repaints, and the work they start, until none is left.

    The page paints view-model changes from after-refresh callbacks, which run in
    order, so one queued now runs only after every earlier one. A repaint can start
    a table refresh worker, post a message or queue a further callback, so repeat
    until a round leaves none of them behind. Callers then see a fully painted
    page, and no repaint can run later against a control the test has removed.
    """
    for _ in range(_MAX_SETTLE_ROUNDS):
        await drain_workers(app)
        await page.wait_for_refresh()
        if (
            not app.screen._callbacks
            and all(node.message_queue_size == 0 for node in page.walk_children(with_self=True))
            and all(worker.is_finished for worker in app.workers._workers)
        ):
            return
    raise AssertionError(f"the Athena page was still repainting after {_MAX_SETTLE_ROUNDS} rounds")


@asynccontextmanager
async def _mounted_athena_app(
    tmp_path: Path,
    *,
    keymap: KeymapStore | None = None,
) -> AsyncIterator[tuple[AwsTuiApp, AppContext, AthenaPageVM, PageClient, object]]:
    ctx = build_app_context(
        config_dir=tmp_path / "config",
        cache_dir=tmp_path / "cache",
        demo=True,
    )
    if keymap is not None:
        ctx.keymap_store = keymap
    service = ctx.registry.get("athena")
    assert isinstance(service, AthenaService)
    client = PageClient(connection_name="demo-dev", region="us-east-1")
    service._client_factory = lambda _connection: client  # type: ignore[attr-defined]
    app = AwsTuiApp(ctx)
    try:
        async with app.run_test(size=(120, 40)) as pilot:
            await open_service(ctx, pilot, "athena")
            vm = ctx.root_vm.content_host.current
            assert isinstance(vm, AthenaPageVM)
            await wait_until(
                lambda: any(page.vm is vm and page.is_running for page in app.query(AthenaPage)),
                what="the Athena page mounted for its view model",
            )
            await _settle_page(app, app.query_one(AthenaPage))
            yield app, ctx, vm, client, pilot
    finally:
        with contextlib.suppress(Exception):
            await ctx.root_vm.content_host.shutdown()
        with contextlib.suppress(Exception):
            ctx.root_vm.dispose()
        ctx.log_sink.close()


def test_athena_is_registered_after_glue_and_is_hidden_from_minio(tmp_path: Path) -> None:
    ctx = build_app_context(
        config_dir=tmp_path / "config",
        cache_dir=tmp_path / "cache",
        demo=True,
    )
    try:
        assert [service.descriptor.id for service in ctx.registry.all()] == [
            "s3",
            "emr-serverless",
            "glue",
            "athena",
        ]
        minio = next(
            connection
            for connection in ctx.connection_resolver.list()
            if connection.kind == "s3-compatible"
        )
        assert not ctx.registry.get("athena").supports(minio)
    finally:
        ctx.root_vm.dispose()
        ctx.log_sink.close()


@pytest.mark.asyncio
async def test_real_app_mounts_editor_results_and_explicit_entry_focuses_editor(
    tmp_path: Path,
) -> None:
    async with _mounted_athena_app(tmp_path) as (app, ctx, vm, _client, pilot):
        page = app.query_one("#content-athena-page", AthenaPage)
        app.focus_active_service_pane()
        await wait_until(
            lambda: app.focused is page.query_one("#athena-editor", TextArea),
            what="Athena editor to receive focus",
        )

        assert ctx.root_vm.content_host.current_id == "athena"
        assert app.focused is page.query_one("#athena-editor", TextArea)
        editor = page.query_one("#athena-editor", TextArea)
        await seed_athena_sql(pilot, vm.query, editor, "SELECT 1")
        await pilot.press("tab")
        assert page.query_one("#athena-execute", Button).has_focus
        await pilot.press("shift+tab")
        assert editor.has_focus
        await page.action_select_view("results")
        assert page.query_one(DataTable)
        assert vm.active_view == "results"


@pytest.mark.asyncio
async def test_shift_arrows_select_lines_in_the_athena_editor(tmp_path: Path) -> None:
    """Shift+Up/Down select text in the SQL editor instead of marking file rows."""
    async with _mounted_athena_app(tmp_path) as (app, _ctx, vm, _client, pilot):
        page = app.query_one("#content-athena-page", AthenaPage)
        editor = page.query_one("#athena-editor", TextArea)
        await focus_and_settle(editor)
        await seed_athena_sql(pilot, vm.query, editor, "SELECT 1\nFROM t\nWHERE x = 1")
        editor.move_cursor((0, 0))

        await pilot.press("shift+down")
        await wait_until(
            lambda: editor.selected_text == "SELECT 1\n",
            what="Shift+Down to select the first line in the SQL editor",
        )
        await pilot.press("shift+down", "shift+up")
        await wait_until(
            lambda: editor.selected_text == "SELECT 1\n",
            what="Shift+Up to shrink the selection again",
        )
        assert editor.has_focus


@pytest.mark.asyncio
async def test_enter_replaces_the_selected_sql_with_a_new_line(tmp_path: Path) -> None:
    """Enter in the SQL editor replaces the selection, as in any text editor."""
    from textual.widgets.text_area import Selection

    async with _mounted_athena_app(tmp_path) as (app, _ctx, vm, _client, pilot):
        page = app.query_one("#content-athena-page", AthenaPage)
        editor = page.query_one("#athena-editor", TextArea)
        await focus_and_settle(editor)
        await seed_athena_sql(pilot, vm.query, editor, "SELECT 1 FROM t")
        editor.selection = Selection((0, 8), (0, 15))

        await pilot.press("enter")
        await wait_until(
            lambda: editor.text == "SELECT 1\n",
            what="Enter to replace the selected SQL with a new line",
        )
        assert editor.selection == Selection.cursor((1, 0))


@pytest.mark.asyncio
async def test_printable_selector_keys_remain_athena_editor_input(
    tmp_path: Path,
) -> None:
    async with _mounted_athena_app(tmp_path) as (app, _ctx, _vm, _client, pilot):
        page = app.query_one("#content-athena-page", AthenaPage)
        editor = page.query_one("#athena-editor", TextArea)
        editor.text = ""
        await focus_and_settle(editor)

        await pilot.press("W", "C", "D", "F", "G")
        await wait_until(
            lambda: (
                (editor.text == "WCDFG")
                and (editor.has_focus)
                and (all(not picker.is_open for picker in page.query(ContextPicker)))
            ),
            what="selector letters to appear in the focused SQL editor",
        )

        assert editor.text == "WCDFG"
        assert editor.has_focus
        assert all(not picker.is_open for picker in page.query(ContextPicker))


@pytest.mark.asyncio
async def test_results_retry_keeps_button_error_visible_until_success(
    tmp_path: Path,
) -> None:
    async with _mounted_athena_app(tmp_path) as (app, _ctx, vm, client, pilot):
        first_page = ResultPage(
            (ResultColumn("value", "varchar", "NULLABLE"),),
            (("one",),),
            "results-next",
        )
        second_page = ResultPage(
            (ResultColumn("value", "varchar", "NULLABLE"),),
            (("two",),),
            None,
        )
        should_fail = True
        block_request = False
        request_started = asyncio.Event()
        release_request = asyncio.Event()

        async def get_results_page(
            _execution_id: str,
            *,
            start_token: str | None = None,
        ) -> ResultPage:
            if start_token is None:
                return first_page
            request_started.set()
            if block_request:
                await release_request.wait()
            if should_fail:
                raise ProviderError("temporary failure")
            return second_page

        client.get_results_page = get_results_page  # type: ignore[method-assign]
        await vm.results.load("q-results")
        await vm.select_view("results")
        await pilot.pause()
        button = app.query_one("#athena-more-results", Button)

        await vm.results.load_more()
        await wait_until(
            lambda: (
                button.has_class("-error") and button.tooltip == "Athena results request failed"
            ),
            what="results pager to display its error",
        )
        assert vm.results.error_text == "Athena results request failed"
        await wait_until(lambda: button.has_class("-error"), what="results button error class")
        assert button.tooltip == "Athena results request failed"

        block_request = True
        request_started.clear()
        retry = asyncio.create_task(vm.results.load_more())
        await request_started.wait()
        # Deliver loading notifications before checking that the prior error stays visible.
        await pilot.pause()

        assert vm.results.is_loading_more
        assert vm.results.error_text == "Athena results request failed"
        await wait_until(lambda: button.has_class("-error"), what="results button error class")
        assert button.tooltip == "Athena results request failed"

        release_request.set()
        await retry
        # Deliver failed-retry notifications before checking that the error stays visible.
        await pilot.pause()

        assert not vm.results.is_loading_more
        assert vm.results.error_text == "Athena results request failed"
        await wait_until(lambda: button.has_class("-error"), what="results button error class")
        assert button.tooltip == "Athena results request failed"

        should_fail = False
        release_request.clear()
        request_started.clear()
        retry = asyncio.create_task(vm.results.load_more())
        await request_started.wait()
        # Deliver loading notifications before checking that the prior error stays visible.
        await pilot.pause()

        assert vm.results.is_loading_more
        assert vm.results.error_text == "Athena results request failed"
        await wait_until(lambda: button.has_class("-error"), what="results button error class")
        assert button.tooltip == "Athena results request failed"

        release_request.set()
        await retry
        await wait_until(
            lambda: not button.has_class("-error") and button.tooltip == "Load more result rows",
            what="successful results retry to clear the button error and tooltip",
        )

        assert vm.results.error_text is None
        await wait_until(
            lambda: not button.has_class("-error"), what="results button error cleared"
        )
        assert button.tooltip == "Load more result rows"


@pytest.mark.asyncio
async def test_printable_app_bindings_do_not_shadow_sql_editor_input(tmp_path: Path) -> None:
    async with _mounted_athena_app(tmp_path) as (app, _ctx, vm, _client, pilot):
        editor = app.query_one("#athena-editor", TextArea)
        await focus_and_settle(editor)

        await pilot.press(*tuple("select"))
        await pilot.press("space", "1", "comma", "space", "2")
        await wait_until(
            lambda: (
                (editor.text == "select 1, 2")
                and (vm.query.sql == "select 1, 2")
                and (vm.active_view == "query")
            ),
            what="typed SQL to reach both editor and query model",
        )

        assert editor.text == "select 1, 2"
        assert vm.query.sql == "select 1, 2"
        assert vm.active_view == "query"
        await pilot.press("enter")
        assert editor.text == "select 1, 2\n"
        await pilot.press("backspace")
        assert editor.text == "select 1, 2"

        editor.text = "abc"
        editor.move_cursor((0, 3))
        await pilot.press("left")
        await pilot.press("x")
        assert editor.text == "abxc"


@pytest.mark.asyncio
async def test_real_app_allows_tab_strip_arrow_navigation(tmp_path: Path) -> None:
    async with _mounted_athena_app(tmp_path) as (app, _ctx, vm, _client, pilot):
        tabs = app.query_one("#athena-view-tabs", ServiceTabStrip)
        await focus_and_settle(tabs)

        await pilot.press("right")
        await wait_until(
            lambda: vm.active_view == "history",
            what="Athena history tab to activate",
        )

        assert vm.active_view == "history"


@pytest.mark.asyncio
async def test_real_app_routes_tabs_execute_cancel_and_lazy_views(tmp_path: Path) -> None:
    async with _mounted_athena_app(tmp_path) as (app, _ctx, vm, client, pilot):
        editor = app.query_one("#athena-editor", TextArea)
        await seed_athena_sql(pilot, vm.query, editor, "SELECT 1")
        await focus_and_settle(editor)
        await pilot.pause()

        await pilot.press("ctrl+enter")
        await drain_workers(app)
        assert client.start_calls

        await focus_and_settle(app.query_one("#athena-view-tabs", ServiceTabStrip))
        await pilot.press("2")
        await wait_until(
            lambda: (vm.active_view == "history") and (client.history_calls == [("primary", None)]),
            what="Athena history tab to load its first page",
        )
        assert vm.active_view == "history"
        assert client.history_calls == [("primary", None)]

        await pilot.press("4")
        await wait_until(
            lambda: (
                (vm.active_view == "saved")
                and (client.named_calls == [("primary", None)])
                and (client.prepared_calls == [("primary", None)])
            ),
            what="Athena saved tab to load named and prepared queries",
        )
        assert vm.active_view == "saved"
        assert client.named_calls == [("primary", None)]
        assert client.prepared_calls == [("primary", None)]

        vm.query._execution_ref = QueryExecutionRef(  # type: ignore[attr-defined]
            "owned-running",
            "demo-dev",
            "us-east-1",
            "primary",
        )
        vm.query._state = QueryState.RUNNING  # type: ignore[attr-defined]
        vm.query._busy = True  # type: ignore[attr-defined]
        vm.query._owns_active_query = True  # type: ignore[attr-defined]
        await focus_and_settle(app.query_one("#athena-view-tabs", ServiceTabStrip))
        await pilot.press("escape")
        await drain_workers(app)
        assert vm.query.owns_active_query is False
        assert client.stop_calls == ["owned-running"]


@pytest.mark.asyncio
@pytest.mark.parametrize("picker_id", ["athena-workgroup", "athena-catalog", "athena-database"])
async def test_escape_on_a_focused_closed_selector_stops_the_running_query(
    tmp_path: Path, picker_id: str
) -> None:
    """A closed selector's own close binding took Esc, so the running query went on."""
    async with _mounted_athena_app(tmp_path) as (app, _ctx, vm, client, pilot):
        vm.query._execution_ref = QueryExecutionRef(  # type: ignore[attr-defined]
            "owned-running",
            "demo-dev",
            "us-east-1",
            "primary",
        )
        vm.query._state = QueryState.RUNNING  # type: ignore[attr-defined]
        vm.query._busy = True  # type: ignore[attr-defined]
        vm.query._owns_active_query = True  # type: ignore[attr-defined]
        picker = app.query_one(f"#{picker_id}", ContextPicker)
        await focus_and_settle(picker)
        assert not picker.is_open
        await pilot.press("escape")
        await drain_workers(app)
        await wait_until(
            lambda: client.stop_calls == ["owned-running"],
            what="Esc on the closed selector stops the running query",
        )
        assert vm.query.owns_active_query is False
        assert not picker.is_open


@pytest.mark.asyncio
async def test_a_second_run_press_while_a_query_runs_does_not_restart_it(tmp_path: Path) -> None:
    """A second Run press replaced the execute worker, which cancelled the running query.

    The first query was stopped and a second, billed one started.
    """
    async with _mounted_athena_app(tmp_path) as (app, _ctx, vm, client, pilot):
        polled, release = asyncio.Event(), asyncio.Event()
        original_detail = client.get_query_execution

        async def still_running(execution_id: str):  # type: ignore[no-untyped-def]
            if execution_id.startswith("q-app-"):
                polled.set()
                await release.wait()
            return await original_detail(execution_id)

        client.get_query_execution = still_running  # type: ignore[method-assign]
        editor = app.query_one("#athena-editor", TextArea)
        await seed_athena_sql(pilot, vm.query, editor, "SELECT 1")
        await focus_and_settle(editor)
        try:
            await pilot.press("ctrl+enter")
            await wait_until(polled.is_set, what="the first query is running")
            await pilot.press("ctrl+enter")
            await pilot.pause()
            await pilot.pause()
            assert len(client.start_calls) == 1
            assert client.stop_calls == []
        finally:
            release.set()
            await drain_workers(app)
        assert len(client.start_calls) == 1
        assert client.stop_calls == []
        assert vm.query.state is QueryState.SUCCEEDED


@pytest.mark.asyncio
async def test_athena_command_hints_follow_live_command_and_pager_state(
    tmp_path: Path,
) -> None:
    async with _mounted_athena_app(tmp_path) as (app, ctx, vm, _client, pilot):

        def hint_enabled(action_id: str) -> bool:
            return next(
                hint.enabled
                for hint in ctx.root_vm.chrome.hint_legend.actions
                if hint.action_id == action_id
            )

        assert not hint_enabled("athena.execute")
        assert not hint_enabled("athena.cancel")
        assert not hint_enabled("athena.load_more")

        editor = app.query_one("#athena-editor", TextArea)
        await seed_athena_sql(pilot, vm.query, editor, "SELECT 1")
        assert hint_enabled("athena.execute")

        await seed_athena_sql(pilot, vm.query, editor, "DELETE FROM events")
        assert not hint_enabled("athena.execute")

        vm.query._execution_ref = QueryExecutionRef(  # type: ignore[attr-defined]
            "owned-running",
            "demo-dev",
            "us-east-1",
            "primary",
        )
        vm.query._busy = True  # type: ignore[attr-defined]
        vm.query._owns_active_query = True  # type: ignore[attr-defined]
        vm.query._publish("is_executing")  # type: ignore[attr-defined]
        vm.query._publish("owns_active_query")  # type: ignore[attr-defined]
        await wait_until(
            lambda: (not hint_enabled("athena.execute")) and (hint_enabled("athena.cancel")),
            what="query execution hints to reflect the running query",
        )
        assert not hint_enabled("athena.execute")
        assert hint_enabled("athena.cancel")

        vm.query._busy = False  # type: ignore[attr-defined]
        vm.query._owns_active_query = False  # type: ignore[attr-defined]
        vm.query._execution_ref = None  # type: ignore[attr-defined]
        vm.query._publish("is_executing")  # type: ignore[attr-defined]
        await wait_until(
            lambda: not hint_enabled("athena.cancel"),
            what="query cancel hint to disable after execution ends",
        )
        assert not hint_enabled("athena.cancel")

        vm._workgroup_pager._current_token = "workgroups-next"  # type: ignore[attr-defined]
        vm._notify_context_lists()  # type: ignore[attr-defined]
        app.query_one("#athena-more-workgroups").focus()
        await wait_until(
            lambda: hint_enabled("athena.load_more"),
            what="workgroup load-more hint to enable",
        )
        assert hint_enabled("athena.load_more")

        workgroup_worker = vm._workgroup_list.worker  # type: ignore[attr-defined]
        vm._begin_loading_more(  # type: ignore[attr-defined]
            "workgroups",
            workgroup_worker,
        )
        await wait_until(
            lambda: not hint_enabled("athena.load_more"),
            what="workgroup load-more hint to disable during loading",
        )
        assert not hint_enabled("athena.load_more")
        vm._finish_loading_more(  # type: ignore[attr-defined]
            "workgroups",
            workgroup_worker,
        )


@pytest.mark.asyncio
async def test_athena_insert_hint_tracks_typed_clipboard_and_source(
    tmp_path: Path,
) -> None:
    async with _mounted_athena_app(tmp_path) as (_app, ctx, vm, _client, _pilot):

        def insert_enabled() -> bool:
            return next(
                hint.enabled
                for hint in ctx.root_vm.chrome.hint_legend.actions
                if hint.action_id == "athena.insert_table_ref"
            )

        assert not insert_enabled()

        ctx.table_clipboard_vm.copy_command.execute(
            TableRef(
                "AwsDataCatalog",
                "events",
                "sessions",
                vm.context.connection_name,
                vm.context.region,
            )
        )
        await wait_until(
            lambda: insert_enabled(),
            what="insert-table hint to enable for the copied table",
        )
        assert insert_enabled()

        ctx.table_clipboard_vm.copy_command.execute(
            TableRef(
                "AwsDataCatalog",
                "events",
                "sessions",
                "another-profile",
                "us-west-2",
            )
        )
        await wait_until(
            lambda: not insert_enabled(),
            what="insert-table hint to disable for a different source",
        )
        assert not insert_enabled()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error_attribute", "state_attribute"),
    [
        ("workgroup_detail_error", "workgroup_detail_state"),
        ("catalog_error", "catalogs_state"),
        ("database_error", "databases_state"),
    ],
)
async def test_query_refresh_recovers_detail_without_remounting_athena_page(
    tmp_path: Path,
    error_attribute: str,
    state_attribute: str,
) -> None:
    async with _mounted_athena_app(tmp_path) as (app, ctx, vm, client, _pilot):
        page = app.query_one("#content-athena-page", AthenaPage)
        source_header = page.query_one("#athena-source-header")
        setattr(client, error_attribute, ProviderError("temporary failure"))

        await vm.select_workgroup("analysts")

        assert vm.context.workgroup == "analysts"
        assert vm.context.database == ""
        assert getattr(vm, state_attribute).name == "ERROR"

        setattr(client, error_attribute, None)
        await app.action_refresh()
        await wait_until(
            lambda: (
                (ctx.root_vm.content_host.current is vm)
                and (app.query_one("#content-athena-page", AthenaPage) is page)
                and (page.query_one("#athena-source-header") is source_header)
                and (vm.context.workgroup == "analysts")
                and (vm.context.catalog == "AwsDataCatalog")
                and (vm.context.database == "events")
                and (client.workgroup_detail_calls[-2:] == ["analysts", "analysts"])
            ),
            what="Athena workgroup refresh to restore the catalog and database",
        )

        assert ctx.root_vm.content_host.current is vm
        assert app.query_one("#content-athena-page", AthenaPage) is page
        assert page.query_one("#athena-source-header") is source_header
        assert vm.context.workgroup == "analysts"
        assert vm.context.catalog == "AwsDataCatalog"
        assert vm.context.database == "events"
        assert client.workgroup_detail_calls[-2:] == ["analysts", "analysts"]


@pytest.mark.asyncio
async def test_recovered_context_pager_clears_error_styling_tooltip_and_hint(
    tmp_path: Path,
) -> None:
    async with _mounted_athena_app(tmp_path) as (app, ctx, vm, client, _pilot):
        page = app.query_one("#content-athena-page", AthenaPage)
        button = app.query_one("#athena-more-workgroups", Button)

        def hint_enabled(action_id: str) -> bool:
            return next(
                hint.enabled
                for hint in ctx.root_vm.chrome.hint_legend.actions
                if hint.action_id == action_id
            )

        vm._workgroup_pager._current_token = "workgroups-next"  # type: ignore[attr-defined]
        vm._notify_context_lists()  # type: ignore[attr-defined]
        client.workgroup_error = ProviderError("temporary failure")
        original_page = client.list_workgroups_page
        request_started = asyncio.Event()
        release_request = asyncio.Event()

        async def fail_after_loading_projection(
            *, start_token: str | None = None
        ) -> tuple[list[object], str | None]:
            request_started.set()
            await release_request.wait()
            return await original_page(start_token=start_token)

        client.list_workgroups_page = fail_after_loading_projection  # type: ignore[method-assign]
        await focus_and_settle(button)
        load_task = asyncio.create_task(page.action_load_more())
        try:
            await wait_until(request_started.is_set, what="workgroup request to start")
            await wait_until(
                lambda: button.disabled and not button.has_focus,
                what="busy pager to disable its button and release focus",
            )
        finally:
            release_request.set()
            await load_task
        await wait_until(
            lambda: (
                (button.has_class("-error")) and (button.tooltip == "Athena context request failed")
            ),
            what="workgroup pager to render the request error",
        )

        assert button.has_class("-error")
        assert button.tooltip == "Athena context request failed"

        client.workgroup_error = None

        async def retry_page(
            *,
            start_token: str | None = None,
        ) -> tuple[list[object], str | None]:
            assert start_token == "workgroups-next"
            return list(client.workgroups), "workgroups-after-retry"

        client.list_workgroups_page = retry_page  # type: ignore[method-assign]
        # Busy buttons release focus; restore the routing target for the retry.
        await focus_and_settle(button)
        await page.action_load_more()
        # The load-more hint describes the focused pager after recovery.
        await focus_and_settle(button)
        await wait_until(
            lambda: (
                (vm.workgroups_state.name == "IDLE")
                and (vm.workgroups_error_text is None)
                and (not button.has_class("-error"))
                and (button.tooltip == "Load more workgroups")
                and (hint_enabled("athena.load_more"))
            ),
            what="workgroup retry to clear the error styling and enable the hint",
        )

        assert vm.workgroups_state.name == "IDLE"
        assert vm.workgroups_error_text is None
        assert not button.has_class("-error")
        assert button.tooltip == "Load more workgroups"
        assert hint_enabled("athena.load_more")


@pytest.mark.asyncio
async def test_configured_athena_rebindings_replace_defaults(tmp_path: Path) -> None:
    keymap = KeymapStore(
        overlay={
            "glue.compare_tables": [],
            "athena.query": "7",
            "athena.history": "8",
            "athena.results": "9",
            "athena.saved": "0",
            "athena.execute": "ctrl+x",
            "athena.cancel": "ctrl+g",
            "athena.load_more": "ctrl+l",
        }
    )
    async with _mounted_athena_app(
        tmp_path,
        keymap=keymap,
    ) as (app, _ctx, vm, client, pilot):
        assert tuple(
            str(app.query_one(f"#athena-tab-{view}", Static).render())
            for view in ("query", "history", "results", "saved")
        ) == ("7 query", "8 history", "9 results", "0 saved")

        await focus_and_settle(app.query_one("#athena-view-tabs", ServiceTabStrip))
        await pilot.press("8")
        await wait_until(
            lambda: vm.active_view == "history",
            what="rebound history shortcut to activate history",
        )
        assert vm.active_view == "history"

        await pilot.press("2")
        # Deliver the old shortcut before checking that the selected view stays unchanged.
        await pilot.pause()
        assert vm.active_view == "history"

        await pilot.press("7")
        app.query_one("#athena-editor", TextArea).text = "SELECT 7"
        await pilot.press("ctrl+x")
        await wait_until(
            lambda: bool(client.start_calls) and client.start_calls[-1][0] == "SELECT 7",
            what="rebound execution shortcut to submit SELECT 7",
        )
        assert client.start_calls[-1][0] == "SELECT 7"

        load_calls = 0

        async def load_more() -> None:
            nonlocal load_calls
            load_calls += 1

        vm.history.load_more = load_more  # type: ignore[method-assign]
        await app.query_one(AthenaPage).action_select_view("history")
        # No focus step: ``AthenaLoadMoreButton`` sets ``display = False`` until
        # there is another page, so the ``.focus()`` that used to sit here was
        # always a no-op. The binding under test is app-level -- that is the
        # point of the assertion below, that the rebound ``ctrl+l`` fires and
        # the default ``l`` no longer does.
        await pilot.press("ctrl+l")
        await wait_until(
            lambda: load_calls == 1,
            what="rebound load-more shortcut to dispatch once",
        )
        assert load_calls == 1
        await pilot.press("l")
        # Deliver the old shortcut before checking that no extra load was dispatched.
        await pilot.pause()
        assert load_calls == 1


@pytest.mark.asyncio
async def test_real_app_shutdown_awaits_athena_before_dispose(tmp_path: Path) -> None:
    async with _mounted_athena_app(tmp_path) as (_app, ctx, vm, _client, _pilot):
        events: list[str] = []
        original_shutdown = vm.shutdown
        original_dispose = vm.dispose

        async def shutdown() -> None:
            events.append("shutdown-start")
            await original_shutdown()
            events.append("shutdown-end")

        def dispose() -> None:
            events.append("dispose")
            original_dispose()

        vm.shutdown = shutdown  # type: ignore[method-assign]
        vm.dispose = dispose  # type: ignore[method-assign]

        await ctx.root_vm.content_host.set_content(None, service_id=None)

        assert events == ["shutdown-start", "shutdown-end", "dispose"]


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["keyboard", "click"])
async def test_saved_open_in_editor_moves_focus_to_the_sql_editor(tmp_path: Path, how: str) -> None:
    """Open in editor kept the Saved view's focus slot after the switch to Query.

    The Query view has no such slot, so the page moved focus to the nearest
    slot in its order, the navigation rail, instead of the SQL editor.
    """
    from aws_tui.vm.chrome.focus_coordinator_vm import FocusSlot

    async with _mounted_athena_app(tmp_path) as (app, ctx, vm, _client, pilot):
        page = app.query_one("#content-athena-page", AthenaPage)
        await vm.select_workgroup("analysts")
        await page.action_select_view("saved")
        await vm.select_named_query("named-1")
        saved = page.query_one("#athena-saved-view")
        button = page.query_one("#athena-open-editor", Button)
        await wait_until(
            lambda: saved.display and not button.disabled, what="Open in editor enabled"
        )
        if how == "keyboard":
            await focus_and_settle(button)
            await pilot.press("enter")
        else:
            await pilot.click("#athena-open-editor")
        editor = page.query_one("#athena-editor", TextArea)
        await wait_until(
            lambda: vm.active_view == "query" and editor.text == "SELECT count(*) FROM events",
            what="the saved SQL in the editor",
        )
        await wait_until(lambda: app.focused is editor, what="focus on the SQL editor")
        await drain_workers(app)
        await page.wait_for_refresh()
        assert app.focused is editor
        assert ctx.focus_coordinator.focused_slot is FocusSlot.ATHENA_PRIMARY
