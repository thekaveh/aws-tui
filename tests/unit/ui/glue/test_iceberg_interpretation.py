"""Real mounted Iceberg flows show bounded plans before provider admission."""

from __future__ import annotations

from xml.etree import ElementTree

import pytest

from aws_tui.ui.widgets.glue.iceberg_view import GlueIcebergView
from tests.helpers import drain_workers, wait_until
from tests.unit.ui.glue.test_iceberg_view import _build_vm, _GlueIcebergApp


def painted_text(app):
    return " ".join(
        "".join(node.itertext()).replace("\xa0", " ")
        for node in ElementTree.fromstring(app.export_screenshot()).iter()
        if node.tag.endswith("}text") and node.get("clip-path")
    )


@pytest.mark.parametrize(
    ("collection", "request_limit"),
    [
        ("snapshots", 101),
        ("history", 101),
        ("manifests", 501),
        ("files", 1001),
        ("partitions", 501),
        ("refs", 101),
    ],
)
@pytest.mark.parametrize("size", [(80, 24), (120, 40)])
async def test_initial_and_retry_read_have_visible_bounded_plan_before_provider(
    collection, request_limit, size
):
    vm, source = _build_vm()
    await vm.setup()
    app = _GlueIcebergApp(vm)
    observed = []
    original = source._load

    async def checked(view, ref):
        text = painted_text(app)
        observed.append((view, f"LIMIT {request_limit}" in text, "Athena" in text))
        assert "scan bytes or cost" in text
        return await original(view, ref)

    source._load = checked
    try:
        async with app.run_test(size=size) as pilot:
            await pilot.pause()
            assert app.query_one(GlueIcebergView).display
            await pilot.click(f"#glue-iceberg-tab-{collection}")
            await wait_until(lambda: len(source.calls) == 1, what="planned metadata read admitted")
            await drain_workers(app)
            assert observed == [(collection, True, True)]
            assert await vm.catalog.iceberg.retry()
            assert observed == [(collection, True, True)] * 2
    finally:
        await vm.shutdown()
        vm.dispose()


@pytest.mark.parametrize("size", [(80, 24), (120, 40)])
async def test_keyboard_only_snapshot_detail_pin_and_comparison_do_not_query(size):
    from textual.widgets import TextArea

    from aws_tui.vm.file_manager.pane_vm import PaneState

    vm, source = _build_vm()
    await vm.setup()

    class InfoApp(_GlueIcebergApp):
        # Match the real App's modal-first Enter routing. The base fixture
        # deliberately routes every Enter to GluePage (which cannot own a modal).
        def action_activate_enter(self):
            from aws_tui.ui.widgets.glue.iceberg_info import IcebergInfoModal

            if isinstance(self.screen, IcebergInfoModal):
                self.screen.action_commit_focused()
            else:
                super().action_activate_enter()

    app = InfoApp(vm)
    try:
        async with app.run_test(size=size) as pilot:
            # Reach the snapshots tab through actual keyboard traversal.
            for _ in range(35):
                if getattr(app.focused, "id", None) == "glue-iceberg-tab-snapshots":
                    break
                await pilot.press("tab")
            assert app.focused.id == "glue-iceberg-tab-snapshots"
            await pilot.press("enter")
            await wait_until(
                lambda: vm.catalog.iceberg.state is PaneState.IDLE, what="snapshots loaded"
            )
            await drain_workers(app)
            # Select A from the table, then reach Info without a mouse.
            for _ in range(30):
                if getattr(app.focused, "id", None) == "glue-iceberg-table":
                    break
                await pilot.press("tab")
            assert app.focused.id == "glue-iceberg-table"
            await pilot.press("home")
            a = vm.catalog.iceberg.selected_snapshot_id
            assert a is not None
            calls = list(source.calls)
            for _ in range(10):
                if getattr(app.focused, "id", None) == "glue-iceberg-info":
                    break
                await pilot.press("tab")
            assert app.focused.id == "glue-iceberg-info"
            await pilot.press("enter")
            await pilot.pause()
            body = app.screen.query_one("#iceberg-info-body", TextArea)
            assert "Historical snapshot summary" in body.text
            assert "added-records" in body.text
            assert "Raw" in body.text
            assert "Committed" in body.text
            assert "Parent" in body.text
            await pilot.press("down", "enter")  # Pin selected snapshot as A.
            assert vm.catalog.iceberg.comparison_snapshot_id == a
            await pilot.press("escape")
            for _ in range(30):
                if getattr(app.focused, "id", None) == "glue-iceberg-table":
                    break
                await pilot.press("shift+tab")
            assert app.focused.id == "glue-iceberg-table"
            await pilot.press("down")
            b = vm.catalog.iceberg.selected_snapshot_id
            assert b is not None
            assert b != a
            for _ in range(10):
                if getattr(app.focused, "id", None) == "glue-iceberg-info":
                    break
                await pilot.press("tab")
            await pilot.press("enter")
            await pilot.pause()
            await pilot.press("down", "down", "enter")
            body = app.screen.query_one("#iceberg-info-body", TextArea)
            assert f"A: {a}" in body.text
            assert f"B: {b}" in body.text
            assert "B - A" in body.text
            assert "+0 records" in body.text
            assert "Ancestry" in body.text
            assert source.calls == calls
            await pilot.press("tab", "end", "home", "escape")
    finally:
        await vm.shutdown()
        vm.dispose()


@pytest.mark.parametrize("collection", ["files", "partitions", "refs"])
async def test_current_and_reference_info_keep_raw_values_without_another_read(collection):
    from dataclasses import replace

    from textual.widgets import TextArea

    from aws_tui.ui.widgets.glue.iceberg_info import IcebergInfoModal
    from aws_tui.vm.file_manager.pane_vm import PaneState

    vm, source = _build_vm()
    source.files = (replace(source.files[0], content=999),)
    await vm.setup()
    app = _GlueIcebergApp(vm)
    try:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.click("#glue-iceberg-tab-snapshots")
            await wait_until(
                lambda: vm.catalog.iceberg.state is PaneState.IDLE, what="snapshot loaded"
            )
            await drain_workers(app)
            vm.catalog.iceberg.select_snapshot(41)
            assert vm.catalog.iceberg.pin_comparison_snapshot()
            await pilot.click(f"#glue-iceberg-tab-{collection}")
            await wait_until(
                lambda: vm.catalog.iceberg.state is PaneState.IDLE, what="metadata loaded"
            )
            await drain_workers(app)
            calls = list(source.calls)
            await pilot.click("#glue-iceberg-info")
            await pilot.pause()
            assert isinstance(app.screen, IcebergInfoModal)
            text = app.screen.query_one(TextArea).text
            if collection == "refs":
                assert "Raw:" in text
                assert "reference" in text.lower()
            else:
                assert "CURRENT observations" in text
                assert "Historical snapshot A: 41" in text
                assert "Sample: 1" in text
                observed = vm.catalog.iceberg.observed_at_for(collection)
                assert f"Observed: {observed.isoformat()}" in text
                if collection == "files":
                    assert "999 · unknown" in text
            assert source.calls == calls
            # A background table/context transition must retire the captured dialog.
            from aws_tui.domain.data_catalog import TableFormat
            from tests.unit.vm.glue.test_iceberg_vm import OTHER_REF

            await vm.catalog.iceberg.bind_table(OTHER_REF, table_format=TableFormat.ICEBERG)
            await pilot.pause()
            assert not isinstance(app.screen, IcebergInfoModal)
    finally:
        await vm.shutdown()
        vm.dispose()


async def test_hidden_mounted_metadata_pane_cannot_admit_a_read():
    vm, source = _build_vm()
    await vm.setup()
    app = _GlueIcebergApp(vm)
    try:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            view = app.query_one(GlueIcebergView)
            view.parent.display = False
            assert not await vm.catalog.iceberg.select_view("snapshots")
            assert source.calls == []
    finally:
        await vm.shutdown()
        vm.dispose()


@pytest.mark.parametrize("collection", ["files", "partitions"])
async def test_empty_current_observation_is_reachable(collection):
    from textual.widgets import TextArea

    from aws_tui.vm.file_manager.pane_vm import PaneState

    vm, source = _build_vm()
    setattr(source, collection, ())
    await vm.setup()
    app = _GlueIcebergApp(vm)
    try:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.click(f"#glue-iceberg-tab-{collection}")
            await wait_until(
                lambda: vm.catalog.iceberg.observed_at_for(collection) is not None,
                what="empty observation completed",
            )
            assert vm.catalog.iceberg.state is PaneState.EMPTY
            await drain_workers(app)
            assert app.query_one(GlueIcebergView).info_available
            await pilot.click("#glue-iceberg-info")
            text = app.screen.query_one(TextArea).text
            assert "Sample: 0" in text
            assert "Min: unknown" in text
    finally:
        await vm.shutdown()
        vm.dispose()


async def test_raw_file_codes_cover_all_fetched_rows_before_local_pagination():
    from dataclasses import replace

    from textual.widgets import TextArea

    vm, source = _build_vm()
    source.files = tuple(
        replace(source.files[0], file_path=f"s3://bucket/{i:03}", content=999 if i == 59 else 0)
        for i in range(60)
    )
    await vm.setup()
    app = _GlueIcebergApp(vm)
    try:
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.click("#glue-iceberg-tab-files")
            await wait_until(lambda: vm.catalog.iceberg.fetched_count == 60, what="60files fetched")
            await drain_workers(app)
            assert len(vm.catalog.iceberg.items) == 50
            await pilot.click("#glue-iceberg-info")
            text = app.screen.query_one(TextArea).text
            assert "Sample: 60" in text
            assert "999 · unknown" in text
    finally:
        await vm.shutdown()
        vm.dispose()


async def test_info_invalidated_before_compose_cannot_render_or_call_captured_metadata():
    from aws_tui.ui.widgets.glue.iceberg_info import IcebergInfoModal

    vm, source = _build_vm()
    await vm.setup()
    await vm.catalog.iceberg.select_view("snapshots")
    app = _GlueIcebergApp(vm)
    try:
        async with app.run_test(size=(80, 24)) as pilot:
            await wait_until(
                lambda: vm.catalog.iceberg.selected_snapshot_id is not None,
                what="preloaded snapshot selected",
            )
            calls = list(source.calls)
            view = app.query_one(GlueIcebergView)
            view.show_info()
            vm.catalog.iceberg.clear_table()
            await pilot.pause()
            assert not isinstance(app.screen, IcebergInfoModal)
            assert source.calls == calls
    finally:
        await vm.shutdown()
        vm.dispose()


@pytest.mark.parametrize("offset", [5, 100])
async def test_clipped_plan_cannot_admit_a_read(offset):
    from textual.widgets import Static

    vm, source = _build_vm()
    await vm.setup()
    app = _GlueIcebergApp(vm)
    try:
        async with app.run_test(size=(80, 30)) as pilot:
            await pilot.pause()
            app.query_one("#glue-iceberg-footer", Static).styles.offset = (0, offset)
            await pilot.pause()
            assert not await vm.catalog.iceberg.select_view("snapshots")
            assert source.calls == []
    finally:
        await vm.shutdown()
        vm.dispose()


async def test_a_refused_plan_says_why_and_offers_retry():
    """A refused plan left the tab saying "No Iceberg snapshots" with no Retry.

    Nothing was read, but the pane looked like a table without snapshots, and
    the user had no way to read again once the plan could be shown.
    """
    from textual.widgets import Button, Static

    from aws_tui.vm.file_manager.pane_vm import PaneState

    vm, source = _build_vm()
    await vm.setup()
    app = _GlueIcebergApp(vm)
    try:
        async with app.run_test(size=(80, 30)) as pilot:
            await pilot.pause()
            footer = app.query_one("#glue-iceberg-footer", Static)
            footer.styles.offset = (0, 100)
            await pilot.pause()
            iceberg = vm.catalog.iceberg
            assert not await iceberg.select_view("snapshots")
            assert source.calls == []
            status = app.query_one("#glue-iceberg-status", Static)
            retry = app.query_one("#glue-iceberg-retry", Button)
            await wait_until(
                lambda: "plan not visible" in str(status.render()) and retry.display,
                what="the refusal reason and Retry",
            )
            assert "No Iceberg snapshots" not in str(status.render())
            footer.styles.offset = (0, 0)
            await pilot.pause()
            await pilot.click("#glue-iceberg-retry")
            await wait_until(
                lambda: iceberg.state is PaneState.IDLE and len(source.calls) == 1,
                what="the retried read",
            )
            await wait_until(lambda: not retry.display, what="Retry hidden after the read")
    finally:
        await vm.shutdown()
        vm.dispose()


async def test_info_control_label_is_painted_in_full_on_narrow_screen():
    from aws_tui.vm.file_manager.pane_vm import PaneState

    vm, _source = _build_vm()
    await vm.setup()
    app = _GlueIcebergApp(vm)
    try:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.click("#glue-iceberg-tab-snapshots")
            await wait_until(
                lambda: vm.catalog.iceberg.state is PaneState.IDLE, what="snapshot ready"
            )
            await drain_workers(app)
            await pilot.pause()
            assert "Info" in painted_text(app)
    finally:
        await vm.shutdown()
        vm.dispose()


_ALL_VIEWS = ["snapshots", "history", "manifests", "files", "partitions", "refs"]


async def _open_real_iceberg_table(ctx, app, pilot):
    from aws_tui.vm.glue.page_vm import GluePageVM
    from tests.integration.test_glue_athena_navigation import _open_service

    glue = await _open_service(ctx, app, pilot, "glue")
    assert isinstance(glue, GluePageVM)
    await wait_until(lambda: glue.catalog.table_detail is not None, what="first table")
    await glue.select_table("dev_events_iceberg")
    view = app.query_one(GlueIcebergView)
    await wait_until(
        lambda: view.display and view.region.height > 0, what="the Iceberg view laid out"
    )
    return glue


async def _dismiss_toasts(ctx, app):
    from aws_tui.ui.widgets.toast import Toast

    # The startup source toast lies over the detail region at 80x24.
    stack = ctx.root_vm.chrome.toast_stack
    for toast in tuple(stack.toasts):
        stack.dismiss(toast.model.id)
    await wait_until(lambda: not app.query(Toast), what="the toasts dismissed")


async def _wheel_iceberg_view_into_detail_region(ctx, app, pilot):
    from textual import events

    region = app.query_one("#glue-table-detail-region")
    view = app.query_one(GlueIcebergView)
    if region.region.contains_region(view.region):
        return
    await _dismiss_toasts(ctx, app)
    # Pilot 8.2 has no public wheel helper (see test_transfer_viewport). The
    # region's right column is a pane border, which passes the wheel up to it.
    point = (region.region.right - 1, region.region.y + 1)
    await pilot._post_mouse_events([events.MouseScrollDown], offset=point, times=20)
    await wait_until(
        lambda: region.region.contains_region(view.region),
        what="the wheel to bring the whole Iceberg view into the detail region",
    )


@pytest.mark.parametrize("collection", _ALL_VIEWS)
async def test_real_app_at_80_columns_reads_metadata_after_showing_its_plan(tmp_path, collection):
    """At 80 columns the plan's longest line was wider than the footer.

    The footer has 29 cells there, so every read was refused as a clipped plan
    and the tab said "No Iceberg ..." with no way to retry.
    """
    from textual.widgets import Static

    from aws_tui.app import AwsTuiApp
    from aws_tui.composition import build_app_context
    from aws_tui.vm.file_manager.pane_vm import PaneState

    ctx = build_app_context(config_dir=tmp_path / "config", cache_dir=tmp_path / "cache", demo=True)
    app = AwsTuiApp(ctx)
    async with app.run_test(size=(80, 40)) as pilot:
        glue = await _open_real_iceberg_table(ctx, app, pilot)
        view = app.query_one(GlueIcebergView)
        tab = app.query_one(f"#glue-iceberg-tab-{collection}")
        await wait_until(
            lambda: view.display and tab.region.width > 0, what="the Iceberg tabs painted"
        )
        footer = app.query_one("#glue-iceberg-footer", Static)
        assert footer.content_region.width <= 29
        iceberg = glue.catalog.iceberg
        await pilot.click(f"#glue-iceberg-tab-{collection}")
        await wait_until(
            lambda: (
                iceberg.state_for(collection) is PaneState.IDLE
                and bool(getattr(iceberg, collection))
            ),
            what=f"the {collection} rows read after the plan was shown",
        )


@pytest.mark.parametrize("size", [(80, 40), (80, 24)])
async def test_real_app_at_80_columns_reads_files_again_after_a_truncated_read(tmp_path, size):
    """The widest plan line is "Keep 1000, coverage truncated": 29 cells.

    It shows only when files are read again after a read that hit the row cap.
    The footer has 29 cells at 80 columns, so one cell less room or one cell
    more text refuses that read.
    """
    from dataclasses import replace

    from rich.cells import cell_len
    from textual.widgets import Static

    from aws_tui.app import AwsTuiApp
    from aws_tui.composition import build_app_context
    from aws_tui.domain.iceberg import IcebergCoverage, IcebergInspection
    from aws_tui.vm.file_manager.pane_vm import PaneState

    ctx = build_app_context(config_dir=tmp_path / "config", cache_dir=tmp_path / "cache", demo=True)
    app = AwsTuiApp(ctx)
    async with app.run_test(size=size) as pilot:
        glue = await _open_real_iceberg_table(ctx, app, pilot)
        await _wheel_iceberg_view_into_detail_region(ctx, app, pilot)
        footer = app.query_one("#glue-iceberg-footer", Static)
        iceberg = glue.catalog.iceberg
        inspector = iceberg._inspector
        original = inspector.list_files
        plans: list[list[str]] = []

        async def capped_files(ref):
            plans.append(str(footer.render()).splitlines())
            first = (await original(ref)).rows[0]
            rows = tuple(replace(first, file_path=f"{first.file_path}-{i}") for i in range(1000))
            return IcebergInspection(rows, IcebergCoverage("truncated", 1000, "files", ref))

        inspector.list_files = capped_files
        await pilot.click("#glue-iceberg-tab-files")
        await wait_until(
            lambda: (
                iceberg.state_for("files") is PaneState.IDLE
                and iceberg.coverage_for("files") is not None
                and iceberg.coverage_for("files").status == "truncated"
            ),
            what="a files read that hit the row cap",
        )
        assert await iceberg.retry(), "the files read after a capped one was refused"
        assert not iceberg.plan_refused_for("files")
        assert len(plans) == 2
        assert plans[1][1] == "Keep 1000, coverage truncated"
        assert max(map(cell_len, plans[1])) == 29 <= footer.content_region.width


@pytest.mark.parametrize("collection", _ALL_VIEWS)
async def test_real_app_at_80x24_reads_metadata_once_the_wheel_shows_the_iceberg_view(
    tmp_path, collection
):
    """At 80x24 the Iceberg view sat below the table detail, out of reach.

    The detail region is 13 rows there and cut off what did not fit, so the
    wheel could not bring the view up and every read was refused.
    """
    from aws_tui.app import AwsTuiApp
    from aws_tui.composition import build_app_context
    from aws_tui.vm.file_manager.pane_vm import PaneState

    ctx = build_app_context(config_dir=tmp_path / "config", cache_dir=tmp_path / "cache", demo=True)
    app = AwsTuiApp(ctx)
    async with app.run_test(size=(80, 24)) as pilot:
        glue = await _open_real_iceberg_table(ctx, app, pilot)
        iceberg = glue.catalog.iceberg
        # Below the fold, the plan cannot be seen, so the read stays refused.
        assert not await iceberg.select_view(collection)
        assert iceberg.plan_refused_for(collection)
        await _wheel_iceberg_view_into_detail_region(ctx, app, pilot)
        await pilot.click("#glue-iceberg-retry")
        await wait_until(
            lambda: (
                iceberg.state_for(collection) is PaneState.IDLE
                and bool(getattr(iceberg, collection))
            ),
            what=f"the {collection} rows read after the wheel showed the plan",
        )
        assert not iceberg.plan_refused_for(collection)


@pytest.mark.parametrize("collection", _ALL_VIEWS)
async def test_real_app_at_80x24_reads_metadata_after_tab_and_enter_on_its_tab(
    tmp_path, collection
):
    """At 80x24 the keyboard alone could not show the Iceberg plan.

    Tab onto an Iceberg tab put that tab in the middle of the 13-row detail
    region, so the last line of the plan stayed one row below the region and
    Enter was refused. No key scrolled the region.
    """
    from aws_tui.app import AwsTuiApp
    from aws_tui.composition import build_app_context
    from aws_tui.vm.file_manager.pane_vm import PaneState

    ctx = build_app_context(config_dir=tmp_path / "config", cache_dir=tmp_path / "cache", demo=True)
    app = AwsTuiApp(ctx)
    async with app.run_test(size=(80, 24)) as pilot:
        glue = await _open_real_iceberg_table(ctx, app, pilot)
        await _dismiss_toasts(ctx, app)
        iceberg = glue.catalog.iceberg
        tab_id = f"glue-iceberg-tab-{collection}"
        for _ in range(20):
            if getattr(app.focused, "id", None) == tab_id:
                break
            await pilot.press("tab")
        assert app.focused.id == tab_id
        await pilot.press("enter")
        await wait_until(
            lambda: (
                iceberg.plan_refused_for(collection)
                or (
                    iceberg.state_for(collection) is PaneState.IDLE
                    and bool(getattr(iceberg, collection))
                )
            ),
            what=f"the {collection} read admitted or refused",
        )
        assert not iceberg.plan_refused_for(collection), iceberg.plan_refused_text
        assert getattr(iceberg, collection)


@pytest.mark.parametrize(("size", "hinted"), [((80, 24), True), ((120, 40), False)])
async def test_real_app_hints_at_the_iceberg_view_below_the_table_detail(tmp_path, size, hinted):
    """At 80x24 nothing showed that an Iceberg view sat below the table detail.

    The detail region scrolls there but has no scrollbar column, because one
    column less makes the plan footer too narrow for the plan. The hint is on
    the table detail border, so the footer keeps its 29 cells.
    """
    from textual.widgets import Static

    from aws_tui.app import AwsTuiApp
    from aws_tui.composition import build_app_context

    hint = "↓ Iceberg metadata"
    ctx = build_app_context(config_dir=tmp_path / "config", cache_dir=tmp_path / "cache", demo=True)
    app = AwsTuiApp(ctx)
    async with app.run_test(size=size) as pilot:
        await _open_real_iceberg_table(ctx, app, pilot)
        await _dismiss_toasts(ctx, app)
        detail = app.query_one("#glue-table-detail-pane")
        region = app.query_one("#glue-table-detail-region")
        view = app.query_one(GlueIcebergView)
        if not hinted:
            await wait_until(
                lambda: region.region.contains_region(view.region),
                what="the whole Iceberg view in the detail region",
            )
            assert not detail.border_subtitle
            assert hint not in painted_text(app)
            return
        assert app.query_one("#glue-iceberg-footer", Static).content_region.width == 29
        await wait_until(lambda: hint in painted_text(app), what="the hint painted")
        assert detail.border_subtitle == hint
        await _wheel_iceberg_view_into_detail_region(ctx, app, pilot)
        await wait_until(lambda: not detail.border_subtitle, what="no hint at the region end")
        assert region.scroll_offset.y == region.max_scroll_y
        assert hint not in painted_text(app)
